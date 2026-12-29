"""Offline integration of local login selection, focused dispatch and batch review."""

import json
import sys
import time
import unittest
from pathlib import Path

import test_workflow

sys.path.insert(0, str(test_workflow.ROOT / "scripts"))

import metrics
import progress
import sandbox


class MergedWorkflow(unittest.TestCase):
    setUp = test_workflow.Workspace.setUp
    cmd = test_workflow.Workspace.cmd
    run_one = test_workflow.Workspace.run_one
    background = test_workflow.Workspace.background
    ready = test_workflow.Workspace.ready

    def test_automatic_example_uses_only_kimi_context_and_yields_to_explicit_excerpts(self):
        (self.repo / "src/fake.py").write_text("# fixture\ndef sample():\n    pass\n")
        args = ("run", "--task", "fixture", "--kind", "mock", "--scope", "src/other.py",
                "--context", "src/fake.py", "--dry-run")
        kimi = self.cmd(*args, "--model", "kimi-k3.2-flash", brief="first")
        self.assertEqual(kimi["projection"]["auto_reference"], "src/fake.py:2-3")
        self.assertEqual(kimi["projection"]["files"], 1)
        specific = self.cmd(*args, "--model", "kimi-k3.2-flash", "--reference", "src/fake.py:1-1",
                            brief="first")
        self.assertNotIn("auto_reference", specific["projection"])
        other = self.cmd(*args, "--model", "deepseek-v4.1-flash", brief="first")
        self.assertEqual(other["projection"]["reference_bytes"], 0)

    def test_readonly_login_and_offline_check(self):
        self.cmd("doctor", "--login-source", "local", exit=1)
        auth = self.tmp / sandbox.AUTH
        auth.mkdir(parents=True)
        (auth / "marker").touch()
        (self.tmp / ".codebuddy").mkdir()
        for device in sandbox.DEVICES:
            (self.tmp / device).touch()
        (self.tmp / ".codebuddy/settings.json").touch()
        self.cli.write_text(test_workflow.MOCK.replace("target = \"src/x.txt\"", '''
auth = Path.home() / ".local/share/CodeBuddyExtension/Data/Public/auth"
assert (auth / "marker").is_file()
assert not os.access(auth, os.W_OK)
assert not os.access(auth / "marker", os.W_OK)
assert (Path.home() / ".codebuddy/device-id").is_file()
assert not (Path.home() / ".codebuddy/settings.json").exists()
target = "src/x.txt"'''))
        result = self.cmd("doctor", "--login-source", "local")
        self.assertEqual(result["login_mount"], "read-only")
        self.assertEqual(result["login"], "unchecked")
        offline = "from pathlib import Path; assert not (Path.home() / %r).exists()" % sandbox.AUTH
        item = self.cmd("run", "--task", "login", "--scope", "src/x.txt",
                        "--login-source", "local", "--check-argv",
                        json.dumps(["python3", "-c", offline]), brief="check_login")
        self.assertEqual(item["proposal_check"]["status"], "passed")
        self.assertEqual(item["login_source"], "local")
        self.assertEqual(self.cmd("status", "--compact")["login_source"], "dedicated")

    def test_focused_references_and_inherited_candidate(self):
        self.cli.write_text(test_workflow.MOCK.replace(
            "brief = sys.stdin.read().strip().splitlines()[-1]", r'''
text = sys.stdin.read()
brief = text.strip().splitlines()[-1]
assert sys.argv[sys.argv.index("--tools")+1] == "Read,Edit,Write"
if brief == "check":
    assert "2\twindow" in text and "outside-window" not in text
    assert not os.access("example.py", os.W_OK)
if brief == "fix":
    assert "1\tfirst" in text
'''))
        (self.repo / "example.py").write_text("outside-window\nwindow\noutside-window\n")
        one = self.cmd("run", "--task", "foo", "--kind", "regression", "--scope", "src/x.txt",
                       "--strategy", "focused", "--reference", "header.h",
                       "--reference", "example.py:2-2", brief="check")
        self.assertEqual(one["projection"]["files"], 3)
        self.cmd("review", one["id"], "--review", "rework", "--verification", "skipped")
        two = self.cmd("run", "--retry", one["id"], "--reference", "src/x.txt:1-1", brief="fix")
        self.assertEqual(two["strategy"], "focused")
        view = self.cmd("inspect", two["id"], "--since-parent", "--path", "src/x.txt", "--context", "0")
        self.assertIn("-first", view["diff"])
        self.assertNotIn("-prior", view["diff"])
        self.cmd("apply", two["id"], "--reviewed")
        self.cmd("review", two["id"], "--review", "passed", "--verification", "passed")
        report = self.cmd("stats", "--group-by", "strategy,prompt", "--strategy", "focused")
        self.assertEqual(report["tasks"]["brief_comparison_samples"], 1)
        self.assertEqual(report["tasks"]["details"][0]["brief_bytes"], 8)
        self.assertEqual(report["tasks"]["details"][0]["retained_bytes"], 8)
        self.assertEqual(report["exploration"]["samples"], 2)
        self.assertEqual(report["groups"][0]["by"]["strategy"], "focused")

    def test_grouped_report_formats(self):
        self.run_one("check")
        for fmt in ("markdown", "html"):
            report = self.cmd("stats", "--group-by", "strategy,prompt", "--format", fmt, raw=True)
            self.assertIn("standard", report)
            self.assertIn("提示词版本", report)
            self.assertIn("编辑前探索", report)

    def test_invalid_references(self):
        for ref in ("../x", ".env", "sdkconfig", "src/x.txt:0-1", "src/x.txt:4-4",
                    "src/x.txt:3-2", "notes.private", "missing.txt"):
            self.cmd("run", "--task", "bad", "--scope", "src/x.txt",
                     "--reference", ref, brief="check", exit=2)
        self.assertEqual(self.cmd("pending")["pending"], [])

    def test_batch_stale_then_apply(self):
        first = self.run_one("check")["id"]
        second = self.run_one("new", "new/deep.txt")["id"]
        ids = [first, second]
        self.assertEqual(len(self.cmd("inspect", *ids)["runs"]), 2)
        self.assertIn("new/deep.txt", self.cmd("inspect", second, "--path", "new/deep.txt",
                                              "--stat", "--format", "diff", raw=True))
        self.cmd("review", *ids, "--review", "passed", "--verification", "pending")
        dest = self.repo / "new/deep.txt"
        dest.parent.mkdir()
        dest.write_text("local")
        self.cmd("apply", *ids, exit=2)
        self.assertEqual(self.src.read_text(), "prior\n")
        self.assertEqual(dest.read_text(), "local")
        dest.unlink()
        self.cmd("apply", *ids)
        self.assertEqual(dest.read_text(), "first\n")
        self.assertEqual(self.src.read_text(), "first\n")
        self.cmd("review", *ids, "--review", "passed", "--verification", "passed")
        self.assertEqual(self.cmd("pending")["pending"], [])

    def test_batch_rejects_overlap_and_failed_review(self):
        one = self.run_one("check")["id"]
        two = self.run_one("check")["id"]
        bad = self.run_one("wrong", exit=1)["id"]
        self.cmd("apply", one, two, "--reviewed", exit=2)
        self.cmd("review", one, bad, "--review", "passed", "--verification", "pending", exit=2)
        self.assertEqual(self.src.read_text(), "prior\n")
        self.assertEqual([r["action"] for r in self.cmd("pending")["pending"]], ["review"] * 3)

    def test_live_pending_and_bounded_wait(self):
        args = ["run", "--task", "active", "--scope", "src/x.txt"]
        worker = self.background(*args, brief="stream")
        marker = self.ready(1)[0]
        waiter = self.background(*args, "--wait", "5", brief="first")
        time.sleep(.35)
        rows = self.cmd("pending", "--project", ".")["pending"]
        self.assertEqual(rows[0]["action"], "running")
        self.assertEqual(rows[0]["pre_edit_turns"], 1)
        marker.with_name("release").touch()
        worker.communicate(timeout=6)
        out, err = waiter.communicate(timeout=6)
        self.assertEqual(waiter.returncode, 0, err)
        self.assertGreater(json.loads(out)["queue_ms"], 100)


