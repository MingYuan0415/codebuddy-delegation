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
        self.cli.write_text(test_workflow.MOCK.replace(
            'target = "src/x.txt"', 'assert not Path("/opt/check-packages").exists()\ntarget = "src/x.txt"'
        ))
        code = ("import check_example, importlib.util, os\n"
                "assert check_example.answer == 42\n"
                "assert not os.access(check_example.__file__, os.W_OK)\n"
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

    def test_batch_reports_advisory_check_failure_separately(self):
        rows = [dict(task="check", scope=["src/x.txt"], brief="first", check_argv=["false"])]
        result = self.cmd("run-batch", brief=json.dumps(rows))
        self.assertFalse(result["issues"])
        self.assertEqual(result["checks_to_review"], ["check"])
        self.assertEqual(self.cmd("pending", "--compact")["pending"][0]["check"], "failed")
        self.assertEqual(self.src.read_text(), "prior\n")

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
