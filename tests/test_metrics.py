"""Verify attribution, benchmarks and comparison rules using synthetic records."""

import argparse
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import benchmark
import metrics
from common import MODELS


def usage(a, c, o):
    return dict(input_tokens=a, cached_input_tokens=c, output_tokens=o)


def event(timestamp, kind, **data):
    return (
        json.dumps(
            dict(
                timestamp=datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
                type="event_msg",
                payload=dict(type=kind, **data),
            )
        )
        + "\n"
    )


def tokens(timestamp, a, c, o):
    value = usage(a, c, o)
    return event(
        timestamp, "token_count", info=dict(total_token_usage=value, last_token_usage=value)
    )


class Metrics(unittest.TestCase):
    def test_worker_over_interruption_and_filtered_activity(self):
        thread = "1" * 32
        records = [metrics.Turn(str(i), i, i + 1, dict(output_tokens=i), i == 1) for i in (1, 3, 5)]
        item = dict(
            id="attempt",
            time=1.1,
            duration_ms=4100,
            codex_thread=thread,
            events=[dict(event="review", event_thread="2" * 32, event_time=3.5)],
        )
        with patch.object(metrics, "thread_turns", return_value=records):
            report = metrics.codex_totals([item], thread)
        self.assertEqual(report["partial_usage"]["output_tokens"], 1)
        self.assertEqual(report["completed_usage"]["output_tokens"], 5)
        self.assertEqual(report["unknown_runs"], [])

    def test_interval_union_and_boundary(self):
        items = [
            dict(time=start, duration_ms=length)
            for start, length in ((0, 500), (0.2, 600), (0.5, 50), (10, 20), (10.01, 0))
        ]
        self.assertEqual(metrics.interval_summary(items), dict(active_ms=820, peak_parallel=2))

    def count(self, text, events=()):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CODEX_HOME": tmp}):
            thread = "00000000-0000-0000-0000-000000000000"
            path = Path(tmp) / "sessions" / ("rollout-" + thread + ".jsonl")
            path.parent.mkdir()
            path.write_text(text)
            items = [dict(codex_thread=thread, time=i, duration_ms=300, id=str(i)) for i in (5, 7)]
            items[0]["events"] = [
                dict(event=action, event_time=stamp, event_thread=thread)
                for action, stamp in events
            ]
            return metrics.codex_totals(items)

    def test_aborted_turn_and_later_review(self):
        text = tokens(1, 100, 20, 4) + event(2, "task_started", turn_id="a")
        text += tokens(4, 120, 30, 9) + tokens(8, 150, 50, 20) + tokens(8.1, 150, 50, 20)
        text += event(9, "turn_aborted", turn_id="a")
        text += event(10, "task_started", turn_id="b") + tokens(11, 200, 80, 25)
        text += event(12, "task_complete", turn_id="b")
        text += event(13, "task_started", turn_id="c") + tokens(16, 300, 120, 35)
        text += event(17, "task_complete", turn_id="c")
        report = self.count(text, [("apply", 14), ("review", 15)])
        self.assertFalse(report["complete"])
        self.assertEqual(report["coverage"], 1)
        self.assertEqual(report["partial_runs"], ["5", "7"])
        self.assertEqual(report["completed_runs"], ["5"])
        self.assertEqual(report["partial_usage"], dict(usage(50, 30, 16), uncached_input=20))
        self.assertEqual(report["usage"], dict(usage(100, 40, 10), uncached_input=60))
        self.assertEqual(report["matched_turns"], 1)
        self.assertEqual(report["turns"][1]["actions"], ["apply", "review"])
        self.assertTrue(report["turns"][0]["shared"])

    def test_whole_turn(self):
        text = tokens(1, 100, 20, 4) + event(2, "task_started", turn_id="t")
        text += (
            tokens(4, 120, 30, 9) + tokens(8, 150, 50, 20) + event(9, "task_complete", turn_id="t")
        )
        text += event(10, "task_started", turn_id="next") + tokens(11, 200, 80, 25)
        report = self.count(text)
        self.assertTrue(report["complete"])
        self.assertEqual(report["matched_turns"], 1)
        self.assertEqual(report["usage"], dict(usage(50, 30, 16), uncached_input=20))
        self.assertIsNone(report["quota"])

    def test_incomplete_or_reset(self):
        records = tokens(1, 100, 20, 4) + event(2, "task_started", turn_id="t")
        end = event(9, "task_complete", turn_id="t")
        for suffix in (
            end,
            tokens(4, 120, 30, 7),
            tokens(6, 1, 1, 0) + end,
            tokens(4, 200, 220, 6) + end,
            tokens(4, 220, 120, 9) + event(9, "task_complete", turn_id="x"),
        ):
            report = self.count(records + suffix)
            self.assertEqual(report["unknown_runs"], ["5", "7"])
            self.assertIsNone(report["usage"])

    def test_non_contiguous_filtered_task(self):
        raw = [
            dict(
                id=str(i),
                parent=str(i - 1) if i else None,
                time=i,
                review="passed",
                verification="passed",
                models=[MODELS[i % 2]],
                requested_model=MODELS[i % 2],
                task="chain",
                execution="success",
                codex_fix=i == 1,
            )
            for i in range(3)
        ]
        records = {d["id"]: d for d in raw}
        group = metrics.tasks(raw[::2], records)["details"][0]
        self.assertFalse(group["complete_chain"])
        self.assertIsNone(group["final_pass"])
        complete = metrics.tasks(raw, records)
        self.assertEqual(
            (
                complete["count"],
                complete["first_pass"],
                complete["final_pass"],
                complete["codex_fixes"],
            ),
            (1, 0, 1, 1),
        )

    def test_missing_usage_is_unknown(self):
        item = dict(
            time=5,
            project="/tmp",
            id="d" * 32,
            issues=[],
            execution="failed",
            model_requests=None,
            paths=[],
            requested_model=MODELS[0],
            models=[],
            files=0,
            retry=0,
            duration_ms=30,
            review="failed",
            verification="skipped",
        )
        args = argparse.Namespace(model=None, days=None, project=None, tasks=False, codex=False)
        with patch.object(metrics, "history", return_value={item["id"]: item}):
            result = metrics.stats(args)
            self.assertIsNone(result["uncached_input"])
            self.assertIsNone(result["model_requests"])
            self.assertEqual(result["attempt_usage_missing"], 1)
            self.assertEqual(result["unverified"], 1)

    def test_jsonl_usage(self):
        text = json.dumps({"type": "thread.started", "thread_id": "test"}) + "\n"
        text += json.dumps({"type": "turn.completed", "usage": usage(20, 5, 10)}) + "\n"
        key, counts = benchmark.codex_events(StringIO(text))
        self.assertEqual((key, counts["uncached_input"]), ("test", 15))
        self.assertEqual(benchmark.codex_events(StringIO(text + text)), (None, None))
        self.assertEqual(benchmark.codex_events(StringIO("garbage")), (None, None))


