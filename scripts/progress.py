"""Numeric observations only. Partial streams never authorize a proposal."""

import json
import time
from collections import Counter
from math import isfinite
from os.path import normpath
from statistics import median

import coordination
import patches
from activity import Tracker, blocks
from common import folder_for, history, project_lock, read_json
from tokens import checked_usage, stages

LIMITS = dict(pre_edit_turns=8, max_no_tool_streak=4, read_errors=3, pre_edit_read_bytes=65536)


def events(folder):
    try:
        with (folder / "events.jsonl").open("rb") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                yield from record if isinstance(record, list) else [record]
    except FileNotFoundError:
        record = json.loads((folder / "events.json").read_bytes())
        yield from record if isinstance(record, list) else [record]


def amount(value):
    return type(value) in (float, int) and isfinite(value) and value >= 0


def observe(records, references=(), projected=None, scopes=()):
    tracker = Tracker(projected, scopes)
    calls, before = Counter(), Counter()
    rows, totals, pending_reads = {}, {}, {}
    tool_messages = set()
    first_edit = edit_message = None
    read_errors = read_bytes = reference_reads = 0
    for event in records:
        tracker.observe(event)
        turn = (event.get("_meta") or {}).get("codebuddy.ai/turnUsage") or {}
        request = (event.get("session_id"), turn.get("requestId"))
        if turn.get("kind") == "snapshot":
            totals[request] = turn.get("total") or {}
        for stage in stages(event):
            if stage.get("source", "model") != "model":
                continue
            key = stage.get("messageId") or stage.get("id")
            if key:
                rows.setdefault((request, key), {}).update(stage)
        message = event.get("message") or {}
        mid = event.get("_messageId") or message.get("id") or event.get("message_id")
        for block in blocks(event):
            if block.get("type") == "tool_result":
                prior = pending_reads.pop(block.get("tool_use_id"), None)
                if prior is not None:
                    read_errors += bool(block.get("is_error"))
                    content = block.get("content")
                    if isinstance(content, list):
                        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
                    if prior and isinstance(content, str):
                        read_bytes += len(content.encode())
                continue
            if block.get("type") != "tool_use" or event["type"] == "user":
                continue
            name = block["name"]
            tool_messages.add(mid)
            calls[name] += 1
            if first_edit is None:
                if name in ("Edit", "Write"):
                    first_edit, edit_message = sum(calls.values()), mid
                else:
                    before[name] += 1
            if name == "Read":
                if block.get("id") is not None:
                    pending_reads[block["id"]] = first_edit is None
                args = block.get("input") or {}
                if isinstance(args, str):
                    args = json.loads(args)
                path = normpath(args.get("file_path") or "").removeprefix("/work/")
                reference_reads += path in references

    complete = bool(totals) and all(req in totals for req, _ in rows) and all(
        t.get("creditStatus") == "known" and amount(t.get("credits")) for t in totals.values()
    )
    credits = round(sum(t["credits"] for t in totals.values()), 6) if complete else None
    result = dict(calls=dict(calls), first_edit=first_edit, reference_reads=reference_reads,
                  read_errors=read_errors, pre_edit_read_bytes=read_bytes, credits=credits,
                  pre_edit_read=before["Read"], pre_edit_grep=before["Grep"],
                  pre_edit_glob=before["Glob"], pre_edit_credits=None)
    ordered = list(rows.values())
    ids = [s.get("messageId") for s in ordered]
    if ordered and (first_edit is None or (edit_message and edit_message in ids)):
        index = len(ordered) if first_edit is None else ids.index(edit_message)
        result["pre_edit_turns"] = index
        if first_edit is not None:
            result["first_edit_turn"] = index + 1
        if None not in tool_messages and all(ids[:index]):
            longest = streak = 0
            for key in ids[:index]:
                streak = 0 if key in tool_messages else streak + 1
                longest = max(longest, streak)
            result["max_no_tool_streak"] = longest
        prior = ordered[:index]
        if all(amount(s.get("credits")) for s in prior):
            result["pre_edit_credits"] = round(sum(s["credits"] for s in prior), 6)
        counts = [checked_usage(s.get("usage")) for s in prior]
        if all(counts):
            usage = Counter(input_tokens=0, output_tokens=0, cache_read_input_tokens=0)
            for count in counts:
                usage.update(count)
            result["pre_edit_usage"] = dict(usage)
    if first_edit is None and complete:
        result["pre_edit_credits"] = credits
    result.update(tracker.counts)
    if projected is not None:
        result["new_file_probes"] = tracker.counts["new_file_probes"]
    advisory = dict(result, read_errors=tracker.read_errors)
    result["signals"] = {k: advisory[k] for k, limit in LIMITS.items() if advisory.get(k, 0) >= limit}
    result["signals"].update(tracker.signals())
    return result


def read(folder, references=(), projected=None, scopes=()):
    try:
        return observe(events(folder), references, projected, scopes)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return {}


def classify_legacy(folder, observed, scopes):
    """Recover only read classifications. Leave recorded usage and prices untouched."""
    if not observed.get("read_errors") or "new_file_probes" in observed or not scopes:
        return observed
    try:
        previous = folder / "previous"
        projected = ([p.relative_to(previous).as_posix() for p in previous.rglob("*") if p.is_file()]
                     if previous.is_dir() else read_json(folder / "before.json")["files"])
        replay = read(folder, projected=projected, scopes=scopes)
        if replay.get("read_errors") != observed["read_errors"]:
            return observed
        keys = ("new_file_probes", "unprojected_read_errors", "other_read_errors")
        updated = dict(observed, **{k: replay.get(k, 0) for k in keys})
        signals = dict(observed.get("signals", {}))
        for key in ("read_errors", "unprojected_read_errors"):
            signals.pop(key, None)
            if key in replay["signals"]:
                signals[key] = replay["signals"][key]
        return dict(updated, signals=signals)
    except (OSError, ValueError, TypeError, KeyError):
        return observed


