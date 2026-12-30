"""Exercise the CLI with disposable C build metadata and the isolated mock provider."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

import test_workflow


NINJA = """rule compile
  command = cc -I../include -DVALUE=42 -Wall -Werror -MMD -MF $out.d -o $out -c $in
  deps = gcc
  depfile = $out.d
rule link
  command = : && cc $in -o $out -lm && :
build test.o: compile ../tests/test_sum.c
build add.o: compile ../src/add.c
build addition: link test.o add.o
"""
SOURCE = '''#include <assert.h>
#include "api.h"
int main(void) { assert(add(1) == 43); return 0; }
'''
TEST = "tests/test_sum.c"
TARGET = "build:addition"


@unittest.skipUnless(shutil.which("ninja"), "Requires Ninja for the optional C host recipe")
class TargetChecks(unittest.TestCase):
    cmd = test_workflow.Workspace.cmd

    def setUp(self):
        test_workflow.Workspace.setUp(self)
        self.build = self.repo / "build"
        self.build.mkdir()
        (self.build / "build.ninja").write_text(NINJA)
        (self.repo / "tests").mkdir()
        (self.repo / TEST).write_text(SOURCE)
        (self.repo / "include").mkdir()
        (self.repo / "include/api.h").write_text('#include "types.h"\nint add(n_t);\n')
        (self.repo / "include/types.h").write_text("typedef int n_t;\n")
        (self.repo / "include/unused.h").write_text("#error unused\n")
        (self.repo / "src/add.c").write_text('#include "api.h"\nint add(n_t x){return VALUE+x;}\n')
        subprocess.run(["ninja", "-C", self.build, "addition"], check=True, env=self.env,
                       capture_output=True)
        self.args = ("run", "--task", "test", "--kind", "regression",
                     "--scope", TEST, "--check-ninja", TARGET)
        self.configure(SOURCE.replace("1) == 43", "2) == 44"))

    def configure(self, candidate):
        self.cli.write_text(test_workflow.MOCK.replace('target = "src/x.txt"', '''
assert not Path("src/add.c").exists()
assert not Path("build").exists()
assert not Path("include").exists()
target = "tests/test_sum.c"''').replace(
            '"correct\\n" if brief=="fix" else "first\\n"', repr(candidate)))

    def test_project_inputs_are_separate_reserved_and_stale_checked(self):
        plan = self.cmd(*self.args, "--dry-run", brief="test")
        self.assertEqual(plan["check_contexts"], ["include/api.h", "include/types.h", "src/add.c"])
        self.assertEqual(plan["projection"]["files"], 1)
        self.assertEqual(plan["projection"]["offline_target"]["units"], 2)
        item = self.cmd(*self.args, brief="test")
        self.assertEqual(item["proposal_check"].get("performed"), ["c-test"], item)
        self.assertEqual(item["proposal_check"]["inputs"], 4)
        self.assertFalse((Path(item["log"]) / "work/include").exists())
        self.assertEqual(self.cmd("pending", "--path", "include/types.h")["pending"][0]["id"], item["id"])
        (self.repo / "include/types.h").write_text("typedef long n_t;\n")
        replay = self.cmd("recheck", item["id"])
        self.assertEqual(replay["proposal_check"]["status"], "passed")
        self.assertIn("include/types.h", replay["apply_blocked"])
        self.cmd("apply", item["id"], "--reviewed", exit=2)
        self.assertEqual((self.repo / TEST).read_text(), SOURCE)

    def test_unique_target_is_automatic_and_conflicts_are_visible_before_dispatch(self):
        plan = self.cmd(*self.args[:-2], "--dry-run", brief="test")
        self.assertEqual(plan["check"], "ninja")
        self.assertEqual(plan["projection"]["offline_target"]["selector"], TARGET)
        self.assertTrue(plan["projection"]["offline_target"]["automatic"])
        self.assertIn("src/add.c", plan["check_contexts"])
        result = self.cmd(*self.args[:-2], brief="test")
        self.assertEqual(result["proposal_check"]["status"], "passed")
        self.assertTrue(result["proposal_check"]["automatic"])
        rows = [dict(task="auto", scope=[TEST], brief="test"),
                dict(task="add", scope=["src/add.c"], brief="add")]
        conflict = self.cmd("run-batch", "--dry-run", brief=json.dumps(rows), exit=2)
        self.assertEqual(conflict["code"], "scope_conflict")
        rows[0]["check"] = "deferred"
        preview = self.cmd("run-batch", "--dry-run", brief=json.dumps(rows))
        self.assertFalse(preview["plans"][0]["check_contexts"])

    def test_ambiguous_or_unsupported_graph_falls_back_without_expanding_access(self):
        ninja = self.build / "build.ninja"
        for content in (NINJA + "build another: link test.o add.o\n",
                        NINJA.replace("cc -I", "cc -DNDEBUG -I")):
            ninja.write_text(content)
            plan = self.cmd(*self.args[:-2], "--dry-run", brief="test")
            self.assertEqual(plan["check"], "auto")
            self.assertEqual(plan["check_contexts"], [])
        ninja.write_text(NINJA)
        (self.build / ".ninja_deps").unlink()
        self.assertEqual(self.cmd(*self.args[:-2], "--dry-run", brief="test")["check"], "auto")

    def test_deferred_target_check_is_recorded_without_approving_or_changing_the_snapshot(self):
        first = self.cmd(*self.args[:-2], "--check", "deferred", brief="test")
        key = first["id"]
        self.assertTrue(first["proposal_check"]["recheck_recommended"])
        self.assertFalse(first.get("check_contexts"))
        folder = Path(first["log"])
        spec = (folder / "check.json").read_bytes()
        self.cli.write_text("#!/bin/sh\nexit 1\n")
        self.assertTrue(self.cmd("wait", key, "--compact")["pending"][0]["recheck_recommended"])
        self.assertTrue(self.cmd("inspect", key)["recheck_recommended"])
        plan = self.cmd("recheck", key, "--dry-run", "--check-ubsan")
        self.assertTrue(plan["dry_run"])
        self.assertFalse(plan["recorded"])
        self.assertNotIn("proposal_check", plan)
        self.assertTrue(plan["check_ubsan"])
        self.assertEqual(plan["projection"]["offline_target"]["selector"], TARGET)
        self.assertEqual(plan["check_contexts"], ["include/api.h", "include/types.h", "src/add.c"])
        self.assertNotIn("recheck_result", self.cmd("inspect", key))
        self.assertFalse(self.cmd("recheck", key, "--readonly")["recorded"])
        self.assertNotIn("recheck_result", self.cmd("inspect", key))
        failed = self.cmd("recheck", key, "--check", "c-test", exit=1)
        self.assertTrue(failed["recorded"])
        self.assertTrue(self.cmd("inspect", key)["recheck_recommended"])
        result = self.cmd("recheck", key)
        self.assertTrue(result["recorded"])
        self.assertEqual(result["proposal_check"]["kind"], "ninja")
        self.assertEqual((folder / "check.json").read_bytes(), spec)
        view = self.cmd("inspect", key)
        self.assertEqual(view["proposal_check"]["status"], "deferred")
        self.assertEqual(view["recheck_result"]["status"], "passed")
        self.assertNotIn("recheck_recommended", view)
        todo = self.cmd("pending", "--compact")["pending"][0]
        self.assertEqual(todo["action"], "review")
        self.assertEqual(todo["check"], "passed")
        self.assertNotIn("recheck_recommended", todo)
        self.cmd("apply", key, exit=2)
        data = self.cmd("stats", "--tasks", "--group-by", "prompt,kind,check", "--compact")
        self.assertEqual(data["attempts"], 1)
        self.assertEqual(data["groups"][0]["by"]["check"], "deferred")
        checks = data["tasks"]["checks"]
        self.assertEqual(checks["deferred"], dict(requested=1, completed=1, passed=1, completion_rate=1))
        self.assertEqual(checks["execution_rate"], 0)
        self.assertEqual(checks["coverage_rate"], 1)
        self.assertEqual(self.repo.joinpath(TEST).read_text(), SOURCE)

    def test_defer_named_target_until_its_build_directory_exists(self):
        self.build.rename(self.repo / "later")
        self.cmd(*self.args[:-1], "../outside:target", "--defer-check", "--dry-run", brief="test", exit=2)
        args = (*self.args, "--defer-check", "--check-ubsan")
        preview = self.cmd(*args, "--dry-run", brief="test")
        planned = preview["projection"]["recheck_plan"]
        self.assertEqual(planned["projection"]["offline_target"]["selector"], TARGET)
        item = self.cmd(*args, brief="test")
        self.assertEqual(item["proposal_check"]["planned"], "ninja")
        self.cmd("recheck", item["id"], "--dry-run", exit=2)
        (self.repo / "later").rename(self.build)
        result = self.cmd("recheck", item["id"])
        self.assertEqual(result["check_level"], "runtime")
        self.assertTrue(result["proposal_check"]["ubsan"])

    def test_executable_assertion_and_retry_cover_the_candidate(self):
        self.configure(SOURCE.replace("43", "44"))
        item = self.cmd(*self.args, brief="test")
        result = item["proposal_check"]
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(result["cause"], "assertion")
        self.assertEqual(result["location"], dict(path=TEST, line=3))
        self.cmd("review", item["id"], "--review", "rework", "--verification", "failed")
        self.configure(SOURCE.replace("1) == 43", "2) == 44"))
        fixed = self.cmd("run", "--retry", item["id"], brief="again")
        self.assertEqual(fixed["proposal_check"]["status"], "passed", fixed)
        self.cmd("apply", fixed["id"], "--reviewed")
        self.assertIn("2) == 44", (self.repo / TEST).read_text())

    def test_ubsan_inferred_target_compiles_and_runs_with_supported_host_warnings(self):
        (self.build / "build.ninja").write_text(NINJA.replace("-Wall", "-Wall -Wno-variadic-macros"))
        args = (*self.args[:-2], "--check-ubsan")
        result = self.cmd(*args, brief="test")
        self.assertEqual(result["check_level"], "runtime", result)
        self.assertTrue(result["proposal_check"]["automatic"])
        self.assertTrue(result["proposal_check"]["ubsan"])
        self.configure(SOURCE.replace("return 0", "volatile int zero = 0; return add(1) / zero"))
        check = self.cmd(*args, brief="test")["proposal_check"]
        self.assertEqual(check.get("cause"), "undefined_behavior", check)
        self.assertEqual(check["location"], dict(path=TEST, line=3))

    def test_forwarding_header_and_cycle_without_building_or_running_project_commands(self):
        (self.repo / "include/types.h").write_text('#pragma once\n#include "forward.h"\n')
        (self.repo / "include/forward.h").write_text(
            '#pragma once\n#include "types.h"\ntypedef int n_t;\n')
        (self.build / "addition").unlink()
        result = self.cmd(*self.args, brief="test")
        self.assertEqual(result["proposal_check"]["status"], "passed", result)
        self.assertEqual(result["proposal_check"]["inputs"], 5)
        self.assertFalse((self.build / "addition").exists())

    def test_target_uses_compilation_order_and_narrow_inputs(self):
        ninja = self.build / "build.ninja"
        ninja.write_text(NINJA.replace("cc -I../include", "cc -I.. -I../include")
                         .replace("-o $out -c $in", "-c -o $out $in"))
        result = self.cmd(*self.args, brief="test")
        self.assertEqual(result["proposal_check"]["status"], "passed", result)
        self.assertEqual(result["proposal_check"]["inputs"], 4)
        ninja.unlink()
        ninja.symlink_to(self.repo / "header.h")
        self.cmd(*self.args, brief="test", exit=2)

    def test_candidate_cannot_request_more_files(self):
        self.configure('#include "unused.h"\n' + SOURCE)
        result = self.cmd(*self.args, brief="test")["proposal_check"]
        self.assertEqual(result["status"], "unavailable", result)
        self.assertEqual(result["cause"], "missing_header")

    def test_recheck_uses_ready_target_without_changing_review_or_incurring_an_attempt(self):
        first = self.cmd(*self.args[:-2], "--check", "c-test", brief="test")
        self.assertEqual(first["proposal_check"]["cause"], "missing_header")
        folder = Path(first["log"])
        ledger = self.store / "state/usage.jsonl"
        evidence = [ledger, folder / "check.json", folder / "check-result.json", folder / "changes.patch"]
        before = [path.read_bytes() for path in evidence]
        self.cli.write_text("#!/bin/sh\nexit 1\n")
        result = self.cmd("recheck", first["id"], "--check-ninja", TARGET)
        self.assertFalse(result["recorded"])
        self.assertEqual(result["proposal_check"]["performed"], ["c-test"])
        failed = self.cmd("recheck", first["id"], exit=1)
        self.assertEqual(failed["proposal_check"]["cause"], "missing_header")
        self.assertEqual(before, [path.read_bytes() for path in evidence])
        self.assertEqual(self.cmd("stats")["attempts"], 1)
        self.assertEqual((self.repo / TEST).read_text(), SOURCE)
        self.cmd("apply", first["id"], exit=2)
        (self.repo / TEST).write_text("concurrent\n")
        self.cmd("recheck", first["id"], "--check-ninja", TARGET, exit=2)
        (self.repo / TEST).write_text(SOURCE)
        self.cmd("apply", first["id"], "--reviewed")
        self.cmd("recheck", first["id"], "--check-ninja", TARGET, exit=2)

    def test_invalid_or_inapplicable_target_stops_before_dispatch(self):
        for value in ("./:addition", "build:other", "build", "build:../addition",
                      "/tmp:target", "build:--help", "../build:target"):
            with self.subTest(target=value):
                self.cmd(*self.args[:-1], value, brief="test", exit=2)
        self.cmd("run", "--task", "unrelated", "--scope", "src/x.txt", "--check-ninja", TARGET,
                 brief="test", exit=2)
        rows = [dict(task="test", scope=[TEST], brief="test", check_ninja=TARGET),
                dict(task="add", scope=["src/add.c"], brief="add")]
        self.assertEqual(self.cmd("run-batch", brief=json.dumps(rows), exit=2)["code"],
                         "scope_conflict")
        (self.build / ".ninja_deps").unlink()
        self.cmd(*self.args, brief="test", exit=2)
        self.assertEqual(self.cmd("stats")["runs"], 0)

    def test_reject_unsupported_rules_and_unsafe_includes(self):
        ninja = self.build / "build.ninja"
        for command in ("cc -DNDEBUG", "cc -I/tmp", "cc -DNAME=invalid!", "cc @args",
                        "echo unsafe && cc", "cc -include ../.env"):
            ninja.write_text(NINJA.replace("cc -I", command + " -I"))
            self.cmd(*self.args, brief="test", exit=2)
        ninja.write_text(NINJA)
        (self.repo / "include/types.h").write_text('#include "weather_private_config.h"\n')
        (self.repo / "include/weather_private_config.h").write_text("excluded")
        self.cmd(*self.args, brief="test", exit=2)
        (self.repo / "include/types.h").write_text('#include "linked.h"\n')
        (self.repo / "include/linked.h").symlink_to(self.repo / "header.h")
        self.cmd(*self.args, brief="test", exit=2)
        self.assertEqual(self.cmd("stats")["runs"], 0)
