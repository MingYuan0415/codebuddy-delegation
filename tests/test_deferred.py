"""Offline recipes use the final dependencies while the worker sees only selected contracts."""

import json
import unittest
from pathlib import Path

import test_auto_checks
import test_workflow


NATIVE = """import ctypes, os, unittest
from pathlib import Path

class Adapter(unittest.TestCase):
    @unittest.skipUnless(os.getenv("ADAPTER_HOST_LIB"), "missing host library")
    def test_value(self):
        p = Path(os.environ["ADAPTER_HOST_LIB"])
        self.assertTrue(p.is_file() and str(p).startswith("/tmp/"))
        self.assertEqual(ctypes.CDLL(str(p)).value(), 42)

    def test_other(self):
        pass
"""

NATIVE_OPTIONS = ("--check-library", "ADAPTER_HOST_LIB", "--check-source", "src/value.c",
                  "--check-include", "headers", "--check-ubsan", "--check-link", "m",
                  "--check-test", "tests/test_adapter.py:Adapter.test_value")

SAMPLE = """import unittest
class Value(unittest.TestCase):
    def test_value(self):
        self.assertEqual(42, 42)
"""


class DeferredChecks(unittest.TestCase):
    setUp = test_workflow.Workspace.setUp
    cmd = test_workflow.Workspace.cmd
    proposal = test_auto_checks.AutoChecks.proposal

    def native_inputs(self):
        (self.repo / "headers").mkdir()
        (self.repo / "headers/value.h").write_text("#define EXPECTED 42\n")
        (self.repo / "src/value.c").write_text("#include <value.h>\nint value(void){return EXPECTED;}\n")

    def test_readonly_contract_inside_an_offline_tree(self):
        api = self.repo / "pkg/api.py"
        api.parent.mkdir()
        api.write_text("SCALE = 10\n")
        hidden = api.with_name("worker.py")
        hidden.write_text("from .api import SCALE\nVALUE = 32 + SCALE\n")
        module = "tests/test_value.py"
        code = "from pkg.worker import VALUE\n" + SAMPLE.replace("(42, 42)", "(42, VALUE)")
        self.cli.write_text(test_workflow.MOCK.replace(
            'target = "src/x.txt"', 'assert not Path("pkg/worker.py").exists()\n'
            'assert Path("pkg/api.py").exists()\ntarget = ' + repr(module)).replace(
            r'"correct\n" if brief=="fix" else "first\n"', repr(code)))
        args = ("run", "--task", "contract", "--kind", "test", "--scope", module,
                "--check-context", "pkg", "--reference", "pkg/api.py:1-1")
        plan = self.cmd(*args, "--dry-run", brief="probe")
        self.assertEqual(plan["reused_contexts"], ["pkg/api.py"])
        self.assertEqual(plan["inventory"], [["pkg/api.py", 1]])
        run = self.cmd(*args, brief="probe")
        self.assertEqual(run["check_level"], "runtime", run)
        key = run["id"]
        cache = Path(run["log"])
        self.assertFalse((cache / "work/pkg/worker.py").exists())
        extra = json.loads((cache / "check-inputs/before.json").read_bytes())
        self.assertEqual(list(extra["files"]), ["pkg/worker.py"])
        self.assertEqual(extra["reused"], ["pkg/api.py"])
        self.assertEqual(self.cmd("recheck", key)["check_level"], "runtime")
        for path in (api, hidden, api.with_name("new.py")):
            original = path.read_bytes() if path.exists() else None
            path.write_text("changed = True\n")
            self.cmd("apply", key, "--reviewed", exit=2)
            if original is not None:
                path.write_bytes(original)
            else:
                path.unlink()
        self.cmd("apply", key, "--reviewed")

    def test_sole_contract_and_rejected_broader_projection(self):
        args = ("run", "--task", "contract", "--scope", "test_value.py")
        for options in (("--context", "src", "--check-context", "src/x.txt"),
                        ("--context", "src/x.txt", "--check-context", "src/x.txt"),
                        ("--scope", "src/new.py", "--check-context", "src"),
                        ("--context", "src/x.txt", "--check-asset", "src/x.txt")):
            self.cmd(*args, *options, "--dry-run", brief="probe", exit=2)
        run = self.proposal("test_value.py", SAMPLE, "--context", "src/x.txt", "--check-context", "src")
        self.assertEqual(run["check_level"], "runtime", run)
        self.cmd("apply", run["id"], "--reviewed")

    def test_planned_native_inputs_need_not_exist_during_dispatch(self):
        run = self.proposal("tests/test_adapter.py", NATIVE, "--defer-check", *NATIVE_OPTIONS)
        key = run["id"]
        self.assertEqual(run["proposal_check"]["planned"], "python-unittest")
        self.assertEqual(self.cmd("pending", "--compact")["pending"][0]["planned_check"], "python-unittest")
        self.assertFalse((Path(run["log"]) / "check-inputs").exists())
        self.cmd("recheck", key, "--dry-run", exit=2)
        self.native_inputs()
        self.cli.unlink()
        plan = self.cmd("recheck", key, "--dry-run")
        self.assertEqual(plan["check_contexts"], ["headers", "src/value.c"])
        self.assertEqual(plan["check_library"], "ADAPTER_HOST_LIB")
        self.assertFalse(plan["recorded"])
        outcome = self.cmd("recheck", key)
        self.assertTrue(outcome["recorded"])
        self.assertEqual(outcome["check_level"], "runtime", outcome)
        self.assertEqual(outcome["proposal_check"]["target_passed"], 1)
        self.assertTrue(outcome["proposal_check"]["native"])
        self.assertTrue(outcome["proposal_check"]["ubsan"])
        self.assertTrue(self.cmd("inspect", key)["recheck_result"]["native"])
        checks = self.cmd("stats", "--tasks", "--compact", "--readonly")["tasks"]["checks"]
        self.assertEqual(checks["native"], {"runtime": 1})
        self.assertEqual(checks["targets"], dict(samples=1, passed=1, skipped=0))
        self.assertFalse(list(self.repo.rglob("*.so")))
        self.assertFalse(list(Path(run["log"]).rglob("*.so")))
        self.assertFalse(self.cmd("apply", key, "--dry-run")["checks_to_review"])
        (self.repo / "headers/value.h").write_text("#define EXPECTED 41\n")
        self.assertTrue(self.cmd("apply", key, "--dry-run")["checks_to_review"][0]["stale_recheck"])
        failure = self.cmd("recheck", key, exit=1)
        self.assertEqual(failure["proposal_check"]["cause"], "assertion", failure)
        self.assertEqual(self.cmd("stats", "--readonly")["attempts"], 1)

    def test_targeted_native_build_links_candidate_and_excludes_check_only_headers(self):
        self.native_inputs()
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_adapter.py").write_text(NATIVE)
        code = '#include <value.h>\nint value(void) { return EXPECTED + 1; }\n'
        self.cli.write_text(test_workflow.MOCK.replace(
            'target = "src/x.txt"',
            'assert not Path("headers").exists() and not Path("tests").exists()\n'
            'assert not os.getenv("ADAPTER_HOST_LIB")\ntarget = "src/value.c"').replace(
            r'"correct\n" if brief=="fix" else "first\n"', repr(code)))
        args = ("run", "--task", "native", "--scope", "src/value.c", "--kind", "algorithm")
        run = self.cmd(*args, *NATIVE_OPTIONS, brief="probe")
        self.assertEqual(run["proposal_check"]["cause"], "assertion", run)
        self.assertNotIn("location", run["proposal_check"])
        self.assertIn("return EXPECTED;", (self.repo / "src/value.c").read_text())
        self.assertEqual(self.cmd("recheck", run["id"], exit=1)["check_level"], "failed")

    def test_unrelated_success_cannot_hide_a_skipped_target(self):
        run = self.proposal("tests/test_adapter.py", NATIVE, "--check", "python-unittest")
        self.assertEqual(run["check_level"], "partial")
        self.assertEqual(run["proposal_check"]["target_passed"], 1)
        self.assertEqual(run["proposal_check"]["target_skipped"], 1)
        key = run["id"]
        for name, reason in (("test_value", "skipped_tests"), ("test_absent", "missing_test")):
            out = self.cmd("recheck", key, "--check-test", "tests/test_adapter.py:Adapter." + name, exit=1)
            self.assertEqual(out["proposal_check"]["cause"], reason, out)
            if reason == "skipped_tests":
                self.assertEqual(out["proposal_check"]["target_skipped"], 1)
                self.assertEqual(out["proposal_check"]["target_passed"], 0)
        only = self.cmd("recheck", key, "--check-test", "tests/test_adapter.py:Adapter.test_other")
        self.assertEqual(only["proposal_check"]["passed_tests"], 1)
        self.assertEqual(only["check_level"], "runtime")
        (self.repo / "test_other.py").write_text(SAMPLE)
        skipped = NATIVE[:NATIVE.index("    def test_other")]
        check = self.proposal("tests/test_adapter.py", skipped, "--check-context", "test_other.py",
                              "--check", "python-unittest")
        self.assertEqual(check["proposal_check"]["cause"], "skipped_tests", check)
        suffix = self.proposal("adapter_test.py", skipped, "--check-context", "test_other.py",
                               "--check", "python-unittest")
        self.assertEqual(suffix["proposal_check"]["cause"], "skipped_tests")
        (self.repo / "test_other.py").write_text(NATIVE)
        mixed = self.proposal("src/adapter.py", "pass\n", "--check-context", "test_other.py",
                              "--check", "python-unittest", kind="algorithm")
        self.assertEqual(mixed["proposal_check"]["passed_tests"], 1)
        self.assertTrue(mixed["runtime_unconfirmed"])

    def test_recheck_batch_records_only_completed_checks_and_previews_before_apply(self):
        one = self.proposal("test_a.py", SAMPLE, "--check", "deferred")["id"]
        two = self.proposal("test_b.py", SAMPLE.replace("(42, 42)", "(42, 43)"), "--defer-check",
                            "--check-test", "test_b.py:Value")["id"]
        three = self.proposal("test_c.py", SAMPLE, "--defer-check", "--check-context", "future")["id"]
        ledger = self.store / "state/usage.jsonl"
        before = ledger.read_bytes()
        app = ("apply", one, two, "--reviewed", "--dry-run")
        self.assertEqual(len(self.cmd(*app)["checks_to_review"]), 2)
        self.cmd("recheck", one, one, exit=2)
        self.cmd("recheck", one, two, "--dry-run", "--record", exit=2)
        preview = self.cmd("recheck", one, two, "--dry-run")
        self.assertTrue(all(not r["recorded"] for r in preview["runs"]))
        self.cmd("recheck", one, two, "--readonly", exit=1)
        self.assertEqual(ledger.read_bytes(), before)
        self.assertFalse((self.repo / "test_a.py").exists())
        result = self.cmd("recheck", three, two, one, exit=1)
        self.assertEqual(result["issues"], [three, two])
        self.assertIn("error", result["runs"][0])
        self.assertEqual(result["runs"][2]["check_level"], "runtime")
        self.assertEqual(self.cmd(*app)["checks_to_review"], [dict(id=two, check_level="failed")])
        data = self.cmd("stats", "--readonly", "--tasks")
        self.assertEqual(data["attempts"], 3)
        self.assertEqual(data["tasks"]["checks"]["observations"]["count"], 2)
        self.cmd("apply", one, exit=2)
        self.cmd("apply", one, "--reviewed")
        self.assertTrue((self.repo / "test_a.py").exists())

    def test_shared_setup_cannot_silently_skip_the_target_group(self):
        (self.repo / "test_other.py").write_text(SAMPLE)
        for setup in ("def setUpModule():\n    raise unittest.SkipTest('missing dependency')\n",
                      "class Value(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls):\n"
                      "        raise unittest.SkipTest('missing dependency')"):
            body = (SAMPLE + setup if "setUpModule" in setup else
                    SAMPLE.replace("class Value(unittest.TestCase):", setup))
            body = body.replace("    def test_value(self):",
                                "    def test_second(self): pass\n    def test_value(self):")
            result = self.proposal("test_new.py", body, "--check-context", "test_other.py",
                                   "--check", "python-unittest")
            self.assertEqual(result["proposal_check"].get("cause"), "skipped_tests", result)
            self.assertEqual(result["proposal_check"]["target_skipped"], 2)
            self.assertEqual(result["proposal_check"]["skipped_tests"], 2)
            self.assertEqual(result["proposal_check"]["passed_tests"], 1)

    def test_sibling_application_would_change_rechecked_inputs(self):
        self.native_inputs()
        key = self.proposal("tests/test_adapter.py", NATIVE, "--defer-check", *NATIVE_OPTIONS)["id"]
        self.assertEqual(self.cmd("recheck", key)["check_level"], "runtime")
        other = self.proposal("headers/value.h", "#define EXPECTED 11\n",
                              "--check", "none", kind="implementation")["id"]
        self.assertFalse(self.cmd("apply", key, "--dry-run")["checks_to_review"])
        preview = self.cmd("apply", other, key, "--dry-run")
        self.assertEqual(preview["checks_to_review"], [dict(id=key, check_level="runtime", stale_recheck=True)])
        self.assertEqual(self.cmd("apply", key, other, "--reviewed")["checks_to_review"],
                         preview["checks_to_review"])

    def test_deferred_custom_command_is_inherited_and_an_override_is_temporary(self):
        args = ["python3", "-c", "from pathlib import Path; assert Path('message').read_text() == 'ready'"]
        one = self.proposal("test_new.py", SAMPLE, "--defer-check", "--check-argv", json.dumps(args),
                            "--check-context", "message")
        self.cmd("review", one["id"], "--review", "rework", "--verification", "skipped")
        self.cli.write_text(self.cli.read_text().replace("42, 42", "43, 43"))
        two = self.cmd("run", "--retry", one["id"], brief="revise")
        self.assertEqual(two["proposal_check"]["planned"], "argv")
        key = two["id"]
        self.assertEqual(self.cmd("recheck", key, "--check", "python-unittest")["check_level"], "runtime")
        (self.repo / "message").write_text("later")
        self.assertEqual(self.cmd("recheck", key, exit=1)["check_level"], "failed")
        (self.repo / "message").write_text("ready")
        retry = self.cmd("recheck", key)
        self.assertEqual(retry["check_level"], "command")
        self.assertTrue(retry["runtime_unconfirmed"])
        self.assertEqual(self.cmd("stats", "--readonly")["attempts"], 2)

    def test_unrecorded_deferrals_are_grouped_by_integration_outcome(self):
        keys = [self.proposal(f"test_{n}.py", SAMPLE, "--defer-check")["id"] for n in range(4)]
        warnings = self.cmd("apply", *keys[:2], "--reviewed")["checks_to_review"]
        self.assertEqual([r["id"] for r in warnings], keys[:2])
        self.cmd("review", keys[0], "--review", "passed", "--verification", "passed")
        self.cmd("review", keys[1], "--review", "passed", "--verification", "failed")
        self.cmd("review", keys[2], "--review", "failed", "--verification", "skipped")
        checks = self.cmd("stats", "--readonly", "--tasks", "--compact")["tasks"]["checks"]
        self.assertEqual(checks["deferred_without_record"],
                         dict(integrated=1, rejected=1, verification_failed=1, open=1))
        self.assertEqual(checks["observations"]["count"], 0)

    def test_dry_run_checks_shape_without_exposing_recipe_to_the_worker(self):
        row = dict(task="compile", brief="first", scope=["tests/test_adapter.py"],
                   check_source=["src/value.c"], check_test=["tests/test_adapter.py:Adapter"],
                   check_include=["headers"], check_link=["m"], check_library="ADAPTER_HOST_LIB",
                   check_ubsan=True, defer_check=True)
        plan = self.cmd("run-batch", "--dry-run", brief=json.dumps([row]))["plans"][0]
        self.assertEqual(plan["check_contexts"], [])
        self.assertEqual(plan["check"], "deferred")
        self.assertEqual(plan["projection"]["recheck_plan"]["check_library"], "ADAPTER_HOST_LIB")
        for changes in (dict(check_source=[]), dict(check_source=["-fno-pie"]), dict(check_test=["../t.py"]),
                        dict(check_test=["t.py:case()"]), dict(check_library="LD_LIBRARY_PATH"),
                        dict(check_library="PATH"), dict(check_link=["-shared"]), dict(check_link=["../bad"]),
                        dict(check_include=["/usr"]), dict(check="none"), dict(check="deferred"),
                        dict(check="c-test"), dict(retry_on_check_failure=True),
                        dict(check_asset=["tests/test_adapter.py"]), dict(check_context=["tests"]),
                        dict(check_library=""), dict(check_asset=["src/value.c"])):
            self.cmd("run-batch", "--dry-run", brief=json.dumps([dict(row, **changes)]), exit=2)
        self.assertEqual(self.cmd("stats", "--readonly")["attempts"], 0)

    def test_saved_recipe_is_verified_before_reuse(self):
        run = self.proposal("tests/test_adapter.py", NATIVE, "--defer-check", *NATIVE_OPTIONS)
        spec = Path(run["log"]) / "check.json"
        spec.write_text('{"kind":"argv","argv":["true"]}')
        self.assertIn("changed", self.cmd("recheck", run["id"], exit=2)["error"])
        self.assertEqual(self.cmd("recheck", run["id"], "--check", "python-syntax")["check_level"], "syntax")
