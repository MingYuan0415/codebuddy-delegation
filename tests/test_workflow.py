"""Offline end-to-end checks with a fake native CLI and real Git/Bubblewrap."""

import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/delegate.py"
# Freeze the command's clock before importing the installed entry point.
FROZEN_CLOCK = """
from datetime import datetime
from pathlib import Path
import runpy, sys
stamp, sys.argv = sys.argv[1], sys.argv[2:]
sys.path.insert(0, str(Path(sys.argv[0]).parent))
import model_schedule
class Clock(datetime):
    @classmethod
    def now(cls, tz):
        return datetime.fromisoformat(stamp).astimezone(tz)
model_schedule.datetime = Clock
runpy.run_path(sys.argv[0], run_name="__main__")
"""
MOCK = r"""#!/usr/bin/python3
import json,os,sys,time
from pathlib import Path
if "--version" in sys.argv:
    print("mock version")
    sys.exit()
if "--help" in sys.argv:
    print("example (kimi-k3.2-flash, deepseek-v4.1-flash)")
    sys.exit()
assert str(Path.cwd()) == "/work"
assert not os.environ.get("FAKE_SECRET")
assert not any(Path(p).exists() for p in ["/home/worker/.codex", "/mnt/c", ".git", "sdkconfig", ".env", "notes.private"])
assert "--strict-mcp-config" in sys.argv
brief = sys.stdin.read().strip().splitlines()[-1]
if brief == "limit":
    print("Max turns (18) exceeded",file=sys.stderr)
    sys.exit()
if brief == "timeout":
    time.sleep(10)
    sys.exit()
if brief == "invalid":
    print("not json")
    sys.exit()
if brief.startswith("Model and login"):
    print(json.dumps([{"type":"message","providerData":{"model":sys.argv[sys.argv.index("--model")+1]}},
                      {"type":"result","subtype":"success","is_error":False,"result":"OK"}]))
    sys.exit()
target = "src/x.txt"
if brief.startswith("hold "):
    target = brief.split(" ", 1)[1]
    session = sys.argv[sys.argv.index("--session-id") + 1]
    Path("ready").write_text(session)
    until = time.monotonic() + 20
    while not Path("release").exists():
        assert time.monotonic() < until
        time.sleep(.02)
    Path("ready").unlink()
    Path("release").unlink()
if brief == "check":
    assert Path("header.h").read_text() == "contract"
    assert not os.access("header.h",os.W_OK)
    assert Path(target).read_text() == "prior\n"
if brief == "fix":
    assert Path(target).read_text() == "first\n"
if brief == "two":
    Path("src/y.txt").write_text("y\n")
if brief == "outside":
    target = "other.txt"
if brief == "new":
    target = "new/deep.txt"
if brief == "submodule":
    target = "sub/file.txt"
if brief == "symlink":
    Path("src/link.txt").symlink_to("/etc/passwd")
if brief == "delete":
    Path(target).unlink()
elif brief != "noop":
    Path(target).parent.mkdir(parents=True,exist_ok=True)
    Path(target).write_text("correct\n" if brief=="fix" else "first\n")
if brief == "reported-outside":
    target = "/tmp/outside"
else:
    target = "/work/"+target
name = sys.argv[sys.argv.index("--model")+1] if brief != "wrong" else "other"
if brief.startswith("stream"):
    assert sys.argv[sys.argv.index("--output-format")+1] == "stream-json"
    def send(**data):
        print(json.dumps(data),flush=True)
    requested = name
    if brief == "stream-free":
        name += "-free"
    counts=dict(input_tokens=100,output_tokens=20,cache_read_input_tokens=80,reasoning_tokens=12)
    stage=dict(source="model",model=name,messageId="one",id="model:one",usage=counts)
    send(type="system",subtype="init",model=requested)
    send(type="system",subtype="usage_update",_meta={"codebuddy.ai/turnUsage":{"stage":stage}})
    if brief == "stream":
        Path("ready").write_text("1")
        until = time.monotonic() + 10
        while not Path("release").exists():
            assert time.monotonic() < until
            time.sleep(.02)
        Path("ready").unlink()
        Path("release").unlink()
    if brief == "stream-outside":
        target = "/work/wrong.txt"
    call=dict(type="tool_use",name="Edit",input={"file_path":target})
    send(type="assistant",message=dict(model=name,id="one",usage=counts,content=[call]))
    if brief == "stream-limit":
        send(type="result", subtype="error_during_execution", is_error=True, usage=counts,
             errors=["Max turns (18) exceeded"])
        sys.exit()
    send(type="result",subtype="success",is_error=False,usage=counts,
         _meta={"codebuddy.ai/turnUsage":{"stages":[stage]}},modelUsage={requested:counts},result="OK")
    sys.exit()
call = {"type":"function_call","name":"Edit","providerData":{"model":name,"usage":{"requests":1}},
        "arguments":json.dumps({"file_path":target})}
if brief == "tool":
    call["name"]="Shell"
print(json.dumps([call,{"type":"result","subtype":"success","is_error":False,
                        "permission_denials": ["denied"] if brief=="denied" else [],
                        "result":json.dumps({"summary":"X"*1600,"commands":["tail"],"risks":"none"}),
                        "usage":{"input_tokens":100,"output_tokens":20,"cache_read_input_tokens":80}}]))
"""


