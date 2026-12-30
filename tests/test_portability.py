"""Cold start, prompt selection, stream advice and resumed Codex sessions."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import test_metrics
import test_workflow

sys.path.insert(0, str(test_workflow.ROOT / "scripts"))

import benchmark
import common
import delegate
import dispatch
import metrics
import tokens
from common import DEEPSEEK, KIMI, read_json, write_json


class Portability(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for module, key in ((benchmark, "BENCH"), (common, "CONFIG"), (common, "STATE")):
            replacement = patch.object(module, key, self.root / key)
            replacement.start()
            self.addCleanup(replacement.stop)

    def test_cold_start_is_read_only_and_does_not_register(self):
        for hour, model, provisional in ((10, KIMI, False), (21, DEEPSEEK, True)):
            result = delegate.status(self.root, True, f"2026-12-29T{hour}:00", readonly=True)
            self.assertFalse(result["enabled"])
            self.assertEqual(result["model"], model)
            self.assertEqual(result["evidence_model"], KIMI)
            self.assertEqual(result["evidence_source"], "bundled")
            self.assertEqual(result["provisional"], provisional)
            self.assertEqual(result["routing"], dict(S="local", M="candidate", L="candidate"))
        self.assertFalse(list(self.root.iterdir()))

    def test_incompatible_or_missing_data_is_marked_as_a_default(self):
        name = KIMI + ".json"
        baseline = read_json(benchmark.BASELINES / name)
        with patch.object(benchmark, "BASELINES", self.root):
            for value in (None, "[", dict(baseline, fingerprint="old"), dict(baseline, groups={}),
                          dict(baseline, model=DEEPSEEK), dict(baseline, policy="unknown"),
                          dict(baseline, groups={**baseline["groups"], "M": {"valid_pairs": 2}})):
                if isinstance(value, str):
                    (self.root / name).write_text(value)
                elif value:
                    write_json(self.root / name, value)
                advice = benchmark.workload_advice(DEEPSEEK)
                self.assertEqual(advice["evidence_source"], "default")
                self.assertIsNone(advice["evidence_model"])
                self.assertEqual(advice["by_group"]["M"], "candidate")
                self.assertTrue(advice["provisional"])

    def test_local_failures_override_bundled_candidates_and_broken_reports_do_not(self):
        folder = benchmark.BENCH / ("a" * 32)
        manifest = dict(fingerprint=benchmark.freeze(), codebuddy=KIMI)
        write_json(folder / "manifest.json", manifest)
        groups = {k: dict(decision="quality_failed", valid_pairs=2) for k in "SML"}
        report = dict(completed=18, id=folder.name, manifest=manifest, groups=groups)
        for bad in (dict(report, completed=17), dict(report, groups={}),
                    dict(report, manifest=dict(manifest, fingerprint="wrong"))):
            write_json(folder / "report.json", bad)
            self.assertEqual(benchmark.workload_advice(KIMI)["evidence_source"], "bundled")
        write_json(folder / "report.json", report)
        result = benchmark.workload_advice(KIMI)
        self.assertEqual(result["evidence_source"], "local")
        self.assertEqual(set(result["by_group"].values()), {"local"})
        self.assertEqual(benchmark.workload_advice(DEEPSEEK)["by_group"], result["by_group"])
        with patch.object(benchmark, "BASELINES", self.root):
            write_json(self.root / (DEEPSEEK + ".json"), dict(
                read_json(test_workflow.ROOT / "references/baselines" / (KIMI + ".json")),
                model=DEEPSEEK))
            self.assertEqual(benchmark.workload_advice(DEEPSEEK)["evidence_source"], "bundled")

    def test_kimi_examples_are_bounded_and_limited_to_projected_context(self):
        (self.root / "sample.py").write_text("# preamble\ndef method():\n" + "    pass\n" * 30)
        (self.root / "a.py").write_text("hidden")
        (self.root / "example.c").write_text("int f(void) {}")
        context = ["sample.py", "example.c"]
        selected = dispatch.example(self.root, ["new.py"], context)
        self.assertEqual(selected, [("sample.py", 2, 13)])
        self.assertNotIn("hidden", dispatch.excerpts(self.root, selected))
        self.assertFalse(dispatch.example(self.root, ["other/new.py"], context))
        self.assertFalse(dispatch.example(self.root, ["new.py"], []))
        (self.root / "sample.py").write_text("a" * 8192)
        self.assertFalse(dispatch.example(self.root, ["new.py"], context))

    def test_split_hints_leave_projection_and_requested_limits_unchanged(self):
        def plan(kind, paths):
            projection, cap, hints, inventory = dispatch.describe(
                self.root, "contract", "", kind, "focused", paths, 18, 14)
            self.assertEqual(cap, 14)
            self.assertEqual(projection["files"], len(inventory))
            return hints

        pair = ["README.md", "README_ZH.md"]
        self.assertIn("consider_local_for_short_factual_edits", plan("docs", pair))
        self.assertIn("split_fixture_and_cases", plan("mock", ["src/mock.c", "tests/test_sdk.py"]))
        self.assertFalse(plan("regression", ["tests/test_a.py", "tests/test_b.py"]))
        (self.root / "README.md").write_text("X" * 40000)
        self.assertNotIn("consider_local_for_short_factual_edits", plan("docs", pair))

    def test_kind_specific_guidance(self):
        for kind, keyword in (("mock", "callback"), ("algorithm", "tolerances"),
                              ("regression", "trigger"), ("module", "ownership"),
                              ("docs", "heading levels")):
            version, prompt = dispatch.guidance(KIMI, kind, ["new.c"], self.root, "focused")
            self.assertEqual(version, "kimi-7")
            self.assertIn(keyword, prompt)
        version, prompt = dispatch.guidance(DEEPSEEK, "test", ["new.c"], self.root, "focused")
        self.assertEqual(version, "deepseek-13")
        self.assertIn("last two", prompt)
        self.assertIn("projected paths", prompt)
        self.assertIn("argument representation", prompt)
        for kind, term in (("docs", "terminology"), ("mock", "capacity"), ("regression", "streams")):
            _, prompt = dispatch.guidance(DEEPSEEK, kind, ["new.c"], self.root, "focused")
            self.assertIn(term, prompt)

    def test_deepseek_advice_clears_after_progress_and_does_not_lower_limits(self):
        args = delegate.parser().parse_args(["run", "--task", "probe"])
        budget = tokens.Budget(common.DEFAULTS, args, [])
        budget.watch_model(DEEPSEEK, 10)
        budget.folder = self.root
        counts = dict(input_tokens=100, cache_read_input_tokens=50, output_tokens=10)
        with redirect_stderr(io.StringIO()):
            for n in range(1, 10):
                stage = dict(source="model", messageId=str(n), usage=counts)
                budget.observe(dict(type="system", _meta={"codebuddy.ai/turnUsage": {"stage": stage}}))
                if n == 4:
                    self.assertEqual(budget.advice["action"], "narrow_scope_or_supply_example")
                    budget.observe(dict(type="function_call", name="Edit",
                                        arguments=dict(file_path="x.py"), call_id="e"))
                    self.assertIsNone(budget.advice)
                    self.assertFalse((self.root / "advice.json").exists())
        self.assertEqual(budget.advice["action"], "finish_current_changes")
        self.assertEqual(budget.advice["turns_left_estimate"], 1)
        self.assertIsNone(budget.stopped)

    def test_resumed_turns_reconcile_with_the_previous_counter(self):
        thread = "a" * 32
        sessions = self.root / "sessions"
        sessions.mkdir()
        event, count = test_metrics.event, test_metrics.tokens
        (sessions / f"rollout-1-{thread}.jsonl").write_text(
            event(1, "task_started", turn_id="first") + count(2, 80, 40, 9)
            + event(3, "task_complete", turn_id="first"))
        for index, owner in enumerate([thread, "b" * 32]):
            meta = dict(type="session_meta", payload=dict(id=owner))
            (sessions / f"rollout-2-{thread}_{index:032d}.jsonl").write_text(
                json.dumps(meta) + "\n" + event(4, "task_started", turn_id="second")
                + count(6, 100, 50, 16) + event(9, "task_complete", turn_id="second"))
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root)}):
            turns = metrics.thread_turns(thread)
        self.assertEqual([t.key for t in turns], ["first", "second"])
        self.assertEqual(turns[1].usage["output_tokens"], 7)

    def test_shared_responses_are_never_charged_twice(self):
        counts = dict(output_tokens=12)
        turn = metrics.Turn("one", 0, 8, counts, False,
                            ((2, 4, "shared", counts), (5, 6, "single", dict(output_tokens=2))))
        rows = [dict(id=i, codex_thread="t", time=1, duration_ms=1,
                     events=[dict(event="review", event_time=t, event_thread="t") for t in times])
                for i, times in (("a", [3, 5.5]), ("b", [3]))]
        details = [dict(runs=[r["id"]]) for r in rows]
        with patch.object(metrics, "thread_turns", return_value=[turn]):
            report = metrics.codex_totals(rows, details=details)
        self.assertEqual(report["review_responses"]["usage"]["output_tokens"], 14)
        self.assertEqual(details[0]["review_responses"]["exclusive_usage"]["output_tokens"], 2)
        self.assertEqual(details[1]["review_responses"]["shared"], 1)
        self.assertIsNone(details[1]["review_responses"]["exclusive_usage"])

    def test_work_rejected_for_correctness_does_not_relabel_a_later_style_fix(self):
        base = dict(task="sample", models=[KIMI], requested_model=KIMI, execution="success")
        initial = dict(base, id="first", time=1, review="rework", verification="failed",
                       reasons=["correctness"])
        last = dict(base, id="second", parent="first", time=2, review="passed", verification="passed",
                    codex_fix=True, reasons=["style"])
        report = metrics.tasks([initial, last], {"first": initial, "second": last})
        self.assertEqual(report["fix_types"], dict(style_only=1, functional=0, other=0))
        self.assertEqual(report["reason_tasks"], {"correctness": 1, "style": 1})
