"""Keep proposal verification, integration review and evidence accounting separate."""

import json
import unittest

import test_auto_checks
import test_workflow


CASE = """import unittest
class Sample(unittest.TestCase):
    def test_case(self):
        self.assertEqual(1 + 1, 2)
"""


class Evidence(unittest.TestCase):
    setUp = test_workflow.Workspace.setUp
    cmd = test_workflow.Workspace.cmd
    proposal = test_auto_checks.AutoChecks.proposal

    def test_test_tasks_require_runtime_evidence_even_after_a_successful_command(self):
        reports = []
        for option, level in [(("--check", "python-syntax"), "syntax"),
                              (("--check-argv", '["true"]'), "command")]:
            item = self.proposal("tests/test_sample.py", CASE, *option, kind="regression")
            self.assertEqual(item["proposal_check"]["status"], "passed")
            self.assertEqual(item["check_level"], level)
            self.assertTrue(item["runtime_unconfirmed"])
            self.assertTrue(self.cmd("inspect", item["id"])["runtime_unconfirmed"])
            reports.append(item["id"])
        self.assertTrue(all(r["runtime_unconfirmed"] for r in
                            self.cmd("wait", *reports, "--compact")["pending"]))
        run = self.proposal("tests/README.md", "# Tests\n", kind="docs")
        self.assertEqual(run["check_level"], "markdown")
        impl = self.proposal("src/check.py", "pass\n", kind="module")
        self.assertNotIn("runtime_unconfirmed", impl)
        self.assertEqual(impl["check_level"], "syntax")
        actual = self.proposal("test_sample.py", CASE)
        self.assertEqual(actual["check_level"], "runtime")
        self.assertNotIn("runtime_unconfirmed", actual)
        data = self.cmd("stats", "--readonly", "--tasks", "--group-by", "evidence", "--compact")
        checks = data["tasks"]["checks"]
        self.assertEqual(checks["levels"], dict(runtime=1, syntax=2, command=1, markdown=1))
        self.assertEqual(checks["test_tasks"], dict(count=3, rate=1/3, runtime_passed=1,
                                                    levels=dict(runtime=1, syntax=1, command=1)))
        self.assertEqual({r["by"]["evidence"] for r in data["groups"]}, set(checks["levels"]))
        self.assertEqual(checks["coverage_rate"], 1)

    def test_repeated_rechecks_count_each_observation_and_classify_only_latest_result(self):
        key = self.proposal("test_sample.py", CASE, "--check", "deferred")["id"]
        self.cmd("recheck", key, "--check-argv", '["false"]', exit=1)
        self.cmd("recheck", key, "--check", "python-syntax")
        self.assertTrue(self.cmd("inspect", key)["runtime_unconfirmed"])
        self.assertTrue(self.cmd("pending", "--compact")["pending"][0]["runtime_unconfirmed"])
        self.assertEqual(self.cmd("recheck", key)["check_level"], "runtime")
        self.cmd("recheck", key, "--readonly", "--check-argv", '["false"]', exit=1)
        view = self.cmd("inspect", key)
        self.assertNotIn("runtime_unconfirmed", view)
        self.assertEqual(view["check_level"], "runtime")
        self.assertEqual(view["proposal_check"]["status"], "deferred")
        self.cmd("apply", key, exit=2)
        report = ("stats", "--readonly", "--tasks", "--group-by", "kind,evidence")
        data = self.cmd(*report)
        self.assertEqual(data["attempts"], 1)
        checks = data["tasks"]["checks"]
        self.assertEqual(checks["observations"]["count"], 3)
        self.assertEqual(checks["observations"]["statuses"], dict(failed=1, passed=2))
        self.assertGreater(checks["observations"]["duration_ms"], 0)
        self.assertEqual(checks["rechecks"], {"passed": 1})
        self.assertEqual(checks["test_tasks"]["rate"], 1)
        self.assertEqual(data["groups"][0]["by"], dict(kind="test", evidence="runtime"))
        self.assertEqual(len(data["tasks"]["details"][0]["recheck_history"]), 3)
        for fmt in ("markdown", "html"):
            result = self.cmd(*report, "--format", fmt, raw=True)
            self.assertIn("内置测试运行通过", result)
            self.assertIn("全部已记录补检", result)
            self.assertIn("末次检查结果", result)

    def test_batch_flags_weak_evidence_except_explicit_opt_out(self):
        row = dict(scope=["src/x.txt"], kind="mock", task="example", brief="first")
        for settings, warning in (({}, True), ({"check_argv": ["true"]}, True),
                                  ({"check": "none"}, False)):
            batch = self.cmd("run-batch", brief=json.dumps([dict(row, **settings)]))
            self.assertFalse(batch["issues"])
            self.assertEqual(batch["checks_to_review"], ["example"] if warning else [])
            self.assertEqual(bool(batch["runs"][0].get("runtime_unconfirmed")), warning)

    def test_timeout_identifies_last_unittest_without_recording_its_output(self):
        body = CASE.replace("self.assertEqual(1 + 1, 2)",
                            "print('TEST_OUTPUT', flush=True)\n        import time\n        time.sleep(4)")
        item = self.proposal("test_slow.py", body, "--check-timeout", "1", "--retry-on-check-failure")
        result = item["proposal_check"]
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["cause"], "timeout")
        self.assertEqual(result["location"], dict(path="test_slow.py", line=3))
        self.assertNotIn("TEST_OUTPUT", str(result))
        self.assertFalse(item["check_retry"])

    def test_skips_distinguish_partial_execution_from_an_empty_or_skipped_suite(self):
        part = CASE + """
    @unittest.skip('unavailable fixture')
    def test_native(self):
        pass
"""
        run = self.proposal("test_mix.py", part)
        self.assertEqual(run["proposal_check"]["status"], "passed")
        self.assertEqual(run["proposal_check"]["skipped_tests"], 1)
        self.assertEqual(run["check_level"], "partial")
        self.assertTrue(run["runtime_unconfirmed"])
        again = self.cmd("recheck", run["id"], "--record")
        self.assertEqual(again["check_level"], "partial")
        self.assertEqual(self.cmd("inspect", run["id"])["recheck_result"]["skipped_tests"], 1)
        checks = self.cmd("stats", "--tasks", "--compact")["tasks"]["checks"]
        self.assertEqual(checks["test_tasks"]["levels"], {"partial": 1})
        self.assertEqual(checks["test_tasks"]["runtime_passed"], 0)
        for body, cause in ((CASE.replace("class Sample", "@unittest.skip('skip')\nclass Sample"),
                             "skipped_tests"), ("import unittest\n", "empty_suite")):
            check = self.proposal("test_skips.py", body)["proposal_check"]
            self.assertEqual(check["status"], "failed")
            self.assertEqual(check["cause"], cause)

    def test_python_runtime_failure_does_not_trigger_assertion_retry(self):
        body = CASE.replace("self.assertEqual(1 + 1, 2)", "raise IndexError('AssertionError')")
        item = self.proposal("test_index.py", body, "--retry-on-check-failure")
        result = item["proposal_check"]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["cause"], "python_error")
        self.assertEqual(result["location"], dict(path="test_index.py", line=4))
        self.assertFalse(item["check_retry"])
        self.assertEqual(self.cmd("stats")["attempts"], 1)