class Comparison(unittest.TestCase):
    def trials(self):
        result = {}
        for i, k in enumerate(["S1", "S2", "S3"]):
            for arm in "AB":
                out = (80, 79, 150)[i] if arm == "B" else 100
                uncached = (140, 115, 110)[i] if arm == "B" else 100
                result[k, arm] = dict(
                    arm=arm,
                    case=k,
                    fixture=k,
                    thread=k + arm,
                    issues=[],
                    outside=[],
                    checks={"public": True, "hidden": True},
                    codex=metrics.codex_usage(usage(uncached + 15, 15, out)),
                    model="example",
                    effort="high",
                    duration_ms=50,
                )
        return result

    def test_medians_and_thresholds(self):
        rows = self.trials()
        group = benchmark.aggregate(rows)["groups"]["S"]
        self.assertEqual(group["decision"], "candidate")
        self.assertEqual(group["output_saving_pct"]["median"], 20)
        self.assertEqual(group["extra_uncached_input_pct"]["median"], 15)
        rows["S2", "B"]["codex"]["uncached_input"] += 1
        rows["S2", "B"]["codex"]["input_tokens"] += 1
        group = benchmark.aggregate(rows)["groups"]["S"]
        self.assertTrue(group["input_warning"])
        self.assertFalse(group["strict_pass"])
        self.assertEqual(group["decision"], "candidate")
        self.assertEqual(
            benchmark.aggregate(rows, benchmark.STRICT)["groups"]["S"]["decision"], "local"
        )

    def test_positive_output_only(self):
        rows = self.trials()
        for n in ("S1", "S2"):
            rows[n, "B"]["codex"]["output_tokens"] = 99
        group = benchmark.aggregate(rows)["groups"]["S"]
        self.assertEqual(group["decision"], "candidate")
        self.assertFalse(group["strict_pass"])
        self.assertLess(group["total_output_saving_pct"], 0)
        rows["S2", "B"]["codex"]["output_tokens"] = 100
        self.assertEqual(benchmark.aggregate(rows)["groups"]["S"]["decision"], "local")

    def test_exclusions(self):
        for issue in ("zero", "missing", "mismatch", "bad_test", "partial"):
            rows = self.trials()
            if issue == "zero":
                rows["S1", "A"]["codex"]["output_tokens"] = 0
            elif issue == "missing":
                rows["S1", "B"]["codex"] = None
            elif issue == "mismatch":
                rows["S1", "B"]["fixture"] = "modified"
            elif issue == "bad_test":
                rows["S1", "B"]["issues"].append("Acceptance failed")
            elif issue == "partial":
                del rows["S1", "B"]
            expected = "quality_failed" if issue == "bad_test" else "insufficient"
            self.assertEqual(benchmark.aggregate(rows)["groups"]["S"]["decision"], expected)

    def test_both_arms_require_checks_and_usage(self):
        for arm in "AB":
            for field, value, expected in (
                ("outside", ["other.py"], "quality_failed"),
                ("checks", {"public": True, "hidden": False}, "quality_failed"),
                ("checks", {"public": True}, "insufficient"),
                ("thread", None, "insufficient"),
                ("codex", {"output_tokens": 1}, "insufficient"),
            ):
                with self.subTest(arm=arm, field=field):
                    rows = self.trials()
                    rows["S1", arm][field] = value
                    result = benchmark.aggregate(rows)
                    self.assertEqual(result["groups"]["S"]["decision"], expected)
                    self.assertFalse(result["pairs"]["S1"]["valid"])

    def test_report_keeps_failures_and_gates_advice(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(benchmark, "BENCH", Path(temp)):
            folder = Path(temp) / ("d" * 32)
            manifest = {
                "fingerprint": benchmark.freeze(),
                "codebuddy": MODELS[0],
                "model": "sample",
                "cli": "test",
                "effort": "high",
            }
            benchmark.write_json(folder / "manifest.json", manifest)
            data = self.trials()
            for (key, arm), row in data.items():
                for group in "SML":
                    name = group + key[1:]
                    sample = {**row, "case": name, "thread": name + arm}
                    benchmark.write_json(folder / (name + arm) / "record.json", sample)
            expected = {"S": "candidate", "M": "candidate", "L": "candidate"}
            report = benchmark.report(folder, manifest)
            self.assertEqual(report["completed"], 18)
            self.assertEqual(benchmark.routing_advice(MODELS[0])["by_group"], expected)
            self.assertEqual(benchmark.routing_advice(MODELS[1])["by_group"]["S"], "local")
            interruption = {**data["S1", "B"], "issues": ["failed preflight"]}
            benchmark.write_json(folder / "interrupted/S1B/record.json", interruption)
            second = benchmark.report(folder, manifest)
            self.assertEqual(second["interrupted"], 1)
            self.assertEqual(
                second["totals"]["B"]["codex"]["output_tokens"],
                report["totals"]["B"]["codex"]["output_tokens"] + 80,
            )
            self.assertEqual(benchmark.routing_advice(MODELS[0])["by_group"]["S"], "local")
            evidence = benchmark.read_json(folder / "report.json")
            self.assertEqual(evidence["completed_turns_only"]["totals"], report["totals"])
            self.assertIn("Codex", (folder / "report.html").read_text())

    def test_comparison_preserves_policy_and_matches_inputs(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(benchmark, "BENCH", Path(temp)):
            old, new = [Path(temp) / (k * 32) for k in "ab"]
            prior = None
            for i, folder in enumerate((old, new)):
                manifest = dict(
                    fingerprint=benchmark.freeze(legacy=i == 0),
                    created=100 + i,
                    order=benchmark.schedule(),
                    codebuddy=MODELS[0],
                    model="sample",
                    cli="test",
                    effort="high",
                )
                benchmark.write_json(folder / "manifest.json", manifest)
                data = self.trials()
                for (key, arm), row in data.items():
                    for group in "SML":
                        name = group + key[1:]
                        sample = {**row, "case": name, "thread": name + arm}
                        benchmark.write_json(folder / (name + arm) / "record.json", sample)
                if not i:
                    benchmark.write_json(folder / "interrupted/S1B/record.json", data["S1", "B"])
                benchmark.report(folder, manifest)
                row = benchmark.read_json(folder / "report.json")
                if not i:
                    self.assertEqual(row["policy"], benchmark.STRICT)
                    self.assertIsNone(row["comparison"])
                    prior = row
            self.assertEqual(row["policy"], benchmark.POLICY)
            self.assertEqual(row["comparison"]["id"], old.name)
            self.assertEqual(row["comparison"]["prior"], prior["completed_turns_only"]["totals"])
            self.assertNotEqual(row["comparison"]["prior"], prior["totals"])
            self.assertIn(old.name, (new / "report.html").read_text())
            self.assertEqual(benchmark.routing_advice(MODELS[0])["total_warning"], list("SML"))
            for key, other in (
                ("cli", "test-2"),
                ("model", "new"),
                ("effort", "low"),
                ("codebuddy", "new"),
                ("order", []),
                ("fingerprint", "other"),
            ):
                with self.subTest(field=key):
                    mismatch = {**row, "manifest": {**row["manifest"], key: other}}
                    self.assertIsNone(benchmark.prior_comparison(mismatch))
            row["records"][0]["fixture"] = "replacement"
            self.assertIsNone(benchmark.prior_comparison(row))

    def test_order_fingerprints_and_empty_mounts(self):
        self.assertEqual(len(set(benchmark.schedule())), 18)
        self.assertEqual(benchmark.freeze(), benchmark.freeze())
        with tempfile.TemporaryDirectory() as d:
            work = Path(d) / "exercise"
            c = benchmark.cases()["S1"]
            benchmark.initialize(work, c)
            for n in (".aws", ".agents", ".codex"):
                (work / n).mkdir()
            self.assertEqual(benchmark.inspect(work, c), ([], []))
            (work / ".codex/extra").write_text("unexpected")
            self.assertEqual(benchmark.inspect(work, c), ([], [".codex"]))


if __name__ == "__main__":
    unittest.main()