def git(cwd, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Case",
            "-c",
            "user.email=case@example.invalid",
            "-c",
            "protocol.file.allow=always",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        check=True,
        text=True,
    ).stdout


class Workspace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.src = self.repo / "src/x.txt"
        self.src.parent.mkdir()
        self.src.write_text("clean\n")
        (self.repo / "header.h").write_text("contract")
        (self.repo / ".gitignore").write_text("sdkconfig\nnotes.private\n")
        git(self.repo, "init", "-q")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "seed")
        self.src.write_text("prior\n")
        (self.repo / "sdkconfig").write_text("fake")
        (self.repo / "notes.private").write_text("fake")
        (self.repo / ".env").write_text("fake")
        self.cli = self.tmp / "codebuddy"
        self.cli.write_text(MOCK)
        self.cli.chmod(0o700)
        self.store = self.tmp / "instance"
        self.env = {
            **os.environ,
            "PATH": str(self.tmp) + ":" + os.environ["PATH"],
            "HOME": str(self.tmp),
            "CBD_INSTANCE": str(self.store),
            "FAKE_SECRET": "x",
        }
        self.cmd("enable")

    def cmd(self, *args, brief="", exit=0, raw=False, at=None):
        clock = ["-c", FROZEN_CLOCK, at] if at else []
        proc = subprocess.run(
            [sys.executable, "-B", *clock, str(SCRIPT), *args],
            input=brief,
            text=True,
            cwd=self.repo,
            env=self.env,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, exit, (args, brief, proc.stderr, proc.stdout[:512]))
        if raw:
            return proc.stdout
        return json.loads(proc.stderr if exit == 2 else proc.stdout)

    def run_one(self, brief, scope="src/x.txt", exit=0):
        return self.cmd(
            "run",
            "--task",
            "example",
            "--scope",
            scope,
            "--context",
            "header.h",
            brief=brief,
            exit=exit,
        )

    def approve(self, r):
        return self.cmd("review", r, "--review", "passed", "--verification", "pending")

    def background(self, *args, brief):
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=self.repo,
            env=self.env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)

        self.addCleanup(stop)
        proc.stdin.write(brief)
        proc.stdin.close()
        proc.stdin = None
        return proc

    def ready(self, count):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            ready = list((self.store / "cache/runs").glob("*/work/ready"))
            if len(ready) == count and all(p.stat().st_size for p in ready):
                return ready
            time.sleep(0.02)
        self.fail("Expected sandbox workers did not all start")

    def test_four_way_concurrency(self):
        workers = []
        for i in range(4):
            target = f"src/new{i}.txt"
            workers.append(
                self.background(
                    "run",
                    "--scope",
                    target,
                    "--context",
                    "header.h",
                    "--task",
                    f"task-{i}",
                    brief="hold " + target,
                )
            )
        ready = self.ready(4)
        self.assertEqual(len({p.read_text() for p in ready}), 4)
        state = self.cmd("status")
        self.assertEqual(state["active_runs"], 4)
        self.assertEqual(state["available_slots"], 0)
        ids = {r["id"] for r in state["active"]}
        denied = self.run_one("check", exit=2)
        self.assertEqual(denied["code"], "capacity")
        self.assertEqual(set(denied["active_runs"]), ids)
        for scope in ("src", "src/new1.txt", "header.h"):
            overlap = self.cmd("run", "--scope", scope, "--task", "another", brief="x", exit=2)
            self.assertEqual(overlap["code"], "scope_conflict")
            self.assertIn(overlap["run_id"], ids)
        for marker in ready:
            marker.with_name("release").touch()
        for worker in workers:
            out, err = worker.communicate(timeout=5)
            self.assertEqual(worker.returncode, 0, err)
            self.assertIn(json.loads(out)["id"], ids)
        self.assertEqual(self.cmd("status", "--compact")["available_slots"], 4)
        totals = self.cmd("stats")
        self.assertEqual(totals["attempts"], 4)
        self.assertEqual(totals["peak_parallel"], 4)
        self.assertLess(totals["active_ms"], totals["duration_ms"])

    def test_apply_conflict_and_stale_owner(self):
        key = self.run_one("check")["id"]
        worker = self.background(
            "run", "--task", "conflict", "--scope", "src", brief="hold src/x.txt"
        )
        self.ready(1)
        self.assertIn("+first", self.cmd("diff", key, raw=True))
        self.approve(key)
        error = self.cmd("apply", key, exit=2)
        self.assertEqual(error["code"], "scope_conflict")
        conflict = self.cmd(
            "run",
            "--scope",
            "out",
            "--context",
            "src/x.txt",
            "--task",
            "read",
            brief="check",
            exit=2,
        )
        self.assertEqual(conflict["code"], "scope_conflict")
        self.assertEqual(self.run_one("new", "new/deep.txt")["execution"], "success")
        worker.kill()
        worker.communicate(timeout=5)
        self.assertEqual(self.cmd("status", "--compact")["active_runs"], 0)
        self.cmd("apply", key)
        self.assertEqual(self.src.read_text(), "first\n")

    def test_parallel_limit_and_directory_snapshot(self):
        config = self.store / "config.json"
        settings = json.loads(config.read_text())
        config.write_text(json.dumps(dict(settings, max_parallel=1)))
        worker = self.background("run", "--task", "slow", "--scope", "src", brief="hold src/x.txt")
        marker = self.ready(1)[0]
        self.assertEqual(self.run_one("new", "new/deep.txt", exit=2)["code"], "capacity")
        (self.repo / "src/another.txt").write_text("external edit")
        marker.with_name("release").touch()
        out, err = worker.communicate(timeout=5)
        self.assertEqual(worker.returncode, 0, err)
        self.cmd("apply", json.loads(out)["id"], "--reviewed", exit=2)
        self.assertEqual(self.src.read_text(), "prior\n")
        self.assertEqual(self.cmd("status", "--compact")["available_slots"], 1)
        config.write_text(json.dumps(dict(settings, max_parallel=0)))
        self.cmd("status", "--compact", exit=2)

    def test_retry_chain_and_history(self):
        key = self.run_one("check")["id"]
        self.cmd("review", key, "--review", "rework", "--verification", "skipped")
        worker = self.background("run", "--retry", key, brief="hold src/x.txt")
        marker = self.ready(1)[0]
        for action in (("run", "--retry", key), ("review", key, "--reason", "correctness")):
            self.assertEqual(self.cmd(*action, brief="fix", exit=2)["code"], "chain_busy")
        marker.with_name("release").touch()
        worker.communicate(timeout=5)
        self.cmd("review", key, "--reason", "test", "--reason", "correctness")
        self.cmd("review", key, "--review", "passed", "--verification", "pending", exit=2)
        tasks = self.cmd("stats", "--tasks")["tasks"]
        self.assertEqual(tasks["reasons"], dict(test=1, correctness=1))
        self.assertEqual(tasks["functional_rate"], 0)
        self.assertEqual(tasks["reason_coverage"], 1)

    def test_reasons_and_thread_filter(self):
        self.env["CODEX_THREAD_ID"] = "a" * 32
        key = self.run_one("check")["id"]
        self.cmd("apply", key, "--reviewed")
        self.cmd(
            "review",
            key,
            "--review",
            "passed",
            "--verification",
            "passed",
            "--codex-fix",
            "--reason",
            "performance",
            "--reason",
            "simplification",
        )
        self.env["CODEX_THREAD_ID"] = "b" * 32
        self.run_one("new", "new/deep.txt")
        counts = self.cmd("stats", "--tasks", "--thread", "a" * 32)["tasks"]
        self.assertEqual(counts["first_pass"], 0)
        self.assertEqual(counts["functional_rate"], 1)
        self.assertEqual(counts["count"], 1)
        self.assertEqual(counts["reason_tasks"], dict(performance=1, simplification=1))

    def test_stream_before_completion_and_retry_limits(self):
        proc = self.background(
            "run",
            "--task",
            "meter",
            "--scope",
            "src/x.txt",
            "--budget-output",
            "25",
            "--budget-input",
            "200",
            "--budget-uncached",
            "40",
            brief="stream",
        )
        marker = self.ready(1)[0]
        self.assertTrue(select.select([proc.stderr], [], [], 3)[0])
        warning = json.loads(proc.stderr.readline())
        self.assertEqual(
            (warning["metric"], warning["percent"], warning["source"]), ("output", 80, "stream")
        )
        self.assertIsNone(proc.poll())
        marker.with_name("release").touch()
        out, err = proc.communicate(timeout=5)
        self.assertEqual(err, "")
        first = json.loads(out)
        self.assertEqual(first["usage_quality"], "matched")
        self.assertEqual(first["budget"]["totals"], dict(output=20, input=100, uncached=20))
        self.assertEqual(first["reasoning_tokens"], 12)
        self.assertEqual(first["model_requests"], 1)
        self.cmd("review", first["id"], "--review", "rework", "--verification", "skipped")
        second = self.cmd("run", "--retry", first["id"], brief="fix")
        self.assertEqual(second["budget"]["mode"], "final_only")
        self.assertEqual(second["budget"]["totals"], dict(output=40, input=200, uncached=40))
        self.assertEqual(len(second["budget"]["alerts"]), 5)
        self.assertIn(
            "Out-of-scope path or edit attempt", self.run_one("stream-outside", exit=1)["issues"]
        )
        limit = self.run_one("stream-limit", exit=1)
        self.assertIn("Max turns (18) exceeded", limit["issues"])
        self.assertEqual(self.cmd("stats")["turn_limit_hits"], 1)
        self.cmd("apply", limit["id"], "--reviewed", exit=2)

    def test_isolated_unittest_and_retention(self):
        tests = self.repo / "tools/tests"
        tests.mkdir(parents=True)
        (tests / "test_check.py").write_text(
            "import os,unittest\nfrom pathlib import Path\nclass Suite(unittest.TestCase):\n"
            " def test_check(self):\n"
            "  self.assertEqual(Path.home(), Path('/home/worker'))\n"
            "  self.assertFalse(Path('.git').exists())\n"
            "  self.assertFalse(os.getenv('FAKE_SECRET'))\n"
            "  Path('temporary').write_text('test')\n"
            "  self.assertEqual(Path('src/x.txt').read_text().strip(), 'correct')\n"
        )
        first = self.cmd(
            "run",
            "--task",
            "unit",
            "--check",
            "python-unittest",
            "--scope",
            "src/x.txt",
            "--context",
            "tools/tests",
            brief="initial",
        )
        self.assertEqual(first["proposal_check"]["status"], "failed", first["proposal_check"])
        self.assertIn("AssertionError", first["proposal_check"]["summary"])
        self.assertFalse((Path(first["log"]) / "work/temporary").exists())
        self.assertFalse((self.repo / "temporary").exists())
        self.cmd(
            "review",
            first["id"],
            "--review",
            "rework",
            "--verification",
            "skipped",
            "--reason",
            "correctness",
        )
        second, _ = self.compact("fix", first["id"])
        self.assertEqual(second["proposal_check"]["status"], "passed", second)
        self.assertEqual(self.src.read_text(), "prior\n")
        self.cmd("apply", second["id"], "--reviewed")
        event = self.cmd("review", second["id"], "--review", "passed", "--verification", "passed")
        self.assertEqual(event["retention"]["initial"]["retained_additions"], 0)
        self.assertEqual(event["retention"]["latest"]["identical_files"], 1)
        report = self.cmd("stats", "--tasks")["tasks"]
        self.assertEqual(report["retention"]["latest"]["file_rate"], 1)
        self.assertEqual(report["retention"]["initial"]["addition_rate"], 0)
        self.assertEqual(report["checks"]["first"]["rate"], 0)
        self.assertEqual(report["checks"]["retry"]["rate"], 1)

    def test_expired_at_verification(self):
        run = self.run_one("check")
        self.cmd("apply", run["id"], "--reviewed")
        Path(run["log"]).rename(self.tmp / "expired")
        event = self.cmd("review", run["id"], "--review", "passed", "--verification", "passed")
        self.assertIsNone(event["retention"]["latest"])
        tasks = self.cmd("stats", "--tasks")["tasks"]
        self.assertEqual(tasks["final_pass"], 1)
        self.assertEqual(tasks["retention"]["initial"]["coverage"], 0)

    def test_check_argv(self):
        args = ("run", "--task", "compile", "--scope", "src/x.txt", "--check-timeout", "2")
        code = (
            "import socket,subprocess\n"
            "assert all(name == 'lo' for _, name in socket.if_nameindex())\n"
            "subprocess.run(['cc','-x','c','-','-o','check'],check=True,"
            "input=b'int main(void){return 0;}')\nsubprocess.run(['./check'],check=True)"
        )
        for argv, expected in (
            (["python3", "-c", code], "passed"),
            (["python3", "-c", "import sys; sys.exit(1)"], "failed"),
            (["/no-such-program"], "unavailable"),
            (["sleep", "5"], "timeout"),
        ):
            with self.subTest(expected=expected):
                check = self.cmd(*args, "--check-argv", json.dumps(argv), brief="first")[
                    "proposal_check"
                ]
                self.assertEqual(check["status"], expected, check)
        self.cmd(*args, "--check-argv", "[]", brief="first", exit=2)
        self.assertFalse((self.repo / "check").exists())
        flagged = self.cmd(*args, "--check-argv", '["true"]', brief="wrong", exit=1)
        self.assertEqual(flagged["proposal_check"]["status"], "skipped")

    def compact(self, brief="check", retry=None):
        args = (
            ("--retry", retry)
            if retry
            else ("--task", "edit", "--scope", "src/x.txt", "--context", "header.h")
        )
        header, body = self.cmd("run", "--compact", *args, brief=brief, raw=True).split("\n", 1)
        self.assertTrue(body.endswith("-- end review\n"))
        return json.loads(header), body

    def test_free_alias_in_review_and_stats(self):
        model = "deepseek-v4.1-flash"
        args = ("run", "--task", "edit", "--scope", "src/x.txt", "--model")
        run = self.cmd(*args, model, brief="stream-free")
        self.assertEqual(run["models"], [model + "-free"])
        self.cmd("apply", run["id"], "--reviewed")
        self.assertEqual(self.src.read_text(), "first\n")
        self.cmd("review", run["id"], "--review", "passed", "--verification", "passed")
        stats = self.cmd("stats", "--model", model, "--group-by", "model", "--tasks")
        self.assertEqual((stats["runs"], stats["unverified"]), (1, 0))
        self.assertEqual(stats["groups"][0]["by"]["model"], model)
        self.assertEqual(stats["tasks"]["final_pass"], 1)
        self.assertEqual(stats["runs_detail"][0]["models"], [model + "-free"])
        wrong = self.cmd(*args, "kimi-k3.2-flash", brief="stream-free", exit=1)
        self.assertIn("Unexpected or unverified model", wrong["issues"])

    def test_schedule_across_lunch_with_real_sandbox(self):
        self.env["TZ"] = "America/Los_Angeles"
        earlier, later = "2026-12-25T03:59:59+00:00", "2026-12-25T04:00:00+00:00"
        args = ("run", "--task", "time", "--scope", "src/x.txt", "--context", "header.h")
        for stamp, expected in ((earlier, "kimi-k3.2-flash"), (later, "deepseek-v4.1-flash")):
            full = self.cmd("status", "--at", stamp)
            compact = self.cmd("status", "--compact", at=stamp)
            self.assertEqual(full["model"], expected)
            self.assertEqual(compact["model"], expected)
            self.assertEqual(self.cmd("doctor", "--online", at=stamp)["models"], [expected])
        self.cmd("status", "--at", "invalid", exit=2)
        first = self.cmd(*args, brief="check", at=earlier)
        self.assertEqual(first["models"], ["kimi-k3.2-flash"])
        self.assertEqual(first["selection"]["period"], "peak")
        self.cmd("review", first["id"], "--review", "rework", "--verification", "skipped")
        later_run = self.cmd("run", "--retry", first["id"], brief="fix", at=later)
        self.assertEqual(later_run["models"], ["deepseek-v4.1-flash"])
        self.assertEqual(later_run["selection"]["period"], "off_peak")
        self.assertTrue(later_run["has_delta"])
        self.assertEqual(self.src.read_text(), "prior\n")
        self.cmd("apply", later_run["id"], "--reviewed")
        self.assertEqual(self.src.read_text(), "correct\n")
        self.cmd("review", later_run["id"], "--review", "passed", "--verification", "passed")
        self.assertEqual(self.cmd("stats", "--tasks")["tasks"]["final_pass"], 1)
        grouped = self.cmd("stats", "--group-by", "model,kind")["groups"]
        self.assertEqual(len(grouped), 3)
        mixed = next(g for g in grouped if g["by"]["model"] == "mixed")
        self.assertEqual(mixed["tasks"]["final_pass"], 1)
        self.assertEqual(mixed["attempts"], 0)
        self.assertEqual(sum(g["usage"].get("output_tokens", 0) for g in grouped), 40)
        self.assertEqual(sum(g["tasks"]["count"] for g in grouped), 1)
        for model in ("kimi-k3.2-flash", "deepseek-v4.1-flash"):
            group = self.cmd("stats", "--model", model, "--tasks", "--compact")
            self.assertEqual(group["attempts"], 1)
            self.assertEqual(group["tasks"]["incomplete"], 1)

    def test_kind_is_advisory_and_history_escapes_text(self):
        instant = "2026-12-25T10:00"
        advice = self.cmd("status", "--compact", "--kind", "module", at=instant)
        self.assertEqual(advice["model"], "kimi-k3.2-flash")
        self.assertEqual(advice["suggestion"]["model"], "deepseek-v4.1-flash")
        task = "A|B <script>"
        run = self.cmd(
            "run",
            "--task",
            task,
            "--kind",
            "module",
            "--scope",
            "src/x.txt",
            brief="initial",
            at=instant,
        )
        self.assertEqual(run["models"], [advice["model"]])
        self.cmd("apply", run["id"], "--reviewed")
        self.cmd("review", run["id"], "--review", "passed", "--verification", "passed")
        advice = self.cmd("status", "--kind", "module", at=instant)
        self.assertEqual(advice["suggestion"]["samples"][advice["model"]], 1)
        self.assertEqual(self.cmd("stats", "--kind", "tool")["runs"], 0)
        report = self.cmd("stats", "--group-by", "model,kind", "--kind", "module")
        self.assertEqual(report["groups"][0]["tasks"]["median_output"], 20)
        self.assertEqual(report["weeks"][0]["tasks"]["complete_chains"], 1)
        self.assertEqual(report["runs_detail"][0]["projection"]["files"], 1)
        self.cmd("stats", "--group-by", "model,model", exit=2)
        html = self.cmd("stats", "--format", "html", "--codex", raw=True)
        self.assertNotIn("<script>", html)
        self.assertIn("A|B &lt;script&gt;", html)
        markdown = self.cmd("stats", "--format", "markdown", raw=True)
        self.assertIn(r"A\|B &lt;script&gt;", markdown)
        self.assertNotIn("A|B", self.cmd("stats", "--compact", "--format", "html", raw=True))

    def test_manual_selection_survives_retry(self):
        stamp = "2026-12-25T10:00:00+08:00"
        forced = "deepseek-v4.1-flash"
        first = self.cmd(
            "run",
            "--model",
            forced,
            "--task",
            "pin",
            "--scope",
            "src/x.txt",
            "--context",
            "header.h",
            brief="check",
            at=stamp,
        )
        self.assertEqual(first["models"], [forced])
        self.cmd("review", first["id"], "--review", "rework", "--verification", "skipped")
        second = self.cmd("run", "--retry", first["id"], brief="fix", at=stamp)
        self.assertEqual(second["models"], [forced])
        self.assertEqual(second["selection"]["source"], "explicit")
        self.assertEqual(self.cmd("status", "--compact", at=stamp)["model"], "kimi-k3.2-flash")
        self.assertEqual(
            self.cmd(
                "doctor", "--online", "--model", "kimi-k3.2-flash", at="2026-12-26T14:00:00+08:00"
            )["models"],
            ["kimi-k3.2-flash"],
        )

    def test_compact_review_then_apply(self):
        state = self.cmd("status", "--compact")
        self.assertTrue(state["enabled"])
        self.assertIn(state["model"], ("kimi-k3.2-flash", "deepseek-v4.1-flash"))
        info, view = self.compact()
        key = info["id"]
        entry = json.loads((self.store / "state/usage.jsonl").read_text().splitlines()[0])
        self.assertEqual(info["model"], entry["requested_model"])
        self.assertEqual(info["view"], "full")
        self.assertEqual(info["risks"], "none")
        self.assertTrue(Path(info["full_result"]).is_file())
        self.assertNotIn("X" * 100, view)
        self.assertNotIn("diff --git ", view)
        self.assertIn("-prior\n+first\n", view)
        self.assertEqual(self.src.read_text(), "prior\n")
        self.cmd("apply", key, exit=2)
        self.cmd("apply", key, "--reviewed")
        self.assertEqual(self.src.read_text(), "first\n")
        self.cmd("apply", key, "--reviewed", exit=2)
        stats = self.cmd("stats", "--tasks")
        self.assertEqual(stats["tasks"]["final_pass"], 0)
        records = (self.store / "state" / "usage.jsonl").read_text().splitlines()
        self.assertEqual(
            json.loads(records[-1])["approved_digest"], json.loads(records[0])["patch_digest"]
        )
        self.cmd("review", key, "--review", "passed", "--verification", "passed")
        self.assertEqual(self.cmd("stats", "--tasks")["tasks"]["first_pass"], 1)

    def test_compact_retry_and_rejection(self):
        info, _ = self.compact()
        key = info["id"]
        self.cmd("review", key, "--review", "rework", "--verification", "skipped")
        self.cmd("apply", key, "--reviewed", exit=2)
        second, delta = self.compact("fix", key)
        self.assertEqual(second["view"], "delta")
        self.assertIn("-first\n+correct", delta)
        self.assertNotIn("-prior", delta)
        self.cmd("apply", key, "--reviewed", exit=2)
        self.cmd("apply", second["id"], "--reviewed")
        self.assertEqual(self.src.read_text(), "correct\n")

    def test_compact_failure_preserves_pending_state(self):
        key = self.compact()[0]["id"]
        self.src.write_text("concurrent\n")
        self.cmd("apply", key, "--reviewed", exit=2)
        self.assertEqual(self.src.read_text(), "concurrent\n")
        self.assertEqual(self.cmd("stats")["review"], {"pending": 1})
        self.src.write_text("prior\n")
        self.cmd("disable")
        self.cmd("apply", key, "--reviewed", exit=2)
        self.cmd("enable")
        (self.store / "cache/runs" / key / "changes.patch").write_text("tampered")
        self.cmd("apply", key, "--reviewed", exit=2)
        for kind in ("outside", "wrong", "denied", "invalid"):
            failed = self.cmd(
                "run", "--task", "bad", "--compact", "--scope", "src/x.txt", brief=kind, exit=1
            )
            self.assertTrue(failed["issues"])
            self.cmd("apply", failed["id"], "--reviewed", exit=2)
        self.assertEqual(self.src.read_text(), "prior\n")

    def test_private_and_ignored(self):
        for target in ("sdkconfig", ".env", "notes.private", "/etc/passwd", "../a", ".git/config"):
            self.run_one("test", target, exit=2)
        (self.repo / "src/link").symlink_to("../sdkconfig")
        self.run_one("test", "src/link", exit=2)
        self.run_one("test", "src", exit=2)
        self.assertEqual(self.src.read_text(), "prior\n")

    def test_isolated_dirty_review_and_retry(self):
        r = self.run_one("check")
        self.assertEqual(self.src.read_text(), "prior\n")
        self.assertTrue(r["summary_truncated"])
        self.assertIn("tail", r["details"]["commands"])
        self.assertEqual(len(json.loads(Path(r["full_result"]).read_text())["summary"]), 1600)
        self.cmd("apply", r["id"], exit=2)
        self.cmd("review", r["id"], "--review", "rework", "--verification", "skipped")
        r2 = self.cmd("run", "--retry", r["id"], brief="fix")
        self.assertIn("-first", self.cmd("diff", r2["id"], "--delta", raw=True))
        self.assertIn("-prior", self.cmd("diff", r2["id"], raw=True))
        self.approve(r2["id"])
        self.cmd("apply", r2["id"])
        self.assertEqual(self.src.read_text(), "correct\n")
        self.cmd("apply", r2["id"], exit=2)
        self.cmd("review", r2["id"], "--review", "passed", "--verification", "passed")
        self.assertFalse(git(self.repo, "diff", "--cached", "--name-only"))
        report = self.cmd("stats", "--tasks", "--codex", "--project", ".")
        self.assertEqual(
            (report["attempts"], report["unique_files"], report["file_changes"]), (2, 1, 2)
        )
        self.assertEqual(report["tasks"]["final_pass"], 1)
        self.assertEqual(report["tasks"]["first_pass"], 0)
        self.assertEqual(report["model_requests"], 2)
        self.assertEqual(report["uncached_input"], 40)
        short = self.cmd("stats", "--compact", "--tasks", "--codex", "--project", ".")
        self.assertEqual(short["tasks"]["final_pass"], 1)
        self.assertEqual(short["tasks"]["incomplete"], 0)
        self.assertNotIn("details", short["tasks"])
        self.assertEqual(short["codex"]["unknown_runs"], 2)
        self.assertFalse(short["codex"]["complete"])
        self.assertIsNone(short["codex"]["usage"])
        self.assertEqual(short["usage"], report["usage"])
        self.assertLess(len(json.dumps(short)), len(json.dumps(report)))

    def test_guard_after_review(self):
        r = self.run_one("check")
        self.approve(r["id"])
        self.src.write_text("concurrent\n")
        self.cmd("apply", r["id"], exit=2)
        self.assertEqual(self.src.read_text(), "concurrent\n")
        self.src.write_text("prior\n")
        self.cmd("disable")
        self.cmd("apply", r["id"], exit=2)
        self.cmd("enable")
        (Path(r["log"]) / "changes.patch").write_text("changed")
        self.cmd("apply", r["id"], exit=2)
        self.assertEqual(self.src.read_text(), "prior\n")

    def test_submodule(self):
        source = self.tmp / "lib"
        source.mkdir()
        git(source, "init", "-q")
        (source / "file.txt").write_text("base\n")
        git(source, "add", ".")
        git(source, "commit", "-qm", "seed")
        git(self.repo, "submodule", "add", "-q", str(source), "sub")
        before = git(self.repo, "ls-files", "--stage")
        proc = self.background(
            "run", "--task", "lib", "--scope", "sub/file.txt", brief="hold sub/file.txt"
        )
        marker = self.ready(1)[0]
        original = self.repo
        self.repo = self.repo / "sub"
        self.assertEqual(self.cmd("status", "--compact")["active_runs"], 1)
        self.assertEqual(self.run_one("submodule", "sub", exit=2)["code"], "scope_conflict")
        self.assertEqual(self.run_one("check")["execution"], "success")
        self.repo = original
        marker.with_name("release").touch()
        proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0)
        r = self.run_one("submodule", "sub/file.txt")
        self.approve(r["id"])
        self.cmd("apply", r["id"])
        self.assertEqual((self.repo / "sub/file.txt").read_text(), "first\n")
        self.assertEqual(before, git(self.repo, "ls-files", "--stage"))

    def test_new_and_delete(self):
        r = self.run_one("new", "new/deep.txt")
        self.approve(r["id"])
        self.assertFalse((self.repo / "new").exists())
        self.cmd("apply", r["id"])
        self.assertEqual((self.repo / "new/deep.txt").read_text(), "first\n")
        r = self.run_one("delete")
        self.approve(r["id"])
        self.cmd("apply", r["id"])
        self.assertFalse(self.src.exists())

    def test_fail_closed(self):
        for brief in (
            "outside",
            "reported-outside",
            "wrong",
            "tool",
            "denied",
            "symlink",
            "noop",
            "invalid",
            "limit",
        ):
            with self.subTest(brief=brief):
                r = self.run_one(brief, exit=1)
                self.assertTrue(r["issues"])
                self.cmd(
                    "review", r["id"], "--review", "passed", "--verification", "pending", exit=2
                )
                self.cmd("apply", r["id"], exit=2)
                self.assertEqual(self.src.read_text(), "prior\n")
                self.assertFalse((self.repo / "other.txt").exists())
        cfg = self.store / "config.json"
        cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "timeout_seconds": 1}))
        self.assertIn("CLI timeout", self.run_one("timeout", exit=1)["issues"])
        (self.tmp / "bwrap").write_text("#!/bin/sh\nexit 1\n")
        (self.tmp / "bwrap").chmod(0o700)
        failed = self.run_one("test", exit=1)
        self.assertTrue(failed["issues"])
        self.assertEqual(self.src.read_text(), "prior\n")

    def test_overlap_and_unrelated_context(self):
        self.cmd(
            "run",
            "--task",
            "overlap",
            "--scope",
            "src",
            "--context",
            "src/x.txt",
            brief="check",
            exit=2,
        )
        r = self.run_one("check")
        self.approve(r["id"])
        (self.repo / "header.h").write_text("changed")
        self.cmd("apply", r["id"], exit=2)
        self.assertEqual(self.src.read_text(), "prior\n")

    def test_retry_restarts_after_failure(self):
        for kind in ("wrong", "denied", "limit"):
            rid = self.run_one(kind, exit=1)["id"]
            self.cmd("review", rid, "--review", "rework", "--verification", "skipped")
            new = self.cmd("run", "--retry", rid, brief="check")
            self.assertFalse(new["has_delta"])
            self.assertIn("-prior", self.cmd("diff", new["id"], raw=True))
            self.assertEqual(self.src.read_text(), "prior\n")

    def test_incremental_paths(self):
        r = self.run_one("two", "src")
        self.cmd("review", r["id"], "--review", "rework", "--verification", "skipped")
        r2 = self.cmd("run", "--retry", r["id"], brief="fix")
        report = self.cmd("stats", "--tasks")
        self.assertEqual(
            (report["file_changes"], report["changed_files"], report["unique_files"]), (3, 4, 2)
        )
        self.assertTrue(r2["has_delta"])
        self.assertNotIn("y.txt", self.cmd("diff", r2["id"], "--delta", raw=True))

    def test_crlf_bytes_and_staging(self):
        for policy in ("local", "global", "attributes"):
            with self.subTest(policy=policy):
                if policy == "local":
                    git(self.repo, "config", "core.autocrlf", "true")
                if policy == "global":
                    (self.tmp / ".gitconfig").write_text("[core]\n    autocrlf = true\n")
                if policy == "attributes":
                    (self.repo / ".gitattributes").write_text("*.txt text eol=crlf\n")
                self.src.write_bytes(b"index\r\n")
                git(self.repo, "add", "src/x.txt")
                self.src.write_bytes(b"prior\r\n")
                before = git(self.repo, "ls-files", "--stage")
                run = self.run_one("crlf")
                self.approve(run["id"])
                self.cmd("apply", run["id"])
                self.assertEqual(self.src.read_bytes(), b"first\n")
                self.assertEqual(before, git(self.repo, "ls-files", "--stage"))

    def test_doctor(self):
        item = self.cmd("doctor", "--online")
        self.assertEqual(item["login"], "verified")
        self.assertTrue(item["model_listed"])


if __name__ == "__main__":
    unittest.main()