def pending(root, *, compact=False, paths=(), readonly=False):
    with project_lock(root, readonly=readonly):
        active = coordination.active(root, readonly=readonly)
        records = history(readonly=readonly)
    parents = {r.get("parent") for r in records.values()}
    pending = []
    for run in active:
        if run["id"] not in records:
            folder = folder_for(run["id"])
            try:
                projected = (patches.tree(folder / "previous") if (folder / "previous").is_dir()
                             else read_json(folder / "before.json")["files"])
            except FileNotFoundError:
                projected = None
            data = read(folder, run.get("references", ()), projected, run["scopes"])
            try:
                data["advice"] = read_json(folder / "advice.json")
            except FileNotFoundError:
                pass
            if compact:
                data = {key: data[key] for key in ("calls", "first_edit_turn", "signals", "advice")
                        if data.get(key)}
            pending.append(dict(id=run["id"], task=run["task"], action="running", **data))
    for run in records.values():
        if run["project"] != str(root) or run["id"] in parents:
            continue
        if run["review"] == "rework":
            action = "retry"
        elif run["review"] == "pending":
            action = "review"
        elif run["review"] == "passed" and run["verification"] in ("pending", "failed"):
            action = "apply" if run.get("schema") == 2 and not run.get("applied") else "verify"
        else:
            continue
        row = dict(id=run["id"], task=run["task"], action=action,
                   issues=run["issues"], signals=run.get("progress", {}).get("signals", {}),
                   expired=not folder_for(run["id"]).is_dir())
        if run.get("proposal_check"):
            row["check"] = run["proposal_check"]["status"]
        if not row["expired"]:
            row.update(patches.check_followup(run))
            if run.get("recheck_result"):
                row.update(initial_check=row.get("check"), check=run["recheck_result"]["status"])
        if patches.resumable(run) and not row["expired"]:
            row["resumable"] = True
        if compact:
            row = {k: v for k, v in row.items() if v}
        pending.append(row)
    requested = [patches.path_name(path) for path in paths]
    indexed = {**{r["id"]: r for r in active}, **records}
    selected = []
    for row in pending:
        run = indexed[row["id"]]
        if not run.get("applied"):
            row.update(scopes=run.get("scopes", []),
                       contexts=run.get("contexts", []) + run.get("check_contexts", []))
        if not requested or any(coordination.overlaps(path, reserved)
                                for path in requested
                                for reserved in row.get("scopes", []) + row.get("contexts", [])):
            selected.append(row)
    return dict(project=str(root), pending=selected)


def wait(root, args):
    """Observe a fixed set of runs, so later unrelated dispatches cannot extend the wait."""
    if args.timeout < 0:
        raise ValueError("Expected a nonnegative timeout")
    deadline = time.monotonic() + args.timeout
    ids = set(args.id)
    # A live event log can be large. Poll just the reservations and read logs once
    # when the requested workers have exited or the timeout has elapsed.
    while True:
        with project_lock(root, readonly=True):
            active = {run["id"] for run in coordination.active(root, readonly=True)}
        if not ids:
            ids = active
        ready = ids - active
        done = (bool(ready) and args.any) or ready == ids
        remaining = deadline - time.monotonic()
        if done or remaining <= 0:
            if ready:
                records = history(readonly=True)
                for key in ready:
                    if records.get(key, {}).get("project") != str(root):
                        raise ValueError(f"Unknown or interrupted run in this project: {key}")
            rows = pending(root, readonly=True, compact=args.compact)["pending"]
            return dict(project=str(root), timed_out=not done, ready=sorted(ready),
                        pending=[row for row in rows if not ids or row["id"] in ids])
        time.sleep(min(0.25, remaining))


def summarize(items):
    rows = [i["progress"] for i in items if i.get("progress")]
    turns = [r["first_edit_turn"] for r in rows if r.get("first_edit_turn")]
    known = [r for r in rows if r.get("credits") is not None]
    measured = [r for r in rows if r.get("pre_edit_credits") is not None]
    paired = [r for r in measured if r.get("credits") is not None]
    total = sum(r["credits"] for r in paired)
    return dict(
        samples=len(rows), first_edit_samples=len(turns),
        unclassified_read_errors=sum(r.get("read_errors", 0) for r in rows if "new_file_probes" not in r),
        first_edit_turn_median=median(turns) if turns else None,
        signals=Counter(key for r in rows for key in r["signals"]),
        no_edit=sum(r["first_edit"] is None for r in rows),
        credits=round(sum(r["credits"] for r in known), 6) if known else None,
        credit_samples=len(known), pre_edit_samples=len(measured),
        pre_edit_credit_share=sum(r["pre_edit_credits"] for r in paired) / total if total else None,
        paired_credit_samples=len(paired),
        pre_edit_credits=round(sum(r["pre_edit_credits"] for r in measured), 6) if measured else None,
        no_edit_credits=round(sum(r["credits"] for r in known if r["first_edit"] is None), 6)
        if known else None,
        **{key: sum(r.get(key, 0) for r in rows) for key in
           ("reference_reads", "read_errors", "new_file_probes", "pre_edit_read_bytes", "unprojected_read_errors",
            "repeated_reads", "repeated_edits", "edit_errors", "completed_edits")},
    )
