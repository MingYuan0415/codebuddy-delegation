"""Policy and recovery regressions with real worktrees and a disposable native CLI."""

import json
import contextlib
import io
import tempfile
from pathlib import Path
import sys
import unittest

import test_workflow

sys.path.insert(0, str(test_workflow.ROOT / "scripts"))
import activity
import dispatch
import common
import delegate
import progress
import proposal_checks
import tokens


class Observation(unittest.TestCase):
    def test_failure_locations_ignore_callers_and_include_stacks(self):
        for diagnostic in (
            'File "/work/test.py", line 10\nFile "/work/fixture.py", line 2\nAssertionError: 4',
            'In file included from /work/test.c:4:\n/work/private.h:9:5: error: missing type',
            'check failed line 8',
        ):
            result = proposal_checks.diagnosis("failed", diagnostic, ["test.c", "test.py"])
            self.assertNotIn("location", result)
        result = proposal_checks.diagnosis("failed", "/work/test.c:9:4: error: unknown", ["test.c"])
        self.assertEqual(result, dict(cause="compile", location=dict(path="test.c", line=9)))

    def test_cached_classification_leaves_costs_and_ledgers_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            old = dict(read_errors=1, unprojected_read_errors=1, credits=3.09, signals={})
            self.assertEqual(progress.classify_legacy(folder, old, ["new.c"]), old)
            common.write_json(folder / "before.json", {"files": {}})
            common.write_json(folder / "events.json", [
                dict(type="function_call", name="Read", arguments=dict(file_path="new.c"), call_id="r"),
                dict(type="function_call_output", call_id="r", is_error=True, output="ENOENT")])
            result = progress.classify_legacy(folder, old, ["new.c"])
            self.assertEqual(result["credits"], old["credits"])
            self.assertEqual(result["new_file_probes"], 1)
            self.assertEqual(result["unprojected_read_errors"], 0)
            self.assertEqual(old["unprojected_read_errors"], 1)
            self.assertEqual(progress.summarize([dict(progress={**old, "first_edit": 1})])
                             ["unclassified_read_errors"], 1)

    def test_one_missing_file_probe_per_new_scope_is_not_a_stall(self):
        scopes = ["a.h", "b.h", "c.h", "present.h", "dir"]
        files = ["present.h", "dir/fake.h"]
        tracker = activity.Tracker(files, scopes)
        records = []

        def read(path, reason="File does not exist"):
            records.extend([
                dict(type="function_call", name="Read", arguments=dict(file_path=path), call_id="r"),
                dict(type="function_call_output", call_id="r", is_error=True, output=reason),
            ])
            for event in records[-2:]:
                tracker.observe(event)

        for path in scopes[:3]:
            read("/work/" + path)
        self.assertFalse(tracker.signals())
        self.assertIsNone(tracker.stalled(4))
        read("a.h")
        read("missing.h")
        read("dir/missing.h")
        read("present.h")
        self.assertEqual(tracker.stalled(4), "unproductive_reads")
        observed = progress.observe(records, projected=files, scopes=scopes)
        self.assertEqual(observed["read_errors"], 7)
        self.assertEqual(observed["new_file_probes"], 3)
        self.assertEqual(observed["signals"]["read_errors"], 4)
        self.assertEqual(observed["signals"]["unprojected_read_errors"], 3)
        self.assertEqual(progress.summarize([{"progress": observed}])["new_file_probes"], 3)
        tracker = activity.Tracker([], scopes)
        read("b.h", "Permission denied")
        self.assertEqual(tracker.counts["new_file_probes"], 0)
        self.assertEqual(tracker.read_errors, 1)

    def test_usage_update_before_edit_is_not_a_confirmed_stall(self):
        args = delegate.parser().parse_args(["run", "--task", "edit", "--budget-output", "80"])
        budget = tokens.Budget(common.DEFAULTS, args, [])
        counts = dict(input_tokens=100, cache_read_input_tokens=50, output_tokens=10)
        with contextlib.redirect_stderr(io.StringIO()):
            for turn in range(1, 12):
                stage = dict(source="model", messageId=str(turn), usage=counts)
                budget.observe(dict(type="system", _meta={"codebuddy.ai/turnUsage": {"stage": stage}}))
                if turn == 8:
                    self.assertEqual(budget.advice["stalled"], "no_edit_after_eight_requests")
                    budget.observe(dict(type="function_call", name="Edit",
                                        arguments=dict(file_path="src/x.txt"), call_id="e"))
                    budget.observe(dict(type="function_call_output", call_id="e", is_error=False))
        self.assertIsNone(budget.stopped)
        self.assertIsNone(budget.advice["stalled"])
        self.assertEqual(budget.tracker.counts["completed_edits"], 1)

    def test_repetitions_and_missing_paths_are_separate(self):
        tracker = activity.Tracker(["src/test.c"])

        def record(name, path, error):
            tracker.observe(dict(type="function_call", name=name,
                                 arguments=dict(file_path=path), call_id="x"))
            tracker.observe(dict(type="function_call_output", call_id="x", is_error=error))

        for _ in range(4):
            record("Read", "/work/missing.c", True)
        self.assertEqual(tracker.counts["repeated_reads"], 3)
        self.assertEqual(tracker.counts["unprojected_read_errors"], 4)
        self.assertEqual(tracker.stalled(4), "unproductive_reads")
        record("Read", "src/test.c", True)
        self.assertEqual(tracker.counts["other_read_errors"], 1)
        record("Write", "/work/missing.c", False)
        record("Read", "missing.c", False)
        self.assertEqual(tracker.counts["repeated_reads"], 3)
        self.assertIsNone(tracker.stalled(10))
        for _ in range(3):
            record("Edit", "missing.c", True)
        self.assertEqual(tracker.stalled(12), "repeated_edit_failures")
        record("Edit", "missing.c", False)
        self.assertIsNone(tracker.stalled(13))
        self.assertEqual(tracker.counts["repeated_edits"], 3)
        self.assertNotIn("missing.c", str(tracker.signals()))

    def test_turn_selection(self):
        small = dict(files=2, bytes=3000)
        limit = dispatch.turn_limit
        self.assertEqual(limit(18, None, "test", "focused", ["x"], small), 12)
        self.assertEqual(limit(9, None, "test", "focused", ["x"], small), 9)
        self.assertEqual(limit(18, 23, "docs", "focused", ["x"], small), 23)
        self.assertEqual(limit(18, None, "test", "standard", ["x"], small), 18)
        self.assertEqual(limit(18, None, "test", "focused", ["x"], dict(files=9)), 18)


