"""Verify request-level budgets with repeated snapshots and incomplete usage."""

import contextlib
import io
import json
import sys
import unittest

import test_workflow

sys.path.insert(0, str(test_workflow.ROOT / "scripts"))
import common
import delegate
import progress
import tokens


def stage(mid, output, cost):
    return dict(source="model", id="model:" + mid, messageId=mid, credits=cost,
                usage=dict(input_tokens=100, cache_read_input_tokens=90, output_tokens=output))


def event(**usage):
    return dict(type="system", _meta={"codebuddy.ai/turnUsage": usage})


def edit(mid):
    return dict(type="assistant", message=dict(
        id=mid, content=[dict(type="tool_use", name="Edit", input=dict(file_path="/work/test.c", new_string=mid))]))


def budget(*options):
    args = delegate.parser().parse_args(["run", "--task", "regression", *options])
    obj = tokens.Budget(common.DEFAULTS, args, [])
    obj.watch_model(common.DEEPSEEK, 18)
    return obj


class RequestCosts(unittest.TestCase):
    def test_legacy_per_message_counters_recover_outputs_without_inventing_prices(self):
        def provider(key, output, requests=1):
            usage = dict(inputTokens=150, outputTokens=output, requests=requests,
                         inputTokensDetails=dict(cached_tokens=100))
            return dict(type="reasoning", providerData=dict(messageId=key, usage=usage))

        tool = dict(type="function_call", name="Write", arguments=dict(file_path="src/test.c"),
                    providerData=dict(messageId="edit"))
        rows = [provider("read", 100), provider("edit", 30000), tool, provider("edit", 30000)]
        old = progress.observe(rows)
        self.assertEqual(old["first_edit_turn"], 2)
        self.assertEqual(old["peak_request_output"], 30000)
        self.assertEqual(old["first_edit_request_output"], 30000)
        self.assertIsNone(old["credits"])
        self.assertNotIn("unconfirmed_credits", old)
        self.assertNotIn("large_request_output", old["signals"])
        self.assertEqual(progress.observe(rows, limit=32000)["signals"], dict(large_request_output=30000))
        for data in ([provider("batch", 30000, 2)], [*rows, provider("edit", 29000)]):
            ambiguous = progress.observe(data, limit=32000)
            self.assertIsNone(ambiguous["peak_request_output"])
            self.assertFalse(ambiguous["signals"])

    def test_first_edit_request_excludes_exploration_and_later_requests(self):
        stages = [stage("a", 100, .1), stage("b", 31000, 4.5), stage("c", 1900, .4), stage("d", 150, .1)]
        stream = [event(stage=stages[0]), event(stage=stages[1]), edit("b"),
                  event(stage=stages[2]), edit("c"), event(stage=stages[3]), edit("d"), edit("d")]
        snapshot = event(kind="snapshot", stages=stages, total=dict(creditStatus="known", credits=5.1))
        data = progress.observe(stream + [snapshot, snapshot], limit=32000)
        self.assertEqual(data["pre_edit_credits"], .1)
        self.assertEqual(data["first_edit_request_credits"], 4.5)
        self.assertEqual(data["first_edit_request_output"], 31000)
        self.assertEqual(data["credits"], 5.1)
        self.assertEqual(data["signals"], dict(large_request_output=31000, editing_requests_after_limit=1))
        live = budget()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            for row in stream + [snapshot, snapshot]:
                live.observe(row)
        result = live.finish(live.requests.total())
        self.assertIsNone(live.stopped)
        self.assertEqual(result["peak_request_output"], 31000)
        self.assertEqual(result["output_signals"], data["signals"])
        self.assertEqual(result["advice"]["signals"], data["signals"])
        notices = [json.loads(s) for s in err.getvalue().splitlines()]
        self.assertEqual([n["event"] for n in notices].count("request_output"), 2)

    def test_small_budget_and_aggregate_usage_are_not_single_request_anomalies(self):
        live = budget("--budget-output", "1000")
        with contextlib.redirect_stderr(io.StringIO()):
            live.observe(event(stage=stage("a", 1200, .2)))
            live.observe(edit("a"))
        self.assertFalse(live.output_signals)
        self.assertEqual(live.advice["limits_reached"], ["output"])
        self.assertIsNone(live.stopped)
        totals = dict(input_tokens=1000, output_tokens=36000, cache_read_input_tokens=0)
        combined = budget()
        with contextlib.redirect_stderr(io.StringIO()):
            combined.observe(dict(type="message", providerData={"usage": dict(totals, requests=4)}))
        self.assertFalse(combined.output_signals)
        self.assertIsNone(combined.peak_request_output)
        self.assertIsNone(combined.stopped)

    def test_interrupted_data_and_confirmed_prices_stay_separate(self):
        stream = [event(stage=stage("a", 95, .2)), event(stage=stage("b", 36538, 5.32))]
        live = budget("--budget-output", "9000", "--budget-policy", "stop")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(tokens.BudgetStop):
            for row in stream:
                live.observe(row)
        result = live.finish(None)
        self.assertEqual(result["totals"]["output"], 36633)
        self.assertEqual(result["output_signals"], {"large_request_output": 36538})
        missing = progress.observe(stream, limit=9000)
        self.assertIsNone(missing["credits"])
        self.assertEqual(missing["unconfirmed_credits"], 5.52)
        confirmed = progress.observe([event(kind="snapshot", stages=[stage("c", 400, .1)],
                                           total=dict(credits=.1, creditStatus="known"))])
        totals = progress.summarize([dict(progress=p) for p in (missing, confirmed)])
        self.assertEqual(totals["credits"], .1)
        self.assertEqual(totals["pre_edit_credits"], .1)
        self.assertEqual(totals["unconfirmed_credits"], 5.52)
        self.assertEqual(totals["unconfirmed_credit_samples"], 1)
        self.assertEqual(totals["peak_request_output"], 36538)
        self.assertIsNone(totals["first_edit_request_credits"])
