"""Reconcile CodeBuddy request counters and warn on cumulative assignment budgets."""

import sys
from collections import Counter

from activity import Tracker
from common import BUDGETS, DEEPSEEK, dump, write_json

CACHE = "cache_read_input_tokens"


def number(value):
    return type(value) is int and value >= 0


def checked_usage(data, cached=CACHE):
    required = ("input_tokens", cached, "output_tokens")
    if not isinstance(data, dict) or not all(number(data.get(k)) for k in required):
        return None
    if data[cached] > data["input_tokens"]:
        return None
    return {k: data[k] for k in required}


def detail(data, key, field):
    if number(data.get(field)):
        return data[field]
    parts = data.get(key)
    if isinstance(parts, dict):
        parts = [parts]
    if (
        isinstance(parts, list)
        and parts
        and all(isinstance(p, dict) and number(p.get(field)) for p in parts)
    ):
        return sum(p[field] for p in parts)
    return None


def reasoning(data, usage):
    if not usage:
        return None
    value = detail(data, "outputTokensDetails", "reasoning_tokens")
    if value is None:
        value = detail(data, "output_tokens_details", "reasoning_tokens")
    if number(value) and value <= usage["output_tokens"]:
        return value
    return None


def stages(event):
    info = (event.get("_meta") or {}).get("codebuddy.ai/turnUsage") or {}
    if info.get("stage"):
        yield info["stage"]
    yield from info.get("stages", [])


class Requests:
    """A stage, an assistant message and the final snapshot can repeat one request."""

    def __init__(self):
        self.rows = {}
        self.conflict = False

    def add(self, key, data, count):
        if not data:
            return
        usage = checked_usage(data)
        if "inputTokens" in data:
            usage = checked_usage(
                dict(
                    input_tokens=data["inputTokens"],
                    output_tokens=data.get("outputTokens"),
                    cache_read_input_tokens=detail(data, "inputTokensDetails", "cached_tokens"),
                )
            )
        thought = reasoning(data, usage)
        if key in self.rows:
            old, old_thought, old_count = self.rows[key]
            if old and usage and (old != usage or old_count != count):
                self.conflict = True
            if old and not usage:
                return
            if thought is None:
                thought = old_thought
        self.rows[key] = usage, thought, count

    def observe(self, event):
        for stage in stages(event):
            if stage.get("source") == "model":
                key = stage.get("messageId") or stage.get("id", "").removeprefix("model:")
                if key:
                    self.add(key, stage.get("usage"), 1)
        if event.get("type") == "assistant":
            message = event["message"]
            key = event.get("_messageId") or message.get("id")
            # CLI-generated error notices can look like a zero-use assistant reply.
            if key and any((checked_usage(message.get("usage")) or {}).values()):
                self.add(key, message.get("usage"), 1)
        provider = event.get("providerData") or {}
        data = provider.get("usage")
        if data:
            key = provider.get("messageId") or event.get("id") or len(self.rows)
            self.add(key, data, data.get("requests"))

    def total(self):
        total = Counter()
        for row, _, _ in self.rows.values():
            if row:
                total.update(row)
        return dict(total) or None

    def reconcile(self, final):
        final = final or {}
        usage = checked_usage(final)
        observed = self.total()
        if not usage:
            quality = "missing"
        elif not observed:
            quality = "final_only"
        elif self.conflict or usage != observed:
            quality = "mismatch"
        else:
            quality = "matched"
        thought = reasoning(final, usage)
        values = [r for _, r, _ in self.rows.values()]
        if quality == "matched" and all(map(number, values)):
            if thought is not None and thought != sum(values):
                quality = "mismatch"
            else:
                thought = sum(values)
        counts = [c for _, _, c in self.rows.values()]
        return dict(
            model_requests=sum(counts) if counts and all(map(number, counts)) else None,
            reasoning_tokens=thought if quality != "mismatch" else None,
            usage_quality=quality,
            request_usage=observed,
        )


def measure(events, final):
    requests = Requests()
    for event in events:
        requests.observe(event)
    result = requests.reconcile(final)
    if events and events[-1].get("type") == "result":
        meta = events[-1].get("_meta") or {}
        cost = meta.get("codebuddy.ai/sessionCost") or {}
        count = (cost.get("total") or {}).get("modelCalls")
        if number(count):
            if result["model_requests"] not in (None, count):
                result["usage_quality"] = "mismatch"
                result["reasoning_tokens"] = None
            result["model_requests"] = count
    return result


def dimensions(usage):
    return dict(
        input=usage["input_tokens"],
        uncached=usage["input_tokens"] - usage[CACHE],
        output=usage["output_tokens"],
    )


def output_profile(requests, edits, limit, previous=0):
    """Attribute output to distinct requests. A usage update can precede its tool calls."""
    peak, later = None, 0
    for key, usage in requests:
        if not usage:
            continue
        tokens = usage["output_tokens"]
        peak = max(peak or 0, tokens)
        if limit and previous >= limit and key in edits:
            later += 1
        previous += tokens
    signals = {}
    # Small task budgets already have cumulative alerts. Keep the separate signal
    # for a single unusually large response even when a task has a tiny limit.
    if limit and peak is not None and peak * 100 >= max(limit, BUDGETS["budget_output"]) * 80:
        signals["large_request_output"] = peak
    if later:
        signals["editing_requests_after_limit"] = later
    return peak, signals


class BudgetStop(RuntimeError):
    """Stop this isolated execution. The incomplete stream cannot authorize a patch."""


