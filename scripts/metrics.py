"""Aggregate CLI attempts and completed Codex turns without copying transcripts."""

import json
import os
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from statistics import median
from typing import NamedTuple

import check_evidence
import progress
import proposal_checks
import retention
from common import (
    MODELS,
    STATE,
    TOKENS,
    ancestry,
    canonical_model,
    digest,
    dump,
    folder_for,
    history,
    project,
    read_json,
    write_json,
)
from model_schedule import BEIJING
from tokens import checked_usage, measure, number

REASONS = (
    "correctness",
    "test",
    "performance",
    "simplification",
    "style",
    "integration",
    "requirements",
    "coverage",
    "cleanup",
    "turn_limit",
    "budget",
    "other",
    "unknown",
)


def codex_usage(data):
    result = checked_usage(data, "cached_input_tokens")
    if result is not None:
        result["uncached_input"] = result["input_tokens"] - result["cached_input_tokens"]
    return result


def metadata(item):
    if "paths" in item and "usage_quality" in item:
        # Old runs can supply numeric observations until their snapshots expire.
        folder = folder_for(item["id"])
        observed = item["progress"] if "progress" in item else progress.read(folder)
        observed = progress.request_history(folder, observed, item)
        result = dict(item, progress=progress.classify_legacy(folder, observed, item.get("scopes")))
        check = item.get("proposal_check") or {}
        if "check_mode" not in item and item.get("check_digest") and not check:
            try:
                spec = read_json(folder / "check.json")
                if digest(dump(spec).encode()) == item["check_digest"]:
                    result["check_mode"] = spec["kind"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if (check.get("status") in ("failed", "unavailable") and "cause" not in check
                and check.get("kind") != "argv"):
            try:
                local = read_json(folder / "check-result.json")
                if local["status"] == check["status"] and isinstance(local["summary"], str):
                    category = proposal_checks.diagnosis(check["status"], local["summary"], [])
                    result["proposal_check"] = dict(check, **category)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return result
    folder = folder_for(item["id"])
    cached = STATE / "legacy" / (item["id"] + ".json")
    result = dict(item)
    if cached.is_file():
        result.update(read_json(cached))
    try:
        if "paths" not in result:
            changes = read_json(folder / "changes.json")["changes"]
            result["paths"] = [
                name for k in ("added", "modified", "deleted") for name in changes.get(k, [])
            ]
        if "usage_quality" not in result:
            events = read_json(folder / "events.json")
            if isinstance(events, dict):
                events = [events]
            for key, value in measure(events, item.get("usage")).items():
                result.setdefault(key, value)
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        pass
    if "progress" not in result:
        result["progress"] = progress.read(folder)
    return result


def index_legacy(items):
    """Retain only numeric evidence and paths before an older payload expires."""
    for item in items:
        if "usage_quality" in item:
            continue
        cache = STATE / "legacy" / (item["id"] + ".json")
        extra = metadata(item)
        keys = ("paths", "model_requests", "reasoning_tokens", "usage_quality", "request_usage")
        values = {k: extra[k] for k in keys if k in extra}
        if values and (not cache.is_file() or read_json(cache) != values):
            write_json(cache, values)


def token_summary(items):
    evidence = [
        i for i in items if number(i.get("reasoning_tokens")) and checked_usage(i.get("usage"))
    ]
    budgeted = [i for i in items if i.get("budget")]
    stopped = [i for i in budgeted if i["budget"].get("stopped")]
    partial = [checked_usage(i.get("request_usage")) for i in stopped]
    request_usage = Counter()
    for usage in partial:
        if usage is not None:
            request_usage.update(usage)
    total = sum(i["usage"]["output_tokens"] for i in evidence)
    thought = sum(i["reasoning_tokens"] for i in evidence)
    return dict(
        reasoning_tokens=thought if evidence else None,
        other_output_tokens=total - thought if evidence else None,
        reasoning_share=ratio(thought, total),
        reasoning_samples=len(evidence),
        usage_quality=Counter(i.get("usage_quality", "unknown") for i in items),
        budget_samples=len(budgeted),
        budget_stops=len(stopped),
        stopped_request_usage=dict(request_usage) or None,
        stopped_request_samples=sum(u is not None for u in partial),
        budget_exceeded=sum(
            any(a["percent"] == 100 for a in i["budget"]["alerts"]) for i in budgeted
        )
        if budgeted
        else None,
    )


class Turn(NamedTuple):
    key: str
    start: float
    end: float
    usage: dict
    aborted: bool
    tools: tuple = ()


def tool_timing(active, event):
    """Keep only metadata for calls enclosing one observed model response."""
    payload = event["payload"]
    kind = payload.get("type")
    key = payload.get("call_id")
    if not key or not event.get("timestamp"):
        return
    stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
    if kind in ("custom_tool_call", "function_call"):
        active["open_tools"][key] = (stamp, set())
    elif kind in ("custom_tool_call_output", "function_call_output"):
        opened = active["open_tools"].pop(key, None)
        if opened and len(opened[1]) == 1:
            response = next(iter(opened[1]))
            active["tools"].append((opened[0], stamp, response, active["responses"][response]))


def segment_lines(paths):
    for path in paths:
        with path.open(encoding="utf8") as stream:
            yield from stream


def turns(path, *continuations):
    # This is a best-effort reader of the installed CLI's local event format.
    # Only consume event metadata. Never persist lines or return message text.
    active = None
    last = None
    gap = False
    for raw in segment_lines((path, *continuations)):
        if not any(tag in raw for tag in ('"event_msg"', '"token_usage_record"',
                                         '"custom_tool_call', '"function_call')):
            continue
        event = json.loads(raw)
        if active and event.get("type") == "response_item":
            tool_timing(active, event)
            continue
        if event.get("type") == "token_usage_record":
            p = event["payload"]
            if active and active["id"] == p.get("turn_id"):
                key = p.get("response_id")
                usage = codex_usage(p.get("usage"))
                if not isinstance(key, str) or not key or usage is None:
                    active["invalid"] = True
                elif active["responses"].setdefault(key, usage) != usage:
                    active["invalid"] = True
                else:
                    for _, responses in active["open_tools"].values():
                        responses.add(key)
            continue
        if event.get("type") != "event_msg":
            continue
        p = event["payload"]
        kind = p.get("type")
        if kind not in ("task_started", "task_complete", "token_count", "turn_aborted"):
            continue
        stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
        if kind == "task_started":
            active = dict(
                id=p.get("turn_id"),
                start=stamp,
                before=last,
                invalid=active is not None,
                gap=gap,
                responses={},
                open_tools={},
                tools=[],
                count=0,
            )
        elif kind == "token_count":
            info = p.get("info") or {}
            if not info:
                continue
            now = codex_usage(info.get("total_token_usage"))
            if active:
                if now is None or (last and any(now[k] < last[k] for k in now)):
                    active["invalid"] = True
                if now and last is None and not active["responses"]:
                    # First turn must start at zero, not midway through a compacted log.
                    if now != codex_usage(info.get("last_token_usage")):
                        active["invalid"] = True
                active["count"] += 1
            last = now
            gap = now is None
        elif active:
            if active["id"] and p.get("turn_id") == active["id"] and not active["invalid"]:
                usage = turn_usage(active, last)
                if usage is not None:
                    yield Turn(active["id"], active["start"], stamp, usage,
                               kind == "turn_aborted", tuple(active["tools"]))
            gap = not active["count"] or last is None
            active = None


def turn_usage(active, last):
    """Reconcile response IDs with the cumulative counter, including after a silent abort."""
    total = Counter()
    for counts in active["responses"].values():
        total.update(counts)
    if not active["count"]:
        return dict(total) or None
    if last is None:
        return None
    delta = {k: v - (active["before"] or {}).get(k, 0) for k, v in last.items()}
    if codex_usage(delta) != delta:
        return None
    if total:
        return dict(total) if total == delta else None
    # Without response IDs the previous turn may have consumed unreported tokens.
    return None if active["gap"] else delta


def thread_turns(thread):
    if not isinstance(thread, str) or not re.fullmatch(r"[0-9a-fA-F-]{32,36}", thread):
        return []
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    files = [
        p
        for d in ("sessions", "archived_sessions")
        for p in (home / d).rglob(f"*-{thread}*.jsonl")
        if p.is_file() and not p.is_symlink()
        and re.search(rf"-{thread}(?:_[0-9a-fA-F-]{{32,36}})?\.jsonl$", p.name)
    ]
    original = [p for p in files if p.name.endswith(f"-{thread}.jsonl")]
    if len(original) != 1:
        return []
    # Continuations carry forward the original cumulative usage counter.
    segments = []
    for path in sorted(set(files) - set(original), key=lambda p: p.name):
        try:
            with path.open(encoding="utf8") as stream:
                first = json.loads(stream.readline())
            if first["type"] == "session_meta" and first["payload"]["id"] == thread:
                segments.append(path)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    records = []
    try:
        records.extend(turns(original[0], *segments))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # A live log can end in an unfinished event. Retain closed turns.
        pass
    counts = Counter(turn.key for turn in records)
    return [turn for turn in records if counts[turn.key] == 1]


def matching_turns(records, start, end, explicit):
    start_turns = [r for r in records if r.start <= start <= r.end and explicit in (None, r.key)]
    if len(start_turns) != 1:
        return [], False
    first = start_turns[0]
    if end <= first.end:
        return [first], True
    # A worker may survive an interruption. Associate only the observed
    # endpoints, never every intervening user turn in the same conversation.
    end_turns = [r for r in records if r.start <= end <= r.end]
    if first.aborted and len(end_turns) == 1:
        return [first, end_turns[0]], True
    return ([first] if first.aborted else []), False


def codex_totals(items, selected_thread=None, details=()):
    # Match explicit activity only. An unrelated turn between a run and its
    # approval must not be charged to the assignment.
    by_thread = defaultdict(list)
    for item in items:
        start = item["time"]
        end = start + item["duration_ms"] / 1000
        by_thread[item.get("codex_thread")].append((item, "run", start, end))
        for event in item.get("events", []):
            if selected_thread and event.get("event_thread") != selected_thread:
                continue
            if event.get("event") in ("apply", "review"):
                stamp = event["event_time"]
                by_thread[event.get("event_thread")].append((item, event["event"], stamp, stamp))
    matched = {}
    unknown = set()
    partial = set()
    completed = set()
    missing_events = 0
    review_calls = {}
    by_run = defaultdict(set)
    event_counts, matched_counts = Counter(), Counter()
    review_events = matched_events = 0
    for thread, activities in by_thread.items():
        records = thread_turns(thread)
        for item, action, start, end in activities:
            run_id = item["id"]
            explicit = item.get("turn_id") if action == "run" else None
            found, covered = matching_turns(records, start, end, explicit)
            if action in ("apply", "review"):
                review_events += 1
                event_counts[run_id] += 1
                hits = {(thread, turn.key, response): counts
                        for turn in found if not turn.aborted
                        for left, right, response, counts in turn.tools if left <= start <= right}
                if len(hits) == 1:
                    matched_events += 1
                    matched_counts[run_id] += 1
                    by_run[run_id].update(hits)
                    review_calls.update(hits)
            if not covered:
                unknown.add(run_id)
                missing_events += 1
            for turn in found:
                key, usage, aborted = turn.key, turn.usage, turn.aborted
                entry = matched.setdefault(
                    (thread, key),
                    dict(
                        thread=thread, turn=key, usage=usage, partial=aborted, runs=[], actions=[]
                    ),
                )
                if run_id not in entry["runs"]:
                    entry["runs"].append(run_id)
                if action not in entry["actions"]:
                    entry["actions"].append(action)
                (partial if aborted else completed).add(run_id)
    totals = Counter()
    observed = Counter()
    for entry in matched.values():
        entry["shared"] = len(entry["runs"]) > 1
        (observed if entry["partial"] else totals).update(entry["usage"])
    partial_count = sum(e["partial"] for e in matched.values())
    review_usage = Counter()
    for usage in review_calls.values():
        review_usage.update(usage)
    # A batch response may span several chains. Count it only in the global
    # total, with a shared count on each chain instead of inventing a split.
    per_chain = [set().union(*(by_run[run] for run in d["runs"])) for d in details]
    owners = Counter(key for keys in per_chain for key in keys)
    for chain, keys in zip(details, per_chain):
        exclusive = Counter()
        for key in keys:
            if owners[key] == 1:
                exclusive.update(review_calls[key])
        chain["review_responses"] = dict(
            events=sum(event_counts[run] for run in chain["runs"]),
            matched_events=sum(matched_counts[run] for run in chain["runs"]),
            responses=len(keys), shared=sum(owners[k] > 1 for k in keys),
            exclusive_usage=dict(exclusive) or None,
        )
    return dict(
        complete=not unknown and not partial,
        matched_turns=len(matched) - partial_count,
        partial_turns=partial_count,
        completed_runs=sorted(completed),
        partial_runs=sorted(partial),
        unknown_runs=sorted(unknown),
        missing_events=missing_events,
        coverage=ratio(len(completed | partial), len(items)),
        usage=dict(totals) or None,
        completed_usage=dict(totals) or None,
        partial_usage=dict(observed) or None,
        turns=list(matched.values()),
        quota=None,
        unit="whole completed turn, counted once",
        review_responses=dict(events=review_events, matched_events=matched_events,
                              responses=len(review_calls), usage=dict(review_usage) or None),
    )


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def interval_summary(items):
    events = []
    for item in items:
        if item["duration_ms"]:
            start = round(item["time"] * 1000)
            events.extend(((start, 1), (start + item["duration_ms"], -1)))
    active = peak = total = previous = 0
    for stamp, delta in sorted(events):
        if active:
            total += stamp - previous
        active += delta
        peak = max(peak, active)
        previous = stamp
    return dict(active_ms=total, peak_parallel=peak)


def observed_model(item):
    return canonical_model(item.get("models")) or "unverified"


def chain_model(steps):
    models = {observed_model(s) for s in steps}
    return next(iter(models)) if len(models) == 1 else "mixed"


def kind_samples(root, kind, readonly=False):
    records = history(readonly=readonly)
    sample = [
        i for i in records.values() if i.get("project") == str(root) and i.get("kind") == kind
    ]
    delivered = [d for d in tasks(sample, records)["details"] if d["final_pass"]]
    return {model: sum(d["model"] == model for d in delivered) for model in MODELS}


def week(stamp):
    day = datetime.fromtimestamp(stamp, BEIJING).date()
    return (day - timedelta(days=day.weekday())).isoformat()


def totals(items):
    counts = Counter()
    for item in items:
        if checked_usage(item.get("usage")):
            counts.update({k: item["usage"][k] for k in TOKENS if number(item["usage"].get(k))})
    return dict(counts)


def check_rates(details):
    executed = {"passed", "failed", "timeout"}
    enabled = [d for d in details if any(mode not in ("unknown", "none", "deferred")
                                       for mode in d["check_modes"])]
    ran = sum(any(s in executed for s in d["checks"]) for d in details)
    covered = sum(any(s in executed for s in d["checks"] + d["rechecks"]) for d in details)
    deferred = [status for d in details for initial, status in zip(d["checks"], d["rechecks"])
                if initial == "deferred"]
    completed = sum(s in executed for s in deferred)
    unrecorded = Counter()
    for row in details:
        if row["checks"][-1] == "deferred" and not row["rechecks"][-1]:
            outcome = ("integrated" if row["final_pass"] else "rejected" if row["review"] == "failed"
                       else "verification_failed" if row["verification"] == "failed" else "open")
            unrecorded[outcome] += 1
    first = [d["checks"][0] for d in enabled]
    retry = [d["checks"][-1] for d in enabled if d["attempts"] > 1]

    def result(statuses):
        samples = [s for s in statuses if s in ("passed", "failed", "timeout")]
        return dict(
            samples=len(samples),
            passed=samples.count("passed"),
            rate=ratio(samples.count("passed"), len(samples)),
        )

    return dict(
        enabled=len(enabled),
        rate=ratio(len(enabled), len(details)),
        executed=ran,
        execution_rate=ratio(ran, len(details)),
        covered_after_recheck=covered,
        coverage_rate=ratio(covered, len(details)),
        modes=Counter(mode for d in details for mode in d["check_modes"]),
        deferred=dict(requested=len(deferred), completed=completed, passed=deferred.count("passed"),
                      completion_rate=ratio(completed, len(deferred))),
        deferred_without_record=unrecorded,
        rechecks=Counter(s for d in details for s in d["rechecks"] if s),
        first=result(first),
        retry=result(retry),
        statuses=Counter(s for d in details for s in d["checks"] if s),
        causes=Counter(cause for d in enabled for cause in d["check_causes"]),
        automatic_retries=sum(d["check_retries"] for d in enabled),
        **check_evidence.summary(details),
    )


def corrections(item):
    """A reason-only annotation fills historical gaps without changing review state."""
    events = item.get("events", [])
    annotation = next(
        (e["reasons"] for e in reversed(events) if e.get("event") == "annotate"), None
    )
    result = []
    for event in events or [item]:
        if event.get("event") in ("annotate", "apply"):
            continue
        if (
            event.get("review") in ("rework", "failed")
            or event.get("codex_fix")
            or event.get("verification") == "failed"
            or event.get("reasons")
        ):
            reasons = event.get("reasons") or ["unknown"]
            if reasons == ["unknown"] and annotation:
                reasons = annotation
            result.append(
                dict(
                    id=item["id"],
                    reasons=reasons,
                    review=event.get("review"),
                    verification=event.get("verification"),
                    codex_fix=bool(event.get("codex_fix")),
                    time=event.get("event_time"),
                )
            )
    return result


def passed(item):
    return (
        item["review"] == "passed"
        and item["verification"] == "passed"
        and not item.get("issues")
        and canonical_model(item.get("models")) == item["requested_model"]
        and item.get("execution") == "success"
        and (item.get("schema", 1) < 2 or item.get("applied"))
    )


def functional_pass(first, final_pass, changes):
    if first.get("issues") or first.get("execution") != "success":
        return False
    reasons = {r for change in changes if change["id"] == first["id"] for r in change["reasons"]}
    if reasons.intersection(("correctness", "test")):
        return False
    if not final_pass or "unknown" in reasons:
        return None
    return True


def chain_cost(steps, final_pass):
    briefs = [(s.get("projection") or {}).get("brief_bytes") for s in steps]
    credits = [s.get("progress", {}).get("credits") for s in steps]
    latest = (steps[-1].get("retention") or {}).get("latest") or {}
    return dict(
        brief_bytes=sum(briefs) if all(number(v) for v in briefs) else None,
        retained_bytes=latest.get("retained_bytes") if final_pass else None,
        credits=round(sum(credits), 6) if all(progress.amount(v) for v in credits) else None,
        retry_credits=round(sum(credits[1:]), 6) if all(progress.amount(v) for v in credits[1:]) else None,
    )


def dimension(item, key):
    if key == "evidence":
        return check_evidence.level(check_evidence.latest(item))
    if key == "check":
        return item.get("check_mode") or (item.get("proposal_check") or {}).get("kind") or "unknown"
    if key == "strategy":
        return item.get("strategy", "standard")
    return item.get("prompt_version", "legacy")


def delivery_grade(task):
    """Estimate rework from verified text and review events, never from token counts."""
    if not task["complete_chain"]:
        return None
    if not task["final_pass"]:
        if task["review"] == "failed" or task["verification"] == "failed":
            return "F"
        return None
    sample = (task.get("retention") or {}).get("latest")
    if (task["first_pass"] and not task["reasons"]
            and (not sample or sample["files"] == sample["identical_files"])):
        return "A"
    if not sample:
        return None
    proposed = sample["added_lines"] + sample["deleted_lines"]
    if not proposed:
        return None
    kept = sample["retained_additions"] + sample["retained_deletions"]
    local = max(sample["local_additions"], sample["local_deletions"])
    if 2 * kept < proposed or local >= proposed:
        return "D"
    if (task["attempts"] == 1 and 10 * kept >= 9 * proposed and 5 * local <= proposed
            and not set(task["reasons"]).intersection({"correctness", "unknown"})):
        return "B"
    return "C"


def delivery_cost(decided):
    """Include rejected work in unit cost and expose missing price/retention evidence."""
    priced = [d for d in decided if d["credits"] is not None]
    failed = [d for d in priced if not d["final_pass"]]
    credits = round(sum(d["credits"] for d in priced), 6) if priced else None
    wasted = round(sum(d["credits"] for d in failed), 6) if priced else None
    samples = [(d["retention"] or {}).get("latest") for d in priced if d["final_pass"]]
    retained = [s["retained_additions"] for s in samples if s]
    complete = len(retained) == len(samples)
    retries = [d for d in decided if d.get("attempts", 1) > 1]
    retry_costs = [d["retry_credits"] for d in retries if d.get("retry_credits") is not None]
    repairs = [(d.get("retention") or {}).get("latest") for d in decided
               if d["final_pass"] and d.get("codex_fix")]
    local = [s for s in repairs if s and all(number(s.get(k)) for k in ("local_additions", "local_deletions"))]
    return dict(
        credits=credits,
        unpriced_chains=len(decided) - len(priced),
        repair_samples=len(local),
        repair_additions=sum(s["local_additions"] for s in local) if local else None,
        repair_deletions=sum(s["local_deletions"] for s in local) if local else None,
        retried_chains=len(retries),
        priced_retries=len(retry_costs),
        retry_credits=round(sum(retry_costs), 6) if retry_costs else None,
        failed_credits=wasted,
        failed_credit_share=ratio(wasted, credits),
        retained_line_samples=len(retained),
        credits_per_100_retained_lines=ratio(100 * credits, sum(retained))
        if complete and credits is not None else None,
    )


def budget_groups(decided):
    for key, flag in (("exceeded", True), ("within", False), ("unknown", None)):
        rows = [d for d in decided if d["budget_exceeded"] is flag]
        if rows:
            priced = [d for d in rows if d["credits"] is not None]
            yield key, dict(count=len(rows), passed=sum(d["final_pass"] for d in rows),
                            priced=len(priced),
                            credits=round(sum(d["credits"] for d in priced), 6) if priced else None)


def task_summary(details):
    full = [d for d in details if d["complete_chain"]]
    decided = [
        d for d in full if d["review"] == "failed" or d["verification"] in ("passed", "failed")
    ]
    events = [change for d in details for change in d["corrections"]]
    reasons = Counter(r for e in events for r in e["reasons"])
    affected = Counter(r for d in details for r in d["reasons"])
    functional = [d["functional_pass"] for d in full if d["functional_pass"] is not None]
    measured = [d["usage"] for d in full if d["usage"]]
    comparable = [d for d in full if d.get("retained_bytes") is not None
                  and d.get("brief_bytes") is not None]
    priced = [d for d in decided if d.get("credits") is not None]
    # A worker retry and a local repair can have unrelated causes.
    fixes = [{reason for event in d["corrections"] if event["codex_fix"] for reason in event["reasons"]}
             for d in full if d["codex_fix"]]
    style_only = sum(r == {"style"} for r in fixes)
    functional_fixes = sum(bool(r & {"correctness", "test"}) for r in fixes)
    return dict(
        count=len(details),
        grades=Counter(d["grade"] or "unknown" for d in decided),
        cost=delivery_cost(decided),
        budget_groups=dict(budget_groups(decided)),
        brief_comparison_samples=len(comparable),
        brief_exceeds_retained=sum(d["brief_bytes"] > d["retained_bytes"] for d in comparable),
        priced_chains=len(priced),
        credits_per_accepted_chain=ratio(sum(d["credits"] for d in priced),
                                         sum(d["final_pass"] is True for d in priced)),
        complete_chains=len(full),
        decided=len(decided),
        first_pass=sum(d["first_pass"] for d in full),
        final_pass=sum(d["final_pass"] is True for d in full),
        codex_fixes=sum(d["codex_fix"] for d in details),
        reworked=sum(d["attempts"] > 1 for d in full),
        functional_pass=sum(functional),
        functional_samples=len(functional),
        functional_rate=ratio(sum(functional), len(functional)),
        first_pass_rate=ratio(sum(d["first_pass"] for d in decided), len(decided)),
        final_pass_rate=ratio(sum(d["final_pass"] is True for d in decided), len(decided)),
        codex_fix_rate=ratio(sum(d["codex_fix"] for d in full), len(full)),
        fix_types=dict(style_only=style_only, functional=functional_fixes,
                       other=len(fixes) - style_only - functional_fixes),
        rework_rate=ratio(sum(d["attempts"] > 1 for d in full), len(full)),
        correction_events=len(events),
        reasons=reasons,
        reason_tasks=affected,
        reason_coverage=ratio(len(events) - reasons["unknown"], len(events)),
        retention=retention.summary(full),
        checks=check_rates(full),
        median_duration_ms=median(d["duration_ms"] for d in full) if full else None,
        median_input=median(u["input_tokens"] for u in measured) if measured else None,
        median_output=median(u["output_tokens"] for u in measured) if measured else None,
        token_samples=len(measured),
    )


def tasks(items, records):
    groups = defaultdict(list)
    for item in items:
        first = ancestry(item, records)[0]
        groups[first["id"]].append(item)
    parents = {r.get("parent") for r in records.values()}
    details = []
    for first, steps in groups.items():
        steps.sort(key=lambda step: (step.get("retry", 0), step["time"]))
        latest = steps[-1]
        full = (
            steps[0]["id"] == first
            and not steps[0].get("parent")
            and all(child.get("parent") == parent["id"] for parent, child in pairwise(steps))
            and latest["id"] not in parents
        )
        changes = [change for step in steps for change in corrections(step)]
        final_pass = passed(latest) if full else None
        limits = [step.get("budget") for step in steps]
        last_check = check_evidence.latest(latest) or {}
        exceeded = any(a["percent"] == 100 for b in limits if b for a in b["alerts"])
        measured = all(limits) and all(not b.get("missing_attempts") for b in limits)
        details.append(
            dict(
                id=first,
                task=latest["task"],
                budget_exceeded=exceeded if exceeded or measured else None,
                **chain_cost(steps, final_pass),
                **{key: dimension(steps[0], key)
                   if len({dimension(s, key) for s in steps}) == 1 else "mixed"
                   for key in ("strategy", "prompt", "check")},
                model=chain_model(steps),
                project=latest.get("project"),
                kind=latest.get("kind", "other"),
                week=week(steps[0]["time"]),
                runs=[s["id"] for s in steps],
                attempts=len(steps),
                duration_ms=sum(s.get("duration_ms", 0) for s in steps),
                usage=totals(steps) if all(checked_usage(s.get("usage")) for s in steps) else None,
                checks=[s.get("proposal_check", {}).get("status") for s in steps],
                check_modes=[dimension(s, "check") for s in steps],
                evidence=dimension(latest, "evidence"),
                latest_test={name: last_check[name] for name in
                             ("native", "passed_tests", "skipped_tests", "target_passed", "target_skipped")
                             if name in last_check},
                test_task=check_evidence.test_paths(latest.get("kind"), latest.get("paths")),
                recheck_history=[entry for s in steps for entry in check_evidence.observations(s)],
                rechecks=[s.get("recheck_result", {}).get("status") for s in steps],
                check_causes=[s["proposal_check"]["cause"] for s in steps
                              if s.get("proposal_check", {}).get("cause")],
                check_retries=sum(bool(s.get("check_retry")) for s in steps),
                first_pass=bool(
                    full and len(steps) == 1 and passed(steps[0]) and not steps[0].get("codex_fix")
                ),
                final_pass=final_pass,
                functional_pass=functional_pass(steps[0], final_pass, changes) if full else None,
                complete_chain=full,
                codex_fix=any(i.get("codex_fix") for i in steps),
                review=latest["review"],
                verification=latest["verification"],
                retention=latest.get("retention") if final_pass else None,
                corrections=changes,
                reasons=sorted({r for e in changes for r in e["reasons"]}),
            )
        )
        details[-1]["grade"] = delivery_grade(details[-1])
    return dict(**task_summary(details), details=details)


def group_by(items, details, columns):
    # Attribute each call to its provider, but count a cross-provider retry
    # chain exactly once in the mixed row. Weeks start on Monday in Beijing.
    calls = defaultdict(list)
    chains = defaultdict(list)
    for item in items:
        keys = dict(
            project=item["project"],
            model=observed_model(item),
            strategy=dimension(item, "strategy"),
            prompt=dimension(item, "prompt"),
            check=dimension(item, "check"),
            evidence=dimension(item, "evidence"),
            kind=item.get("kind", "other"),
            week=week(item["time"]),
        )
        calls[tuple(keys[k] for k in columns)].append(item)
    for task in details:
        chains[tuple(task[k] for k in columns)].append(task)
    rows = []
    for key in sorted(set(calls) | set(chains)):
        runs = calls[key]
        usage = totals(runs)
        rows.append(
            dict(
                by=dict(zip(columns, key, strict=True)),
                attempts=len(runs),
                usage=usage,
                uncached_input=usage["input_tokens"] - usage["cache_read_input_tokens"]
                if usage
                else None,
                usage_missing=sum(not checked_usage(i.get("usage")) for i in runs),
                duration_ms=sum(i["duration_ms"] for i in runs),
                tasks=task_summary(chains[key]),
                exploration=progress.summarize(runs),
                **interval_summary(runs),
                **token_summary(runs),
            )
        )
    return rows


def compact_tasks(tasks):
    # Keep the default agent-facing query cheap as the ledger grows.
    names = (
        "count",
        "first_pass",
        "final_pass",
        "codex_fixes",
        "codex_fix_rate",
        "fix_types",
        "decided",
        "reworked",
        "functional_pass",
        "functional_samples",
        "reason_coverage",
        "brief_comparison_samples",
        "brief_exceeds_retained",
        "credits_per_accepted_chain",
        "priced_chains",
        "grades",
        "cost",
        "budget_groups",
        "reasons",
    )
    summary = {name: tasks[name] for name in names}
    summary["incomplete"] = tasks["count"] - tasks["complete_chains"]
    latest = tasks["retention"]["latest"]
    if latest["samples"]:
        summary["retention"] = {
            k: latest[k] for k in ("samples", "file_rate", "addition_rate", "deletion_rate")
        }
    if tasks["checks"]["modes"]:
        summary["checks"] = tasks["checks"]
    return summary


def compact_stats(result):
    """Keep incomplete measurements visible without printing individual task or turn IDs."""
    data = {
        k: result[k]
        for k in (
            "model",
            "attempts",
            "exploration",
            "retries",
            "model_requests",
            "unverified",
            "flagged",
            "attempt_usage_missing",
            "verification",
            "usage",
            "uncached_input",
            "reasoning_tokens",
            "other_output_tokens",
            "reasoning_share",
            "reasoning_samples",
            "usage_quality",
            "budget_exceeded",
            "budget_samples",
            "budget_stops",
            "stopped_request_usage",
            "stopped_request_samples",
            "turn_limit_hits",
            "duration_ms",
            "active_ms",
            "peak_parallel",
        )
    }
    if "tasks" in result:
        data["tasks"] = compact_tasks(result["tasks"])
    if "groups" in result:
        data["groups"] = [dict(row, tasks=compact_tasks(row["tasks"])) for row in result["groups"]]
    if "codex" in result:
        totals = result["codex"]
        data["codex"] = {
            k: totals[k]
            for k in (
                "complete",
                "matched_turns",
                "usage",
                "quota",
                "partial_usage",
                "partial_turns",
                "coverage",
                "missing_events",
                "review_responses",
            )
        }
        for key in ("completed_runs", "partial_runs", "unknown_runs"):
            data["codex"][key] = len(totals[key])
    return data


def stats(args):
    if args.days is not None and args.days <= 0:
        raise ValueError("--days must be positive")
    cutoff = time.time() - args.days * 86400 if args.days else 0
    formatted = getattr(args, "format", "json") != "json"
    grouping = getattr(args, "group_by", None)
    if formatted and grouping is None:
        grouping = "model,kind"
    columns = [] if grouping is None else [key.strip() for key in grouping.split(",")]
    fields = ("project", "kind", "model", "week", "strategy", "prompt", "check", "evidence")
    if set(columns).difference(fields) or len(columns) != len(set(columns)):
        raise ValueError("Use each --group-by field once: " + ", ".join(fields))
    kind = getattr(args, "kind", None)
    strategy = getattr(args, "strategy", None)
    selected = args.project
    if selected:
        directory = Path(selected).expanduser().resolve()
        selected = str(project(directory, True) or directory)
    if getattr(args, "thread", None) == "current":
        args.thread = os.environ.get("CODEX_THREAD_ID")
        if not args.thread:
            raise ValueError("--thread current requires CODEX_THREAD_ID")
    records = history(readonly=True) if getattr(args, "readonly", False) else history()
    attempts = [
        metadata(item)
        for item in records.values()
        if item["time"] >= cutoff
        and (not selected or item["project"] == selected)
        and (not kind or item.get("kind", "other") == kind)
        and (not strategy or dimension(item, "strategy") == strategy)
        and (not getattr(args, "thread", None) or item.get("codex_thread") == args.thread)
        and (not args.model or item["requested_model"] == args.model)
    ]
    items = [i for i in attempts if not args.model or canonical_model(i["models"]) == args.model]
    counts = totals(items)
    calls = Counter()
    for item in items:
        calls.update(item.get("calls", {}))
    paths = {
        (i["project"], path) for i in items for path in i.get("step_paths", i.get("paths", []))
    }
    files = sum(i["files"] for i in items)
    incremental = sum(len(i["step_paths"]) if "step_paths" in i else i["files"] for i in items)
    result = dict(
        **token_summary(items),
        **interval_summary(items),
        exploration=progress.summarize(items),
        project=selected or "all",
        thread=getattr(args, "thread", None),
        kind=kind or "all",
        strategy=strategy or "all",
        model=args.model or "all",
        days=args.days,
        runs=len(items),
        attempts=len(attempts),
        unverified=sum(canonical_model(i["models"]) != i["requested_model"] for i in attempts),
        attempt_ms=sum(i["duration_ms"] for i in attempts),
        attempt_execution=Counter(i.get("execution", "unknown") for i in attempts),
        attempt_usage_missing=sum(
            not checked_usage(i.get("usage"), "cache_read_input_tokens") for i in attempts
        ),
        turn_limit_hits=sum(
            any(s.startswith("Max turns (") for s in i["issues"]) for i in attempts
        ),
        execution=Counter(i["execution"] for i in items),
        flagged=sum(bool(i["issues"]) for i in items),
        review=Counter(i["review"] for i in items),
        verification=Counter(i["verification"] for i in items),
        retries=sum(i["retry"] > 0 for i in items),
        changed_files=files,
        file_changes=incremental,
        unique_files=len(paths) if all("paths" in i for i in items) else None,
        duration_ms=sum(i["duration_ms"] for i in items),
        usage=dict(counts),
        usage_missing=sum(
            not checked_usage(i.get("usage"), "cache_read_input_tokens") for i in items
        ),
        uncached_input=counts["input_tokens"] - counts["cache_read_input_tokens"]
        if counts
        else None,
        tool_calls=sum(calls.values()),
        calls=dict(calls),
        model_requests=sum(i["model_requests"] for i in items)
        if all(number(i.get("model_requests")) for i in items)
        else None,
    )
    if args.tasks or columns or formatted:
        result["tasks"] = tasks(attempts, records)
        details = result["tasks"]["details"]
        if columns:
            result["groups"] = group_by(items, details, columns)
        if not getattr(args, "compact", False):
            result["weeks"] = group_by(items, details, ["week"])
            result["runs_detail"] = [
                {
                    k: item.get(k)
                    for k in (
                        "id",
                        "task",
                        "time",
                        "kind",
                        "requested_model",
                        "models",
                        "usage",
                        "usage_quality",
                        "reasoning_tokens",
                        "request_usage",
                        "budget",
                        "projection",
                        "max_turns",
                        "limit_draft",
                        "resumed_draft",
                        "check_retry",
                        "strategy",
                        "prompt_version",
                        "progress",
                        "queue_ms",
                        "proposal_check",
                        "check_mode",
                        "recheck_result",
                        "duration_ms",
                    )
                }
                for item in attempts
            ]
    if args.codex:
        result["codex"] = codex_totals(attempts, getattr(args, "thread", None),
                                       result.get("tasks", {}).get("details", ()))
        if "tasks" in result and not getattr(args, "compact", False):
            for task in result["tasks"]["details"]:
                task["codex_turns"] = [
                    {k: entry[k] for k in ("thread", "turn", "partial", "shared")}
                    for entry in result["codex"]["turns"]
                    if set(task["runs"]).intersection(entry["runs"])
                ]
    if formatted:
        if args.compact:
            result["tasks"].pop("details")
        return result
    return compact_stats(result) if getattr(args, "compact", False) else result
