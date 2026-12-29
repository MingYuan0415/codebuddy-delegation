"""Verify offline-only test inputs using a disposable Git checkout and mock CLI."""

import json
import os
import unittest
from pathlib import Path

import test_auto_checks
import test_workflow


ASSET = "assets/sample.bin"
SECRET = b"OFFLINE_PAYLOAD"
PY_TEST = '''from pathlib import Path
import os, unittest
class Sample(unittest.TestCase):
    def test_bytes(self):
        p = Path("assets/sample.bin")
        self.assertFalse(os.access(p, os.W_OK))
        self.assertEqual(p.read_bytes()[:2], bytes([0, 255]))
'''
C_TEST = '''int value(void);
int main(void) { return value() != 42; }
'''


class CheckInputs(unittest.TestCase):
    setUp = test_workflow.Workspace.setUp
    cmd = test_workflow.Workspace.cmd
    proposal = test_auto_checks.AutoChecks.proposal

    def asset(self):
        path = self.repo / ASSET
        path.parent.mkdir()
        path.write_bytes(b"\0\xff" + SECRET)
        test_workflow.git(self.repo, "add", ASSET)
        return path

    def worker(self, target, body):
        self.cli.write_text(test_workflow.MOCK.replace(
            'target = "src/x.txt"', f'''
assert not Path("assets").exists()
assert not Path("src/value.c").exists()
target = {target!r}
''').replace('"correct\\n" if brief=="fix" else "first\\n"', repr(body)))

    def assert_no_payload(self):
        for path in self.store.rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET, path.read_bytes(), str(path))

    def test_asset_is_offline_readonly_temporary_and_checked_on_apply(self):
        path = self.asset()
        original = path.read_bytes()
        self.worker("tests/test_bytes.py", PY_TEST)
        args = ("run", "--scope", "tests/test_bytes.py", "--task", "bytes", "--check-asset", ASSET)
        plan = self.cmd(*args, "--dry-run", brief="probe")
        self.assertEqual(plan["check_assets"], [ASSET])
        self.assertEqual(plan["check_contexts"], [ASSET])
        self.assertEqual(plan["projection"]["files"], 0)
        run = self.cmd(*args, brief="probe")
        self.assertEqual(run["check_level"], "runtime", run)
        self.assertEqual(self.cmd("pending", "--path", ASSET)["pending"][0]["id"], run["id"])
        self.assertEqual([p.name for p in (Path(run["log"]) / "check-inputs").iterdir()], ["before.json"])
        self.assert_no_payload()
        path.write_bytes(original + b"*")
        preview = self.cmd("recheck", run["id"], "--dry-run", "--readonly")
        self.assertEqual(preview["check_assets"], [ASSET])
        self.assertIn(ASSET, preview["apply_blocked"])
        self.assertNotIn("recheck_result", self.cmd("inspect", run["id"]))
        result = self.cmd("recheck", run["id"], "--record")
        self.assertEqual(result["check_level"], "runtime")
        self.assertIn(ASSET, result["apply_blocked"])
        self.assertTrue(self.cmd("inspect", run["id"])["recheck_result"]["apply_blocked"])
        self.cmd("apply", run["id"], "--reviewed", exit=2)
        path.write_bytes(original)
        test_workflow.git(self.repo, "restore", "--staged", ASSET)
        self.cmd("apply", run["id"], "--reviewed", exit=2)
        test_workflow.git(self.repo, "add", ASSET)
        self.cmd("apply", run["id"], "--reviewed")
        self.assertEqual(path.read_bytes(), original)

    def test_asset_failures_keep_only_diagnostics(self):
        self.asset()
        body = PY_TEST.replace("[:2]", "")
        run = self.proposal("test_bytes.py", body, "--check-asset", ASSET)
        check = run["proposal_check"]
        self.assertEqual(check["cause"], "assertion")
        self.assertEqual(check["location"], dict(path="test_bytes.py", line=7))
        self.assertNotIn("summary", check)
        key = self.proposal("test_bytes.py", body, "--check", "deferred")["id"]
        result = self.cmd("recheck", key, "--check-asset", ASSET, exit=1)
        self.assertTrue(result["recorded"])
        self.assertEqual(result["proposal_check"]["cause"], "assertion")
        command = ["python3", "-c", f"print(open('{ASSET}', 'rb').read()); raise SystemExit(1)"]
        result = self.cmd("recheck", key, "--check-argv", json.dumps(command),
                          "--check-asset", ASSET, exit=1)
        self.assertNotIn("summary", result["proposal_check"])
        self.assert_no_payload()

    def test_asset_needs_one_regular_indexed_path_separate_from_projection(self):
        path = self.asset()
        (self.repo / "link").symlink_to(path)
        test_workflow.git(self.repo, "add", "link")
        (self.repo / "other.bin").write_bytes(b"\xff")
        args = ("run", "--dry-run", "--scope", "test_x.py", "--task", "check")
        for name in (".env", "sdkconfig", "notes.private", "link", "other.bin", "assets",
                     "../test", str(path), "assets/*.bin", "assets/bad.bin", "test_x.py"):
            with self.subTest(name=name):
                self.cmd(*args, "--check-asset", name, brief="probe", exit=2)
        for options in (("--context", ASSET), ("--scope", ASSET),
                        ("--check-asset", ASSET, "--context", "assets"),
                        ("--check-asset", ASSET, "--check", "deferred")):
            self.cmd(*args, *options, brief="probe", exit=2)
        for name in (ASSET, "other.bin"):
            error = self.cmd(*args, "--check-context", name, brief="probe", exit=2)
            self.assertIn("--check-asset", str(error))
        os.link(path, self.repo / "linked")
        self.cmd(*args, "--check-asset", ASSET, brief="probe", exit=2)
        self.assertEqual(self.cmd("stats")["attempts"], 0)

    def test_asset_in_initialized_submodule(self):
        git = test_workflow.git
        lib = self.tmp / "lib"
        lib.mkdir()
        git(lib, "init", "-q")
        (lib / "sample.bin").write_bytes(b"\0\xff" + SECRET)
        git(lib, "add", ".")
        git(lib, "commit", "-qm", "seed")
        git(self.repo, "submodule", "add", "-q", str(lib), "assets")
        run = self.proposal("test_data.py", PY_TEST, "--check-asset", ASSET)
        self.assertEqual(run["check_level"], "runtime", run)
        self.assert_no_payload()

    def test_deferred_preview_checks_inputs_without_running_or_recording_a_command(self):
        self.asset()
        (self.repo / "src/value.c").write_text("int value(void) { return 42; }\n")
        key = self.proposal("test_value.c", C_TEST, "--check", "deferred")["id"]
        ledger = self.store / "state/usage.jsonl"
        original = ledger.read_bytes()
        args = ("recheck", key, "--dry-run", "--check-asset", ASSET)
        plan = self.cmd(*args, "--check-source", "src/value.c")
        self.assertEqual(plan["check_contexts"], [ASSET, "src/value.c"])
        self.assertEqual(plan["check"], "c-test")
        self.assertEqual(plan["check_sources"], ["src/value.c"])
        command = self.cmd(*args, "--check-argv", '["false"]')
        self.assertEqual(command["check"], "argv")
        self.assertNotIn("proposal_check", command)
        self.cmd(*args, "--record", exit=2)
        self.cmd(*args, "--check-asset", "missing.bin", exit=2)
        self.assertEqual(ledger.read_bytes(), original)
        self.assert_no_payload()

    def test_check_source_links_executes_and_protects_a_separate_input(self):
        source = self.repo / "src/value.c"
        source.write_text("int value(void) { return 42; }\n")
        self.worker("test_value.c", C_TEST)
        args = ("run", "--scope", "test_value.c", "--task", "sum")
        missing = self.cmd(*args, "--check-context", "src/value.c", brief="first")
        self.assertEqual(missing["proposal_check"]["cause"], "missing_symbol")
        self.assertIn("check_source", missing["proposal_check"]["hint"])
        options = ("--check-source", "src/value.c", "--check-source", "src/value.c", "--check-ubsan")
        plan = self.cmd(*args, *options, "--dry-run", brief="first")
        self.assertEqual(plan["check"], "c-test")
        self.assertEqual(plan["check_sources"], ["src/value.c"])
        self.assertTrue(plan["check_ubsan"])
        item = self.cmd(*args, *options, brief="first")
        self.assertTrue(item["proposal_check"]["ubsan"])
        self.assertEqual(item["check_level"], "runtime", item)
        source.write_text("int value(void) { return 41; }\n")
        result = self.cmd("recheck", item["id"], exit=1)
        self.assertEqual(result["check_level"], "failed")
        self.assertIn("src/value.c", result["apply_blocked"])
        self.cmd("apply", item["id"], "--reviewed", exit=2)

    def test_projected_source_and_batch_dependencies(self):
        (self.repo / "src/value.c").write_text("int value(void) { return 42; }\n")
        self.asset()
        item = self.proposal("test_val.c", C_TEST, "--context", "src/value.c",
                             "--check-source", "src/value.c")
        self.assertEqual(item["check_level"], "runtime", item)
        row = dict(task="sum", brief="test", scope=["test_val.c"], check_source=["src/value.c"],
                   check_ubsan=True, check_asset=[ASSET])
        result = self.cmd("run-batch", brief=json.dumps([row]))
        self.assertFalse(result["checks_to_review"])
        self.assertTrue(result["runs"][0]["proposal_check"]["ubsan"])
        edit = dict(task="edit", brief="edit", scope=["src/value.c"])
        for rows in ([row, edit], [edit, row]):
            error = self.cmd("run-batch", "--dry-run", brief=json.dumps(rows), exit=2)
            self.assertEqual(error["code"], "scope_conflict")
        for change in (dict(check_source="src/value.c"), dict(check_asset=ASSET),
                       dict(check_ubsan=1), dict(check="c-syntax")):
            self.cmd("run-batch", "--dry-run", brief=json.dumps([dict(row, **change)]), exit=2)

    def test_ubsan_reports_candidate_location_without_paid_retry(self):
        body = ("int main(void) {\n  volatile int zero = 0;\n  return 5 / zero;\n}\n")
        item = self.proposal("test_ub.c", body, "--check-ubsan", "--retry-on-check-failure")
        check = item["proposal_check"]
        self.assertEqual(check.get("cause"), "undefined_behavior", item)
        self.assertEqual(check["location"], dict(path="test_ub.c", line=3))
        self.assertFalse(item["check_retry"])
        self.assertEqual(self.cmd("stats")["attempts"], 1)
        (self.repo / "src/value.c").write_text("int value(void) { return 42; }\n")
        for options in (("--check-source", "header.h"), ("--check-source", "missing.c"),
                        ("--check-source", "src/value.c"), ("--check-ubsan", "--check", "c-syntax"),
                        ("--check-ubsan",)):
            self.cmd("run", "--task", "bad", "--scope", "test.py", "--dry-run", *options,
                     brief="test", exit=2)
