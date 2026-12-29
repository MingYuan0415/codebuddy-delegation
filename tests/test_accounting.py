"""Replay interrupted turns, mixed evidence and read-only ledgers offline."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_metrics as base
import test_workflow

sys.path.insert(0, str(test_workflow.ROOT / "scripts"))
import common
import metrics


def response(turn, name, a, c, o):
    return json.dumps(dict(type="token_usage_record", payload=dict(
        turn_id=turn, response_id=name, usage=base.usage(a, c, o)
    ))) + "\n"


class Attribution(unittest.TestCase):
    count = base.Metrics.count

    def test_review_measures_only_unambiguous_calls_and_deduplicates_responses(self):
        def tool(at, kind, key):
            return base.event(at, kind, call_id=key).replace('"event_msg"', '"response_item"')

        text = (base.event(1, "task_started", turn_id="work")
                + response("work", "earlier", 100, 50, 20)
                + tool(4, "custom_tool_call", "batch")
                + response("work", "batch", 18, 5, 6)
                + tool(7, "custom_tool_call_output", "batch")
                + tool(8, "function_call", "other")
                + response("work", "other", 9, 2, 3)
                + tool(10, "function_call_output", "other")
                + base.event(12, "task_complete", turn_id="work"))
        report = self.count(text, [("apply", 5), ("review", 6), ("review", 7.5)])
        review = report["review_responses"]
        self.assertEqual(review, dict(events=3, matched_events=2, responses=1,
                                      usage=dict(base.usage(18, 5, 6), uncached_input=13)))
        self.assertEqual(report["usage"]["output_tokens"], 29)
        ambiguous = text.replace(tool(7, "custom_tool_call_output", "batch"),
                                 response("work", "next", 2, 0, 1) +
                                 tool(7, "custom_tool_call_output", "batch"))
        self.assertIsNone(self.count(ambiguous, [("review", 5)])["review_responses"]["usage"])
        aborted = text.replace("task_complete", "turn_aborted")
        self.assertIsNone(self.count(aborted, [("review", 5)])["review_responses"]["usage"])

    def test_resume_a_silent_abort(self):
        text = (base.tokens(1, 100, 20, 4) + base.event(2, "task_started", turn_id="silent")
                + base.event(3, "turn_aborted", turn_id="silent")
                + base.event(4, "task_started", turn_id="work"))
        records = (response("work", "x", 10, 6, 3) * 2
                   + response("unrelated", "z", 90, 60, 30)
                   + response("work", "y", 8, 1, 2))
        end = base.tokens(8, 118, 27, 9) + base.event(9, "task_complete", turn_id="work")
        report = self.count(text + records + end)
        self.assertEqual(report["usage"], dict(base.usage(18, 7, 5), uncached_input=11))
        self.assertEqual(report["matched_turns"], 1)
        self.assertEqual(report["coverage"], 1)
        for extra in ("", records + response("work", "x", 4, 1, 1),
                      response("work", "x", 1, 1, 1)):
            self.assertIsNone(self.count(text + extra + end)["usage"])

    def test_response_records_without_a_counter(self):
        start = base.event(1, "task_started", turn_id="a")
        record = response("a", "x", 50, 30, 9)
        self.assertIsNone(self.count(start + record)["usage"])
        done = self.count(start + record * 2 + base.event(9, "task_complete", turn_id="a"))
        self.assertEqual(done["usage"], dict(base.usage(50, 30, 9), uncached_input=20))
        self.assertIsNone(self.count(start + record + base.event(9, "task_complete", turn_id="b"))["usage"])

    def test_readonly_history_never_creates_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            with patch.object(common, "STATE", state):
                self.assertEqual(common.history(readonly=True), {})
                self.assertFalse(state.exists())
                state.mkdir()
                ledger = state / "usage.jsonl"
                ledger.write_text('{"id":"example","time":1}\n')
                self.assertEqual(common.history(readonly=True)["example"]["time"], 1)
                self.assertEqual(list(state.iterdir()), [ledger])


class Delivery(unittest.TestCase):
    def test_grades_include_unreported_changes_and_large_rewrites(self):
        task = dict(complete_chain=True, final_pass=True, review="passed", verification="passed",
                    first_pass=True, attempts=1, reasons=[], retention=None)
        self.assertEqual(metrics.delivery_grade(task), "A")
        sample = dict(files=1, identical_files=0, added_lines=100, deleted_lines=0,
                      retained_additions=98, retained_deletions=0,
                      local_additions=8, local_deletions=2)
        task["retention"] = dict(latest=sample)
        self.assertEqual(metrics.delivery_grade(task), "B")
        task.update(first_pass=False, reasons=["correctness"])
        self.assertEqual(metrics.delivery_grade(task), "C")
        sample.update(retained_additions=45, local_deletions=55)
        self.assertEqual(metrics.delivery_grade(task), "D")
        task.update(retention=None)
        self.assertIsNone(metrics.delivery_grade(task))
        task.update(review="failed", verification="skipped", final_pass=False)
        self.assertEqual(metrics.delivery_grade(task), "F")
        task.update(review="pending")
        self.assertIsNone(metrics.delivery_grade(task))
        task.update(complete_chain=False, review="failed")
        self.assertIsNone(metrics.delivery_grade(task))

    def test_unit_cost_includes_failures_and_reports_gaps(self):
        rows = [dict(credits=2.5, final_pass=True, budget_exceeded=False,
                     retention=dict(latest=dict(retained_additions=200))),
                dict(credits=1.5, final_pass=False, budget_exceeded=True),
                dict(credits=None, final_pass=False, budget_exceeded=None)]
        cost = metrics.delivery_cost(rows)
        self.assertEqual(cost["failed_credit_share"], .375)
        self.assertEqual(cost["credits_per_100_retained_lines"], 2)
        self.assertEqual(dict(metrics.budget_groups(rows))["unknown"]["priced"], 0)
        rows[0]["retention"] = None
        self.assertIsNone(metrics.delivery_cost(rows)["credits_per_100_retained_lines"])
        self.assertIsNone(metrics.delivery_cost([])["failed_credit_share"])

    def test_retry_cost_excludes_the_first_call_and_keeps_unknowns_visible(self):
        rows = []
        for amounts in ((5, 0.35, 0.4), (2, None), (9,)):
            steps = [dict(progress=dict(credits=c)) for c in amounts]
            rows.append(dict(attempts=len(steps), final_pass=False,
                             **metrics.chain_cost(steps, False)))
        cost = metrics.delivery_cost(rows)
        self.assertEqual(cost["retried_chains"], 2)
        self.assertEqual(cost["priced_retries"], 1)
        self.assertEqual(cost["retry_credits"], .75)


class ReportCommands(unittest.TestCase):
    setUp = test_workflow.Workspace.setUp
    cmd = test_workflow.Workspace.cmd
    run_one = test_workflow.Workspace.run_one

    def test_readonly_current_and_reports(self):
        self.env.pop("CODEX_THREAD_ID", None)
        self.cmd("stats", "--thread", "current", "--readonly", exit=2)
        self.env["CODEX_THREAD_ID"] = "f" * 32
        item = self.run_one("check")
        self.cmd("apply", item["id"], "--reviewed")
        self.cmd("review", item["id"], "--review", "passed", "--verification", "passed")
        self.env["CODEX_THREAD_ID"] = "e" * 32
        self.run_one("new", "new/deep.txt")
        self.env["CODEX_THREAD_ID"] = "f" * 32
        args = ("stats", "--thread", "current", "--readonly", "--tasks")
        state = self.store / "state"
        for file in state.glob("*.lock"):
            file.unlink()
        result = self.cmd(*args)
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(result["tasks"]["grades"], {"A": 1})
        for fmt in ("markdown", "html"):
            self.assertIn("分组成本", self.cmd(*args, "--format", fmt, raw=True))
        self.cmd("pending", "--readonly", "--compact")
        self.cmd("status", "--readonly", "--compact", "--kind", "tests")
        self.assertFalse(list(state.glob("*.lock")))