class Budget:
    def __init__(self, settings, args, prior):
        self.task = args.task
        self.retry = len(prior)
        self.limits = {key.removeprefix("budget_"): settings[key] for key in BUDGETS}
        self.previous = Counter()
        self.missing = 0
        self.requests = Requests()
        self.sent = set()
        self.alerts = []
        self.live = False
        self.tracker = Tracker()
        self.folder = None
        self.policy = args.budget_policy or settings["budget_policy"]
        self.advice = None
        self.output_signals = {}
        self.peak_request_output = None
        self.stopped = None
        self.stalled_since = None
        self.turn_cap = None
        for item in prior:
            budget = item.get("budget", {})
            if not args.budget_policy:
                self.policy = budget.get("policy", self.policy)
            self.limits.update(budget.get("limits", {}))
            for alert in budget.get("alerts", []):
                self.sent.add((alert["metric"], alert["limit"], alert["percent"]))
            usage = checked_usage(item.get("usage"))
            if not usage:
                self.missing += 1
                usage = checked_usage(item.get("request_usage"))
            if usage:
                self.previous.update(dimensions(usage))
        for key in BUDGETS:
            value = getattr(args, key)
            if value is not None:
                if value < 1:
                    raise ValueError("Expected positive --" + key.replace("_", "-"))
                self.limits[key.removeprefix("budget_")] = value
        if self.policy == "stop" and any(
            value >= self.limits[key] for key, value in self.previous.items()
        ):
            raise ValueError("Retry already at its stop budget. Reassess or set a new limit")

    def watch_model(self, model, limit):
        self.turn_cap = limit if model == DEEPSEEK else None

    def early_advice(self, turns):
        if self.turn_cap is None:
            return None
        if turns >= self.turn_cap - 2:
            return "finish_current_changes" if self.tracker.edit_attempts else "split_or_supply_example"
        if not self.tracker.edit_attempts and (turns >= 4 or self.tracker.counts["repeated_reads"] >= 2):
            return "narrow_scope_or_supply_example"
        return None

    def warn(self, usage, source):
        totals = dict(self.previous)
        if usage:
            for key, value in dimensions(usage).items():
                totals[key] = self.previous[key] + value
        for key, value in totals.items():
            limit = self.limits[key]
            for percent in (80, 100):
                alert_id = key, limit, percent
                if value * 100 < percent * limit or alert_id in self.sent:
                    continue
                self.sent.add(alert_id)
                alert = dict(metric=key, value=value, limit=limit, percent=percent, source=source)
                self.alerts.append(alert)
                print(
                    dump(dict(event="budget", task=self.task, retry=self.retry, **alert)),
                    file=sys.stderr,
                    flush=True,
                )
        return totals

    def observe(self, event):
        if event.get("type") == "result":
            return
        self.tracker.observe(event)
        self.requests.observe(event)
        total = self.requests.total()
        if total:
            self.live = True
            totals = self.warn(total, "stream")
            reached = sorted(k for k, v in totals.items() if v >= self.limits[k])
            turns = len(self.requests.rows)
            requests = ((key, row) for key, (row, _, count) in self.requests.rows.items() if count == 1)
            self.peak_request_output, observed = output_profile(
                requests, self.tracker.edit_messages, self.limits["output"], self.previous["output"])
            if observed.keys() - self.output_signals.keys():
                print(dump(dict(event="request_output", task=self.task, retry=self.retry,
                                limit=self.limits["output"], signals=observed)), file=sys.stderr, flush=True)
            self.output_signals = observed
            stalled = self.tracker.stalled(turns)
            # Usage can precede tool calls for the same response. Give those calls a
            # chance to make progress before acting on a suspected stall.
            if not stalled or not reached:
                self.stalled_since = None
            elif self.stalled_since is None:
                self.stalled_since = turns
            confirmed = self.stalled_since is not None and turns > self.stalled_since
            if reached and (self.policy == "stop" or (self.policy == "stalled" and confirmed)):
                self.stopped = stalled or "limit"
                raise BudgetStop("Budget stopped execution: " + self.stopped)
            signals = self.tracker.signals()
            early = self.early_advice(turns)
            if reached or stalled or signals or self.alerts or early or observed:
                action = ("check_inputs_or_split" if stalled or signals else
                          early or ("finish_or_split" if reached or observed else "check_progress"))
                notice = dict(action=action, limits_reached=reached, stalled=stalled, signals={**signals, **observed})
                if early:
                    notice["turns_left_estimate"] = max(0, self.turn_cap - turns)
                if self.advice != notice:
                    if self.folder:
                        write_json(self.folder / "advice.json", notice)
                    if ((stalled and (self.advice or {}).get("stalled") != stalled)
                            or (early and (self.advice or {}).get("action") != action)):
                        print(dump(dict(event="progress", task=self.task, **notice)),
                              file=sys.stderr, flush=True)
                    self.advice = notice
            elif self.advice:
                self.advice = None
                if self.folder:
                    (self.folder / "advice.json").unlink(missing_ok=True)

    def finish(self, usage):
        valid = checked_usage(usage)
        total = self.warn(valid or self.requests.total(), "final")
        return dict(
            limits=self.limits,
            policy=self.policy,
            stopped=self.stopped,
            peak_request_output=self.peak_request_output,
            output_signals=self.output_signals,
            advice=self.advice,
            totals=total or None,
            alerts=self.alerts,
            mode="stream" if self.live else "final_only",
            missing_attempts=self.missing + int(not valid),
        )