class Commands(unittest.TestCase):
    setUp = test_workflow.Workspace.setUp
    cmd = test_workflow.Workspace.cmd
    run_one = test_workflow.Workspace.run_one
    background = test_workflow.Workspace.background
    ready = test_workflow.Workspace.ready

    def test_focused_docs_use_bounded_locations_only_for_large_matching_scopes(self):
        names = ("README.md", "README_ZH.md")
        args = ["run", "--task", "handbook", "--kind", "docs", "--strategy", "focused",
                "--model", "deepseek-v4.1-flash", "--dry-run"]
        for name in names:
            lines = ["ordinary line " * 5 + "\n"] * 400
            for number in (1, 46, 99, 207, 303, 380, 398):
                lines[number - 1] = "### OUTPUT_PATH\n"
            lines[207] = "Use LoadImage with config.ini and --write-to\n"
            (self.repo / name).write_text("".join(lines))
            args.extend(["--scope", name])
        (self.repo / "small.md").write_text("See OUTPUT_PATH and config.ini.")
        (self.repo / "extra.md").write_text((self.repo / names[0]).read_text())
        args.extend(["--scope", "small.md", "--context", "extra.md"])
        brief = "Update LoadImage with OUTPUT_PATH and config.ini."
        plan = self.cmd(*args, brief=brief)
        self.assertIn("read_matching_sections", plan["hints"])
        windows = plan["projection"]["doc_ranges"]
        self.assertEqual(set(windows), set(names))
        self.assertEqual(windows[names[0]], windows[names[1]])
        for ranges in windows.values():
            self.assertEqual(len(ranges), 4)
            self.assertTrue(any(a <= 208 <= b for a, b in ranges))
            previous = 0
            for a, b in ranges:
                self.assertTrue(previous < a <= b <= 400)
                self.assertLessEqual(b - a + 1, 32)
                previous = b
        flags = self.cmd(*args, brief="Explain --write-to.")["projection"]["doc_ranges"]
        self.assertEqual(flags[names[0]], [[196, 227]])
        for options, request in ((["--reference", "README.md:4-9"], brief),
                                 (["--strategy", "standard"], brief), ([], "ordinary line"),
                                 ([], "UnrelatedName")):
            plan = self.cmd(*args, *options, brief=request)
            self.assertNotIn("doc_ranges", plan["projection"])

    def test_resume_verified_limit_requires_review_and_a_new_edit(self):
        failed = self.run_one("stream-limit", exit=1)
        key = failed["id"]
        self.assertTrue(failed["resumable"])
        check = self.cmd("recheck", key, "--check-argv", '["test","-s","src/x.txt"]', "--record")
        self.assertTrue(check["draft"])
        self.assertEqual(check["proposal_check"]["status"], "passed")
        self.assertTrue(self.cmd("inspect", key, exit=1)["draft_only"])
        self.cmd("apply", key, "--reviewed", exit=2)
        self.cmd("run", "--retry", key, "--resume-draft", brief="fix", exit=2)
        self.cmd("review", key, "--review", "rework", "--verification", "skipped",
                 "--reason", "turn_limit")
        self.assertTrue(self.cmd("pending", "--compact")["pending"][0]["resumable"])
        body = self.cmd("run", "--retry", key, "--resume-draft", "--compact", brief="fix", raw=True)
        header, patch = body.split("\n", 1)
        info = json.loads(header)
        self.assertTrue(info["resumed_draft"])
        self.assertEqual(info["view"], "full")
        self.assertIn("-prior", patch)
        self.assertIn("+correct", patch)
        self.assertNotIn("-first", patch)
        self.cmd("diff", info["id"], "--delta", exit=2)
        self.assertEqual(self.src.read_text(), "prior\n")
        self.cmd("apply", info["id"], "--reviewed")
        self.assertEqual(self.src.read_text(), "correct\n")
        self.cmd("review", info["id"], "--review", "passed", "--verification", "passed")
        summary = self.cmd("stats", "--tasks")["tasks"]
        self.assertEqual(summary["grades"], {"C": 1})
        self.assertEqual(summary["count"], 1)

    def test_incomplete_or_untrusted_draft_cannot_be_resumed(self):
        for reason in ("wrong", "denied", "outside", "reported-outside", "limit", "invalid"):
            with self.subTest(reason=reason):
                failed = self.run_one(reason, exit=1)
                self.assertFalse(failed["resumable"])
                self.cmd("recheck", failed["id"], "--check-argv", '["true"]', exit=2)
                self.cmd("review", failed["id"], "--review", "rework", "--verification", "skipped")
                self.cmd("run", "--retry", failed["id"], "--resume-draft", brief="fix", exit=2)
        self.assertEqual(self.src.read_text(), "prior\n")

    def test_recovery_checks_original_inputs_and_new_changes(self):
        key = self.run_one("stream-limit", exit=1)["id"]
        self.cmd("review", key, "--review", "rework", "--verification", "skipped")
        contract = self.repo / "header.h"
        contract.write_text("stale")
        self.cmd("run", "--retry", key, "--resume-draft", brief="fix", exit=2)
        contract.write_text("contract")
        result = self.cmd("run", "--retry", key, "--resume-draft", brief="noop", exit=1)
        self.assertIn("No correction on retry", result["issues"])
        self.cmd("apply", result["id"], "--reviewed", exit=2)
        good = self.run_one("check")["id"]
        self.cmd("review", good, "--review", "rework", "--verification", "skipped")
        contract.write_text("updated")
        self.cmd("run", "--retry", good, brief="first", exit=2)
        fresh = self.cmd("run", "--retry", good, "--fresh", brief="first")
        self.assertFalse(fresh["has_delta"])
        self.assertEqual(self.src.read_text(), "prior\n")

    def test_stop_and_warn_on_streamed_budget(self):
        args = ("run", "--scope", "src/x.txt", "--task", "cap", "--budget-output", "19")
        stopped = self.cmd(*args, "--budget-policy", "stop", brief="stream", exit=1)
        self.assertEqual(stopped["budget"]["stopped"], "limit")
        self.assertEqual(stopped["budget"]["totals"]["output"], 20)
        self.assertFalse(stopped["resumable"])
        self.assertIsNone(stopped["usage"])
        report = self.cmd("stats", "--compact")
        self.assertEqual(report["budget_stops"], 1)
        self.assertEqual(report["stopped_request_usage"]["output_tokens"], 20)
        self.assertFalse(report["usage"])
        self.cmd("apply", stopped["id"], "--reviewed", exit=2)
        self.cmd("review", stopped["id"], "--review", "rework", "--verification", "skipped")
        self.cmd("run", "--retry", stopped["id"], brief="first", exit=2)
        self.cmd("run", "--retry", stopped["id"], "--budget-output", "50", brief="first")
        for policy in ("warn", "stalled"):
            done = self.cmd(*args, "--budget-policy", policy, brief="stream-ok")
            self.assertEqual(done["execution"], "success")
            self.assertIsNone(done["budget"]["stopped"])
            self.assertEqual(done["budget"]["advice"]["limits_reached"], ["output"])
        self.assertEqual(self.src.read_text(), "prior\n")

    def test_stalled_early_stop_and_final_only_counters(self):
        extra = '''
    if brief == "stream-stalled":
        for n in range(2, 10):
            stage["messageId"] = str(n)
            send(type="system", subtype="usage_update",
                 _meta={"codebuddy.ai/turnUsage":{"stage":stage}})
        time.sleep(10)
'''
        self.cli.write_text(test_workflow.MOCK.replace('    if brief == "stream":',
                                                      extra + '    if brief == "stream":'))
        args = ("run", "--scope", "src/x.txt", "--task", "cap", "--budget-output", "100")
        stalled = self.cmd(*args, brief="stream-stalled", exit=1)
        self.assertEqual(stalled["budget"]["stopped"], "no_edit_after_eight_requests")
        self.assertLess(stalled["duration_ms"], 8000)
        self.assertFalse(stalled["resumable"])
        final = self.cmd("run", "--scope", "src/x.txt", "--task", "late", "--budget-output", "1",
                         "--budget-policy", "stop", brief="first")
        self.assertEqual(final["budget"]["mode"], "final_only")
        self.assertIsNone(final["budget"]["stopped"])

    def test_batch_preflight_and_isolated_review(self):
        rows = [dict(task="edit", scope=["src/x.txt"], context=["header.h"], brief="check",
                     strategy="focused", kind="tests", reference=["header.h:1-1"]),
                dict(task="new", scope=["new/deep.txt"], brief="new", kind="documentation",
                     login_source="dedicated")]
        plans = self.cmd("run-batch", "--dry-run", brief=json.dumps(rows))["plans"]
        self.assertEqual([p["kind"] for p in plans], ["test", "docs"])
        self.assertEqual(plans[0]["max_turns"], 12)
        self.assertEqual(plans[1]["login_source"], "dedicated")
        self.assertIn(["header.h", 1], plans[0]["inventory"])
        for bad in (dict(scope=["header.h"]), dict(scope=["src"]), dict(task="edit"),
                    dict(brief=""), dict(reference=["missing.py"]), dict(unsupported=True)):
            self.cmd("run-batch", brief=json.dumps([rows[0], dict(rows[1], **bad)]), exit=2)
        self.assertEqual(self.cmd("stats")["attempts"], 0)
        result = self.cmd("run-batch", brief=json.dumps(rows))
        ids = [r["id"] for r in result["runs"]]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(self.src.read_text(), "prior\n")
        self.assertFalse((self.repo / "new/deep.txt").exists())
        self.assertEqual(len(self.cmd("inspect", *ids)["runs"]), 2)
        self.cmd("apply", *ids, "--reviewed")
        self.assertEqual((self.repo / "new/deep.txt").read_text(), "first\n")

    def test_pending_paths_and_wait_any(self):
        rows = [dict(task=f"worker-{i}", scope=[f"src/new{i}.txt"], context=["header.h"],
                     brief=f"hold src/new{i}.txt") for i in range(2)]
        job = self.background("run-batch", brief=json.dumps(rows))
        markers = self.ready(2)
        found = self.cmd("pending", "--compact", "--readonly", "--path", "header.h")["pending"]
        self.assertEqual(len(found), 2)
        self.assertEqual(self.cmd("pending", "--path", "headers")["pending"], [])
        ids = [row["id"] for row in found]
        self.assertTrue(self.cmd("wait", *ids, "--timeout", "0")["timed_out"])
        markers[0].with_name("release").touch()
        ready = self.cmd("wait", *ids, "--any", "--timeout", "5", "--compact")
        self.assertEqual(len(ready["ready"]), 1)
        self.assertFalse(ready["timed_out"])
        markers[1].with_name("release").touch()
        self.assertEqual(sorted(self.cmd("wait", *ids, "--timeout", "5")["ready"]), sorted(ids))
        out, err = job.communicate(timeout=6)
        self.assertEqual(job.returncode, 0, err)
        self.assertEqual(len(json.loads(out)["runs"]), 2)
        self.assertEqual(len(self.cmd("pending", "--path", "src/new1.txt")["pending"]), 1)
        self.cmd("wait", "0" * 32, "--timeout", "0", exit=2)
