"""Tariff boundaries, time zones and model-specific benchmark attribution."""

import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import benchmark
import delegate
import model_schedule
from common import DEEPSEEK, DEFAULTS, KIMI, canonical_model, dump, write_json


class Schedule(unittest.TestCase):
    def test_only_known_deepseek_alias_can_mix_with_base(self):
        free = "deepseek-v4.1-flash-free"
        self.assertEqual(canonical_model([DEEPSEEK, free]), DEEPSEEK)
        self.assertIsNone(canonical_model([KIMI, free]))
        self.assertIsNone(canonical_model([DEEPSEEK, free + "-other"]))
        self.assertIsNone(canonical_model([]))

    def test_week_minute_by_minute(self):
        monday = datetime(2026, 12, 21)
        count = 0
        for offset in range(7 * 24 * 60):
            now = monday + timedelta(minutes=offset)
            minute = offset % 1440
            peak = offset < (5 * 1440) and (540 <= minute < 720 or 840 <= minute < 1080)
            expected = KIMI if peak else DEEPSEEK
            decision = model_schedule.choose(DEFAULTS, at=now.isoformat())
            self.assertEqual(decision["model"], expected, now)
            self.assertTrue(decision["next_switch"] > decision["selected_at"], now)
            count += int(decision["model"] == KIMI)
        self.assertEqual(count, 5 * 7 * 60)

    def test_exact_boundaries(self):
        for before, after, choice in (
            ("2026-12-25T08:59:59.999999", "2026-12-25T09:00", KIMI),
            ("2026-12-25T11:59:59.999999", "2026-12-25T12:00", DEEPSEEK),
            ("2026-12-25T13:59:59.999999", "2026-12-25T14:00", KIMI),
            ("2026-12-25T17:59:59.999999", "2026-12-25T18:00", DEEPSEEK),
            ("2026-12-25T18:00", "2026-12-28T09:00", KIMI),
            ("2026-12-27T14:30", "2026-12-28T09:00", KIMI),
        ):
            decision = model_schedule.choose(DEFAULTS, at=before)
            self.assertNotEqual(decision["model"], choice)
            self.assertEqual(decision["next_switch"], after + "+08:00")
            self.assertEqual(model_schedule.choose(DEFAULTS, at=after)["model"], choice)

    def test_utc_offset_and_local_preview(self):
        for at in ("2026-12-25T04:00Z", "2026-12-24T23:00-05:00", "2026-12-25 12:00"):
            choice = model_schedule.choose(DEFAULTS, at=at)
            self.assertEqual(choice["selected_at"], "2026-12-25T12:00:00+08:00")
            self.assertEqual(choice["model"], DEEPSEEK)
        for bad in ("", "12:30", "2026-12-25", "2026-13-25T00:00", "2026-12-25T24:00"):
            with self.assertRaises(ValueError):
                model_schedule.choose(DEFAULTS, at=bad)

    def test_model_precedence(self):
        instant = "2026-12-26T10:30"
        fixed = dict(DEFAULTS, model=KIMI, model_policy="fixed")
        legacy = dict(requested_model=KIMI)
        self.assertEqual(model_schedule.choose(fixed, at=instant)["model"], KIMI)
        self.assertEqual(
            model_schedule.choose(DEFAULTS, previous=legacy, at=instant)["model"], KIMI
        )
        choice = model_schedule.choose(fixed, DEEPSEEK, previous=legacy, at=instant)
        self.assertEqual(choice["source"], "explicit")
        self.assertEqual(choice["model"], DEEPSEEK)
        self.assertIsNone(choice["next_switch"])

    def test_model_specific_advice(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(benchmark, "BENCH", Path(tmp)):

            def evidence(model, decision):
                folder = Path(tmp) / (("a" if model == KIMI else "b") * 32)
                manifest = dict(fingerprint=benchmark.freeze(), codebuddy=model)
                write_json(folder / "manifest.json", manifest)
                write_json(
                    folder / "report.json",
                    dict(
                        id=folder.name,
                        manifest=manifest,
                        completed=18,
                        groups={k: {"decision": decision, "valid_pairs": 3} for k in "SML"},
                    ),
                )

            self.assertNotIn("report", benchmark.workload_advice(DEEPSEEK))
            evidence(KIMI, "candidate")
            advice = benchmark.workload_advice(DEEPSEEK)
            self.assertTrue(advice["provisional"])
            self.assertEqual(advice["evidence_model"], KIMI)
            self.assertEqual(advice["by_group"]["M"], "candidate")
            self.assertNotIn("report", benchmark.routing_advice(DEEPSEEK))
            evidence(DEEPSEEK, "local")
            own = benchmark.workload_advice(DEEPSEEK)
            self.assertNotIn("provisional", own)
            self.assertEqual(own["evidence_model"], DEEPSEEK)
            self.assertEqual(own["by_group"]["M"], "local")
            self.assertEqual(benchmark.workload_advice(KIMI)["by_group"]["M"], "candidate")

    def test_benchmark_dry_run_and_resume_are_pinned(self):
        parser = delegate.parser()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(benchmark, "BENCH", Path(tmp)),
            patch.object(benchmark, "offline", return_value={"dry_run": True}),
            patch.object(
                benchmark,
                "config",
                return_value=dict(DEFAULTS, model_policy="fixed", model=DEEPSEEK),
            ),
        ):
            key = "a" * 32
            write_json(Path(tmp) / key / "manifest.json", {"codebuddy": KIMI})

            def run(*flags):
                return benchmark.main(parser.parse_args(["bench", "run", "--dry-run", *flags]))[
                    "codebuddy"
                ]

            self.assertEqual(run(), DEEPSEEK)
            self.assertEqual(run("--model", KIMI), KIMI)
            self.assertEqual(run("--id", key), KIMI)
            with self.assertRaises(ValueError):
                run("--id", key, "--model", DEEPSEEK)

    def test_benchmark_handoff_checks_actual_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            work = folder / "exercise"
            case = benchmark.cases()["S1"]
            benchmark.initialize(work, case)
            trial = benchmark.Handoff(work, case, "S1", "B", folder / "test", DEEPSEEK)

            def reply(worker):
                return dump({"id": "f" * 32, "model": worker}) + "\npatch\n-- end review\n"

            with patch.object(
                trial, "command", side_effect=[reply(DEEPSEEK), {}, reply(KIMI)]
            ) as runner:
                trial.exchange("propose", "spec")
                with self.assertRaises(ValueError):
                    trial.exchange("correct", "adjust")
                for call in runner.call_args_list[::2]:
                    self.assertEqual(call.args[call.args.index("--model") + 1], DEEPSEEK)

    def test_report_uses_frozen_worker_name(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(benchmark, "BENCH", Path(tmp)):
            path = Path(tmp) / ("a" * 32)
            manifest = dict(
                codebuddy=DEEPSEEK,
                model="codex",
                effort="high",
                cli="sample",
                fingerprint=benchmark.freeze(),
            )
            write_json(path / "manifest.json", manifest)
            benchmark.report(path, manifest)
            text = (path / "report.html").read_text()
            self.assertIn("DeepSeek", text)
            self.assertNotIn("Kimi", text)


if __name__ == "__main__":
    unittest.main()