class Progress(unittest.TestCase):
    def test_signals_and_cost(self):
        usage = dict(input_tokens=10, output_tokens=3, cache_read_input_tokens=4)
        stages = [dict(id=i, messageId=str(i), credits=.1, usage=usage) for i in range(9)]
        turn = dict(kind="snapshot", stages=stages, total=dict(credits=.9, creditStatus="known"))
        records = []
        for i in range(3):
            records.append(dict(type="function_call", name="Read", message_id="0", call_id=i,
                                arguments=dict(file_path="/work/header.h")))
            records.append(dict(type="function_call_output", call_id=i,
                                output="x" * 22000, is_error=True))
        records.append(dict(type="function_call", name="Edit", message_id="8"))
        records.append(dict(type="result", _meta={"codebuddy.ai/turnUsage": turn}))
        data = progress.observe(records, ["header.h"])
        self.assertEqual(data["signals"], dict(pre_edit_turns=8, max_no_tool_streak=7,
                                                read_errors=3, pre_edit_read_bytes=66000))
        self.assertEqual(data["reference_reads"], 3)
        self.assertEqual(data["pre_edit_credits"], .8)
        self.assertEqual(data["pre_edit_usage"]["input_tokens"], 80)
        self.assertEqual(data["first_edit_turn"], 9)
        sample = dict(progress=data, projection=dict(brief_bytes=7))
        self.assertEqual(metrics.chain_cost([sample, sample], True)["credits"], 1.8)
        self.assertIsNone(metrics.chain_cost([sample, {}], True)["credits"])
