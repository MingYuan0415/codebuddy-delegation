"""Exercise automatic checks with a mock provider and the real offline sandbox."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

import test_workflow


class AutoChecks(unittest.TestCase):
    setUp = test_workflow.Workspace.setUp
    cmd = test_workflow.Workspace.cmd

    def proposal(self, name, body, *options, kind="test"):
        self.cli.write_text(test_workflow.MOCK.replace('target = "src/x.txt"',
                                                        "target = " + repr(name)).replace(
            '"correct\\n" if brief=="fix" else "first\\n"', repr(body)))
        return self.cmd("run", "--task", "probe", "--scope", name, "--kind", kind, *options,
                        brief="probe")

    def test_python_auto_and_opt_out(self):
        source = '''
from pathlib import Path
import os, socket, unittest
class Test(unittest.TestCase):
    def test_offline(self):
        assert Path.cwd() == Path("/work")
        assert all(name == 'lo' for _, name in socket.if_nameindex())
        assert not (Path.home() / ".codebuddy").exists()
        assert "FAKE_SECRET" not in os.environ
        Path("scratch").touch()
        self.assertEqual(2 + 2, 4)
'''
        name = "tests/test_math.py"
        item = self.proposal(name, source)
        result = item["proposal_check"]
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(result["performed"], ["python-unittest"])
        self.assertFalse((self.repo / "scratch").exists())
        self.assertFalse((self.store / "cache/runs" / item["id"] / "work/scratch").exists())
        self.assertFalse((self.repo / name).exists())
        fail = self.proposal(name, source.replace("+ 2", "+ 3"))["proposal_check"]
        self.assertEqual(fail["status"], "failed")
        self.assertIn("AssertionError", fail["summary"])
        self.assertIsNone(self.proposal(name, source, "--check", "none")["proposal_check"])
        missing = self.proposal(name, "import unittest, absent_package_12345")["proposal_check"]
        self.assertEqual(missing["status"], "unavailable")

    def test_syntax_and_early_exit(self):
        check = self.proposal("api.py", "raise RuntimeError('do not execute')",
                              kind="implementation")["proposal_check"]
        self.assertEqual(check["performed"], ["python-syntax"])
        check = self.proposal("broken.py", "if False\n", kind="module")["proposal_check"]
        self.assertEqual(check["status"], "failed")
        self.assertIn("SyntaxError", check["summary"])
        check = self.proposal("test_empty.py", "import unittest, sys\nsys.exit(0)")["proposal_check"]
        self.assertEqual(check["status"], "failed")

    def test_standalone_c_and_syntax_only(self):
        c = "#include <assert.h>\nint main(void) { assert(1); return 0; }\n"
        test = self.proposal("test_example.c", c)["proposal_check"]
        self.assertEqual(test.get("performed"), ["c-test"], test)
        bad = c.replace("return 0", "return 1")
        self.assertEqual(self.proposal("test_x.c", bad)["proposal_check"]["status"], "failed")
        check = self.proposal("test_x.c", bad, "--check", "c-syntax")["proposal_check"]
        self.assertEqual(check["performed"], ["c-syntax"])
        check = self.proposal("fixture.c", "void f(void) {}\n")["proposal_check"]
        self.assertEqual(check["performed"], ["c-syntax"])
        self.assertIsNone(self.proposal("app.c", bad, kind="implementation")["proposal_check"])

    def test_offline_input_is_excluded_from_worker_and_rechecked_at_apply(self):
        header = self.repo / "support/driver/calibration.h"
        header.parent.mkdir(parents=True)
        header.write_text("#define EXPECTED 42\n")
        name = "support/driver/calibration.h"
        self.cli.write_text(test_workflow.MOCK.replace(
            'target = "src/x.txt"',
            'assert not Path("support").exists()\ntarget = "test_probe.c"'
        ).replace('"correct\\n" if brief=="fix" else "first\\n"',
                  repr('#include "driver/calibration.h"\nint main(void){ return EXPECTED != 42; }\n')))
        args = ("run", "--task", "sensor", "--scope", "test_probe.c", "--kind", "test")
        for bad in (".env", "../unsafe", "test_probe.c", "missing.h"):
            self.cmd(*args, "--check-context", bad, exit=2, brief="test")
        item = self.cmd(*args, "--check-context", name, brief="test")
        self.assertEqual(item["proposal_check"].get("performed"), ["c-test"], item)
        self.assertFalse((Path(item["log"]) / "work/support").exists())
        self.assertEqual(self.cmd("pending", "--path", name)["pending"][0]["id"], item["id"])
        header.write_text("#define EXPECTED 1\n")
        self.cmd("apply", item["id"], "--reviewed", exit=2)
        self.assertFalse((self.repo / "test_probe.c").exists())
        header.write_text("#define EXPECTED 42\n")
        self.cmd("apply", item["id"], "--reviewed")

    def test_only_explicit_packages_in_offline_check(self):
        python = self.tmp / "venv/bin/python"
        subprocess.run([sys.executable, "-B", "-m", "venv", "--without-pip", self.tmp / "venv"],
                       check=True, env=self.env)
        modules = Path(subprocess.check_output(
            [python, "-B", "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"],
            text=True, env=self.env,
        ).strip())
        for name in ("check_example", "other_example"):
            (modules / name).mkdir()
            (modules / name / "__init__.py").write_text("answer = 42\n")
            libs = modules / (name + ".libs")
            libs.mkdir()
            (libs / "marker").write_text(name)
        self.cli.write_text(test_workflow.MOCK.replace(
            'target = "src/x.txt"', 'assert not Path("/opt/check-packages").exists()\ntarget = "src/x.txt"'
        ))
        code = ("import check_example, importlib.util, os, pathlib\n"
                "assert check_example.answer == 42\n"
                "assert not os.access(check_example.__file__, os.W_OK)\n"
                "root = pathlib.Path(check_example.__file__).parents[1]\n"
                "assert (root/'check_example.libs/marker').read_text() == 'check_example'\n"
                "assert not os.access(root/'check_example.libs/marker', os.W_OK)\n"
                "assert not (root/'other_example.libs').exists()\n"
                "assert importlib.util.find_spec('other_example') is None\n")
        args = [python, "-B", test_workflow.SCRIPT, "run", "--scope", "src/x.txt", "--task", "pkg",
                "--check-argv", json.dumps(["python3", "-c", code]), "--check-package"]
        for name in ("../check_example", "/etc", "absent_package"):
            result = subprocess.run([*args, name], cwd=self.repo, env=self.env,
                                    input="test", capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
        result = subprocess.run([*args, "check_example"], cwd=self.repo, env=self.env,
                                input="test", capture_output=True, text=True, check=True)
        check = json.loads(result.stdout)["proposal_check"]
        self.assertEqual(check["status"], "passed", check)
        libs = modules / "check_example.libs"
        libs.rename(modules / "original")
        libs.symlink_to(modules / "original")
        rejected = subprocess.run([*args, "check_example", "--dry-run"], cwd=self.repo, env=self.env,
                                  input="test", capture_output=True, text=True)
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("check_example.libs", rejected.stderr)

    def test_batch_reports_advisory_check_failure_separately(self):
        rows = [dict(task="check", scope=["src/x.txt"], brief="first", check_argv=["false"])]
        result = self.cmd("run-batch", brief=json.dumps(rows))
        self.assertFalse(result["issues"])
        self.assertEqual(result["checks_to_review"], ["check"])
        self.assertEqual(self.cmd("pending", "--compact")["pending"][0]["check"], "failed")
        self.assertEqual(self.src.read_text(), "prior\n")

    def test_batch_deferred_and_explicit_skip_are_distinct(self):
        rows = [dict(task="later", scope=["src/x.txt"], brief="first", check="deferred"),
                dict(task="skip", scope=["new/deep.txt"], brief="new", check="none")]
        result = self.cmd("run-batch", brief=json.dumps(rows))
        self.assertEqual(result["checks_to_review"], ["later"])
        runs = {r["task"]: r for r in self.cmd("pending", "--compact")["pending"]}
        self.assertTrue(runs["later"]["recheck_recommended"])
        self.assertNotIn("recheck_recommended", runs["skip"])
        key = runs["later"]["id"]
        self.cmd("recheck", key, exit=2)
        self.cmd("recheck", key, "--check-argv", '["sh","-c","echo private; exit 1"]', exit=1)
        self.assertNotIn("private", (self.store / "state/usage.jsonl").read_text())
        self.assertTrue(self.cmd("inspect", key)["recheck_recommended"])
        self.cmd("recheck", key, "--check-argv", '["true"]')
        self.assertNotIn("recheck_recommended", self.cmd("inspect", key))
        self.cmd("run", "--task", "bad", "--scope", "src/x.txt", "--check", "deferred",
                 "--retry-on-check-failure", brief="first", exit=2)

    def test_ordinary_recheck_records_only_on_request_and_keeps_failures_visible(self):
        first = self.proposal("test_x.py", "assert True\n", "--check", "none")
        key = first["id"]
        self.assertFalse(self.cmd("recheck", key, "--check", "auto")["recorded"])
        self.cmd("recheck", key, "--record", "--check-argv", '["false"]', exit=1)
        self.assertTrue(self.cmd("inspect", key)["recheck_recommended"])
        self.assertIsNone(self.cmd("inspect", key)["proposal_check"])
        self.cmd("recheck", key, "--record", "--check", "auto")
        self.assertNotIn("recheck_recommended", self.cmd("inspect", key))

    def test_markdown_local_links_and_twins(self):
        name = "README.md"
        twin = self.repo / "README_ZH.md"
        twin.write_text("[English](README.md)\n")
        text = "[Chinese](README_ZH.md)\n\n## Unit test\n\n[test](#unit-test)\n"
        check = self.proposal(name, text, "--context", twin.name, kind="docs")["proposal_check"]
        self.assertEqual(check["performed"], ["markdown"])
        check = self.proposal(name, text.replace("#unit-test", "#unknown"),
                              "--context", twin.name, kind="docs")["proposal_check"]
        self.assertEqual(check["status"], "failed")
        check = self.proposal(name, text.replace("README_ZH", "WRONG"),
                              "--context", twin.name, kind="docs")["proposal_check"]
        self.assertIn("reciprocal", check["summary"])

    def test_batch_returns_each_outcome(self):
        rows = [dict(task="valid", scope=["src/x.txt"], brief="first"),
                dict(task="flagged", scope=["new/deep.txt"], brief="wrong")]
        result = self.cmd("run-batch", brief=json.dumps(rows), exit=1)
        self.assertEqual(result["issues"], ["flagged"])
        self.assertTrue(result["runs"][1]["issues"])
        self.assertEqual(self.src.read_text(), "prior\n")
        self.assertEqual(len(self.cmd("pending", "--compact")["pending"]), 2)


class CheckRecovery(unittest.TestCase):
    setUp = test_workflow.Workspace.setUp
    cmd = test_workflow.Workspace.cmd
    args = ("run", "--task", "bound", "--scope", "tests/test_range.py", "--kind", "test",
            "--strategy", "focused", "--model", "kimi-k3.2-flash")
    recover = "--retry-on-check-failure"

    def worker(self, initial=None, retry=None):
        initial = initial or (
            "import unittest\nclass Test(unittest.TestCase):\n"
            " def test_bound(self): self.assertEqual(4+4, 9, 'KEEP_LOCAL')\n"
        )
        retry = retry or initial.replace("4+4, 9", "4+4, 8")
        self.cli.write_text(test_workflow.MOCK.replace(
            'brief = sys.stdin.read().strip().splitlines()[-1]', '''
prompt = sys.stdin.read()
brief = prompt.strip().splitlines()[-1]
repair = "Offline check reported" in prompt
if repair:
    assert "KEEP_LOCAL" not in prompt
    assert "tests/test_range.py" in prompt
    assert Path("tests/test_range.py").exists()
    assert "Original assignment" in prompt
''').replace('target = "src/x.txt"', 'target = "tests/test_range.py"').replace(
            '"correct\\n" if brief=="fix" else "first\\n"', f"{retry!r} if repair else {initial!r}"))

    def test_opt_in_retry_preserves_full_review_budget_and_attribution(self):
        self.worker()
        plan = self.cmd(*self.args, self.recover, "--dry-run", brief="range check")
        self.assertTrue(plan["retry_on_check_failure"])
        self.assertEqual(self.cmd("stats")["attempts"], 0)
        response = self.cmd(*self.args, self.recover, "--compact", brief="range check", raw=True)
        head, diff = response.split("\n", 1)
        header = json.loads(head)
        self.assertTrue(header["check_retry"])
        self.assertEqual(header["view"], "full")
        self.assertEqual(header["proposal_check"]["status"], "passed")
        self.assertIn("+import unittest", diff)
        self.assertIn("4+4, 8", diff)
        self.assertFalse((self.repo / "tests/test_range.py").exists())
        parent, child = header["parent"], header["id"]
        self.cmd("apply", parent, "--reviewed", exit=2)
        self.cmd("diff", child, "--delta", exit=2)
        self.assertEqual([r["id"] for r in self.cmd("pending")["pending"]], [child])
        self.cmd("apply", child, "--reviewed")
        self.cmd("review", child, "--review", "passed", "--verification", "passed")
        result = self.cmd("stats", "--tasks")
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["tasks"]["count"], 1)
        self.assertEqual(result["tasks"]["first_pass"], 0)
        self.assertEqual(result["tasks"]["final_pass"], 1)
        self.assertEqual(result["tasks"]["checks"]["statuses"], {"failed": 1, "passed": 1})
        self.assertEqual(result["tasks"]["checks"]["causes"], {"assertion": 1})
        self.assertEqual(result["tasks"]["checks"]["automatic_retries"], 1)
        self.assertEqual(result["runs_detail"][-1]["budget"]["totals"]["input"], 200)
        self.assertNotIn("KEEP_LOCAL", (self.store / "state/usage.jsonl").read_text())

    def test_never_repeats_after_a_second_failure(self):
        self.worker(retry="this is invalid syntax!\n")
        rows = [dict(task="bound", scope=["tests/test_range.py"], kind="test",
                     retry_on_check_failure=True, brief="range check")]
        result = self.cmd("run-batch", brief=json.dumps(rows))
        self.assertEqual(result["checks_to_review"], ["bound"])
        self.assertTrue(result["runs"][0]["check_retry"])
        self.assertEqual(result["runs"][0]["proposal_check"]["cause"], "syntax")
        self.assertEqual(self.cmd("stats")["attempts"], 2)

    def test_no_spend_on_missing_dependencies_budget_limits_or_default(self):
        self.worker("import unittest, absent_package_12345\n")
        missing = self.cmd(*self.args, self.recover, brief="range check")
        self.assertEqual(missing["proposal_check"]["cause"], "missing_import")
        self.worker()
        for options in ((), (self.recover, "--budget-output", "20")):
            run = self.cmd(*self.args, *options, brief="range check")
            self.assertFalse(run["check_retry"])
            self.assertEqual(run["proposal_check"]["status"], "failed")
        self.cmd(*self.args, self.recover, "--check-argv", '["false"]', brief="range", exit=2)
        self.cmd(*self.args, self.recover, "--check", "none", brief="range", exit=2)
        self.assertEqual(self.cmd("stats")["attempts"], 3)

    def test_no_retry_for_an_assertion_in_a_check_only_input(self):
        self.worker("value = 5\n")
        (self.repo / "test_fixture.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            " def test_failure(self): self.assertEqual(1, 2)\n")
        item = self.cmd(*self.args, self.recover, "--check", "python-unittest",
                        "--check-context", "test_fixture.py", brief="range check")
        self.assertEqual(item["proposal_check"]["cause"], "assertion")
        self.assertNotIn("location", item["proposal_check"])
        self.assertEqual(self.cmd("stats")["attempts"], 1)
