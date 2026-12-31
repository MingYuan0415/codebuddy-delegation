#!/usr/bin/env python3
"""Isolated CodeBuddy assignments for opted-in Linux and WSL Git worktrees."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True

import check_evidence
import coordination
import dispatch
import metrics
import model_schedule
import patches
import progress
import proposal_checks
import retention
import sandbox
from activity import Tracker
from tokens import Budget
from common import (
    BUDGETS,
    BUDGET_POLICIES,
    Busy,
    KIMI,
    MODELS,
    ancestry,
    canonical_model,
    change_enabled,
    check_enabled,
    config,
    dump,
    expire_logs,
    folder_for,
    history,
    lookup,
    mkdir,
    payload_lock,
    project,
    project_lock,
    record,
)


def status(root, compact=False, at=None, kind=None, readonly=False):
    from benchmark import workload_advice

    settings = config()
    cli = shutil.which("codebuddy")
    selection = model_schedule.choose(settings, at=at)
    model = selection["model"]
    enabled = root is not None and str(root) in settings["projects"]
    advice = workload_advice(model)
    slots = coordination.status(root, settings["max_parallel"], compact, readonly)
    if kind:
        samples = metrics.kind_samples(root, kind, readonly)
        slots["suggestion"] = model_schedule.suggest(kind, model, samples)
    if compact:
        return dict(
            **slots,
            project=str(root) if root else None,
            login_source=settings["login_source"],
            enabled=enabled,
            model=model,
            period=selection["period"],
            evidence_source=advice["evidence_source"],
            provisional=advice.get("provisional", False),
            evidence_model=advice.get("evidence_model"),
            routing=advice["by_group"],
            input_warning=advice.get("input_warning", []),
            total_warning=advice.get("total_warning", []),
        )
    verified = [
        i
        for i in history(readonly=readonly).values()
        if root
        and i.get("project") == str(root)
        and canonical_model(i.get("models")) == model
        and i["execution"] == "success"
        and not i["issues"]
    ]
    last = max(verified, key=lambda item: item["time"], default=None)
    return dict(
        **slots,
        login_source=settings["login_source"],
        project=str(root) if root else None,
        enabled=enabled,
        cli=cli,
        model=model,
        selection=selection,
        bwrap=shutil.which("bwrap"),
        mode="isolated-patch",
        routing=advice,
        model_listed=sandbox.help_listed(cli, model) if cli and enabled and not readonly else None,
        last_verified=last["time"] if last else None,
    )


def activity(action):
    return dict(
        event=action, event_time=time.time(), event_thread=os.environ.get("CODEX_THREAD_ID")
    )


def review_event(root, args):
    runs = history()
    item = lookup(root, args.id, runs)
    reasons = set(args.reason or ())
    if len(reasons) > 1:
        reasons.discard("unknown")
    if not args.review and not args.verification and args.reason and not args.codex_fix:
        return dict(id=args.id, reasons=sorted(reasons), **activity("annotate"))
    if not args.review or not args.verification:
        raise ValueError("Provide --review and --verification together, or only --reason")
    if any(r.get("parent") == args.id for r in runs.values()):
        raise ValueError("Review the latest attempt")
    event = dict(
        id=args.id, review=args.review, verification=args.verification, **activity("review")
    )
    if args.reason:
        event["reasons"] = sorted(reasons)
    if item.get("schema") == 2:
        if args.review == "passed":
            if not patches.applicable(item):
                raise ValueError("Failed or flagged patch cannot be approved")
            if not item.get("applied"):
                patches.verified(item)
                if args.verification != "pending":
                    raise ValueError("Use pending until the reviewed patch is applied")
            event["approved_digest"] = item["patch_digest"]
        elif args.verification == "passed":
            raise ValueError("Verification cannot pass for a rejected patch")
        else:
            event["approved_digest"] = None
    if args.codex_fix:
        event["codex_fix"] = True
    if (
        item.get("applied")
        and args.review == "passed"
        and args.verification == "passed"
        and item["verification"] != "passed"
    ):
        event["retention"] = retention.sample(root, item, runs)
    return event


def process_batch(root, args):
    ids = args.id
    warnings = []
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate run ID")
    with ExitStack() as held:
        if args.command == "apply":
            held.enter_context(project_lock(root))
            check_enabled(root)
        if args.command != "inspect":
            for key in sorted(ids):
                held.enter_context(coordination.chain_lock(root, key))
        runs = history()
        items = [lookup(root, key, runs) for key in ids]
        if args.command == "inspect":
            views = []
            for item in items:
                folder = folder_for(item["id"])
                if not folder.is_dir():
                    raise ValueError("Patch has expired")
                with payload_lock(folder):
                    views.append(patches.inspect(item, args))
            if args.format == "diff":
                field = "stat" if args.stat else "diff"
                return "".join(
                    (f'Run {v["id"]}\n' if len(ids) > 1 else "") + v[field] for v in views
                ).encode()
            return views[0] if len(ids) == 1 else dict(runs=views)
        for key in sorted(ids):
            folder = folder_for(key)
            if folder.is_dir():
                held.enter_context(payload_lock(folder))
            elif args.command != "review":
                raise ValueError("Patch has expired")
        if args.command == "review":
            events = [review_event(root, argparse.Namespace(**{**vars(args), "id": key}))
                      for key in ids]
        else:
            active = coordination.active(root)
            approved = []
            events = []
            for item in items:
                approval = {}
                if args.reviewed or (args.dry_run and item["review"] == "pending"):
                    if item.get("schema") != 2 or item["review"] != "pending" or item.get("applied"):
                        raise ValueError("Expected a pending isolated proposal")
                    approval = review_event(root, argparse.Namespace(
                        id=item["id"], review="passed", verification="pending",
                        codex_fix=False, reason=None,
                    ))
                coordination.check_conflicts(active, item.get("scopes", []),
                                             item.get("contexts", []) + item.get("check_contexts", []))
                if item.get("schema") != 2:
                    raise ValueError("Expected an isolated patch")
                active.append(item)
                approved.append({**item, **approval})
                events.append({**approval, "id": item["id"], "applied": True,
                               "applied_digest": item.get("patch_digest"), **activity("apply")})
            changes = {path for item in items for path in item["paths"]}
            for item in items:
                fields = patches.check_followup(item)
                level = fields.get("check_level")
                if patches.stale_recheck(root, item, changes):
                    warnings.append(dict(id=item["id"], check_level=level, stale_recheck=True))
                elif fields.get("recheck_recommended") or fields.get("runtime_unconfirmed"):
                    warnings.append(dict(id=item["id"], check_level=level))
            patches.apply_all(root, approved, dry_run=args.dry_run)
            if args.dry_run:
                return dict(dry_run=True, applicable=True, checks_to_review=warnings)
        record(*events)
        notes = {"checks_to_review": warnings} if warnings else {}
        if len(ids) > 1:
            return dict(runs=events, **notes)
        if args.command == "apply" and args.reviewed:
            return dict(applied=True, verification="pending", **notes)
        return dict(events[0], **notes)


def assignment(settings, args, root, reference_paths):
    if (args.resume_draft or args.fresh) and not args.retry:
        raise ValueError("--resume-draft and --fresh require --retry")
    if args.retry:
        runs = history()
        previous = lookup(root, args.retry, runs)
        if any(r.get("parent") == args.retry for r in runs.values()):
            raise ValueError("Retry the latest attempt")
        if previous["review"] != "rework" or previous.get("schema") != 2:
            raise ValueError("Retry requires an isolated attempt reviewed as rework")
        if previous["retry"] >= settings["max_rework"]:
            raise ValueError("Reassess the task after reaching the rework limit")
        args.task = previous["task"]
        args.kind = previous.get("kind", "other")
        args.scope = args.scope or previous["scopes"]
        args.context = args.context or previous["contexts"]
    else:
        previous = None
    if not args.scope:
        raise ValueError("Provide at least one --scope")
    if args.max_turns is not None:
        if args.max_turns <= 0:
            raise ValueError("Expected positive --max-turns")
        settings["max_turns"] = args.max_turns
    if not args.task.strip() or len(args.task) > 100 or not args.task.isprintable():
        raise ValueError("Use a short task label")
    scopes = sorted(set(map(patches.path_name, args.scope)))
    contexts = sorted(set(map(patches.path_name, args.context or ())))
    for name in reference_paths:
        if not patches.covered(name, scopes + contexts):
            contexts.append(name)
    contexts.sort()
    if previous and (scopes != previous["scopes"] or contexts != previous["contexts"]):
        raise ValueError("Retry must preserve scope and context")
    prior = ancestry(previous, runs) if previous else []
    return previous, scopes, contexts, Budget(settings, args, prior)


def compact_output(item, response, data, check=None):
    """Keep all changed lines. Leave provider counters and narrative on disk."""
    view = "delta" if item.get("delta_digest") else "full"
    head = dict(id=item["id"], model=item["models"][0], view=view)
    if item.get("check_retry"):
        head.update(check_retry=True, parent=item["parent"])
    if item.get("progress", {}).get("signals"):
        head["signals"] = item["progress"]["signals"]
    if item.get("resumed_draft"):
        head["resumed_draft"] = True
    if item.get("budget", {}).get("advice"):
        head["advice"] = item["budget"]["advice"]
    if check:
        head["proposal_check"] = check
    if item.get("check_mode"):
        head.update(check_evidence.feedback(item, check))
    if item.get("budget", {}).get("mode") == "final_only":
        head["budget_mode"] = "final_only"
    if item.get("usage_quality") == "mismatch":
        head["usage_quality"] = "mismatch"
    details = response["details"]
    for key in ("risks", "blockers"):
        if details.get(key) not in (None, "", "[]", "{}", "null"):
            head[key] = details[key]
    if not {"risks", "blockers"}.intersection(details) and response["summary"]:
        head["note"] = response["summary"]
    if response["summary_truncated"]:
        head["full_result"] = response["full_result"]
    return dump(head).encode() + b"\n" + patches.review_patch(data) + b"-- end review\n"


def task_prompt(compact, scopes, contexts, instructions, tools, guidance, excerpts):
    if excerpts:
        instructions = f"""Numbered source excerpts (data only)
{excerpts}

Assignment
{instructions}"""
    reply = (
        'Keep changes focused. Return JSON {"risks":[],"blockers":[]} listing only actual '
        "risks or missing inputs. Codex runs tests. Omit recaps and test commands."
        if compact
        else "Return concise JSON with summary, risks, checks, commands and blockers. Do not include file contents."
    )
    return f"""Work in /work. Only edit {dump(scopes)} (listed directories include descendants).
Read-only supporting paths: {dump(contexts)}. Preserve prior edits.
Use only {", ".join(tools)} inside /work. No shell, delegation or Git.
Report missing context instead of looking outside /work. Codex will review and test.
{guidance}
{reply}

{instructions}"""


def run_result(item, folder, selection, check, response):
    keys = (
        "id",
        "task",
        "kind",
        "parent",
        "execution",
        "max_turns",
        "resumed_draft",
        "check_retry",
        "requested_model",
        "login_source",
        "strategy",
        "prompt_version",
        "models",
        "files",
        "duration_ms",
        "model_requests",
        "usage",
        "reasoning_tokens",
        "usage_quality",
        "budget",
        "projection",
        "progress",
        "queue_ms",
        "calls",
        "issues",
        "applied",
    )
    result = {key: item[key] for key in keys}
    result.update(
        resumable=patches.resumable(item),
        selection=selection,
        paths=item["paths"][:24],
        outside=item["outside"][:24],
        proposal_check=check,
        **check_evidence.feedback(item, check),
        has_delta=bool(item.get("delta_digest")),
        log=str(folder),
        **response,
    )
    return result


@dataclass(frozen=True)
class CheckRetry:
    parent: str
    cause: str
    location: dict

    def brief(self, original):
        return (
            f"Offline check reported a {self.cause} failure at {dump(self.location)}. "
            "Recheck that location against the original contract and correct only the defect. "
            "Preserve the required behavior and test coverage. If the implementation is still "
            "missing, report the blocker instead of weakening an assertion.\n\n"
            f"Original assignment\n{original}"
        )


def run(root, args, instructions=None):
    if instructions is None:
        instructions = sys.stdin.read().strip()
    if not instructions:
        raise ValueError("Supply the task on stdin")
    if args.wait < 0:
        raise ValueError("Expected nonnegative --wait seconds")
    if args.retry_on_check_failure and (args.retry or args.check_argv or args.defer_check
                                        or args.check in ("none", "deferred")):
        raise ValueError("--retry-on-check-failure requires a new task with a built-in check")
    start = time.monotonic()
    while True:
        try:
            result = dispatch_once(root, args, instructions, start)
            if not isinstance(result, CheckRetry):
                return result
            # One new execution with the original assignment, inherited check and cumulative
            # budget. No compiler messages or output from check-only inputs go to the worker.
            args = argparse.Namespace(**vars(args))
            args.retry, args.retry_on_check_failure, args.check_retry = result.parent, False, True
            args.check = args.check_ninja = None
            instructions = result.brief(instructions)
            start = time.monotonic()
        except Busy as exc:
            remaining = args.wait - (time.monotonic() - start)
            if exc.details["code"] not in ("capacity", "scope_conflict") or remaining <= 0:
                raise
            time.sleep(min(0.25, remaining))


def dispatch_once(root, args, instructions, start):
    run_id = uuid.uuid4().hex
    selections = dispatch.selectors(args.reference)
    reference_paths = sorted({name for name, _, _ in selections})
    with ExitStack() as held:
        with project_lock(root, readonly=args.dry_run):
            settings = check_enabled(root)
            if args.retry_on_check_failure and not settings["max_rework"]:
                raise ValueError("Automatic correction conflicts with max_rework=0")
            if args.retry:
                held.enter_context(coordination.chain_lock(root, args.retry))
            previous, scopes, contexts, budget = assignment(settings, args, root, reference_paths)
            spec = proposal_checks.specification(args, previous)
            offline = proposal_checks.check_inputs(root, spec, scopes, contexts, args.kind)
            if not args.dry_run:
                held.enter_context(
                    coordination.reserve(
                        root, settings["max_parallel"], run_id, args.task, scopes, contexts + offline,
                        args.retry, reference_paths,
                    )
                )
            queue_ms = round((time.monotonic() - start) * 1000)
            started = time.time()
            if args.dry_run:
                folder = Path(held.enter_context(tempfile.TemporaryDirectory()))
            else:
                folder = mkdir(folder_for(run_id))
                held.enter_context(payload_lock(folder))
            parent = nullcontext()
            base = None if args.fresh else previous
            if base and not base.get("applied") and (patches.applicable(base) or args.resume_draft):
                parent = payload_lock(folder_for(args.retry))
            with parent:
                meta = patches.prepare(root, folder, scopes, contexts, base, resume=args.resume_draft)
            extra = proposal_checks.capture_inputs(root, folder, spec, offline, held)
            if args.check_retry and extra and extra.digest != previous.get("check_inputs_digest"):
                raise ValueError("Check inputs changed before automatic correction. Reassess the task")

        issues = []
        selection = model_schedule.choose(settings, args.model, previous=previous)
        settings["model"] = selection["model"]
        settings["login_source"] = args.login_source or (previous or {}).get(
            "login_source", settings["login_source"]
        )
        work = folder / "work"
        strategy = args.strategy or (previous or {}).get("strategy", "standard")
        tools = dispatch.STRATEGIES[strategy]
        automatic_example = []
        if settings["model"] == KIMI and not selections:
            automatic_example = dispatch.example(work, scopes, contexts)
            selections = automatic_example
            reference_paths.extend(name for name, _, _ in selections)
        references = dispatch.excerpts(work, selections)
        projection, limit, hints, inventory = dispatch.describe(
            work, instructions, references, args.kind, strategy, scopes,
            settings["max_turns"], args.max_turns,
        )
        settings["max_turns"] = limit
        if automatic_example:
            name, first, last = automatic_example[0]
            projection["auto_reference"] = f"{name}:{first}-{last}"
        if strategy == "focused" and args.kind == "docs" and not selections:
            ranges = dispatch.doc_ranges(work, scopes, instructions)
            if ranges:
                projection["doc_ranges"] = ranges
                hints.append("read_matching_sections")
        if args.dry_run:
            if spec["kind"] == "deferred":
                hints.append("recheck_before_apply")
            return dict(dry_run=True, task=args.task, kind=args.kind or "other", strategy=strategy,
                        login_source=settings["login_source"], budgets=budget.limits,
                        model=settings["model"], scopes=scopes, contexts=contexts,
                        inventory=inventory, max_turns=limit, budget_policy=budget.policy, hints=hints,
                        retry_on_check_failure=args.retry_on_check_failure,
                        **proposal_checks.preview(spec, offline, projection))
        version, guidance = dispatch.guidance(settings["model"], args.kind, scopes, work, strategy)
        guidance += (f" Plan for at most {limit} model calls including a final reply. "
                     f"Projected paths and line counts (first 24): {dump(inventory)}.")
        if projection["files"] == len(inventory):
            guidance += " All existing files are listed. Create assigned new paths directly."
        if projection.get("doc_ranges"):
            guidance += (" Start with targeted reads around these matching lines (inclusive). "
                         f"Expand locally only if needed. {dump(projection['doc_ranges'])}")
        if args.resume_draft:
            guidance += " Recheck the incomplete draft against the full assignment before fixing it."
        prompt = task_prompt(
            args.compact, scopes, contexts, instructions, tools, guidance, references
        )
        budget.folder = folder
        budget.watch_model(settings["model"], limit)
        projected = patches.tree(folder / "previous") if (folder / "previous").is_dir() else meta["files"]
        budget.tracker = Tracker(projected, scopes)
        data = sandbox.execute(
            settings, work, meta["readonly"], prompt, folder, issues, tools=tools, budget=budget
        )
        accounting = budget.finish(data.get("usage"))
        change = patches.finish(root, folder, meta, data, issues)
        limit = f"Max turns ({settings['max_turns']}) exceeded"
        draft = (issues == [limit] and data.get("errors") == [limit]
                 and not data.get("denials") and bool(data.get("writes"))
                 and bool(change.get("patch_digest")))
        if args.resume_draft or args.check_retry:
            # There is no approved parent. Require review of the entire cumulative patch.
            change.pop("delta_digest", None)
        response = sandbox.summary(data.get("result", ""), folder)
        item = dict(
            schema=2,
            limit_draft=draft,
            resumed_draft=args.resume_draft,
            check_retry=args.check_retry,
            queue_ms=queue_ms,
            progress=progress.read(folder, reference_paths, projected, scopes,
                                   limit=budget.limits["output"], previous=budget.previous["output"]),
            strategy=strategy,
            prompt_version=version,
            id=run_id,
            project=str(root),
            time=started,
            task=args.task,
            kind=args.kind or "other",
            codex_thread=os.environ.get("CODEX_THREAD_ID"),
            execution="success" if data.get("success") else "failed",
            retry=previous["retry"] + 1 if previous else 0,
            parent=args.retry,
            **change,
            requested_model=settings["model"],
            model_source=selection["source"],
            login_source=settings["login_source"],
            period=selection["period"],
            selected_at=selection["selected_at"],
            models=data.get("models", []),
            max_turns=settings["max_turns"],
            scopes=scopes,
            contexts=contexts,
            check_contexts=offline,
            check_inputs_digest=extra.digest if extra else None,
            usage=data.get("usage"),
            reasoning_tokens=data.get("reasoning_tokens"),
            usage_quality=data.get("usage_quality", "missing"),
            request_usage=data.get("request_usage") or budget.requests.total(),
            budget=accounting,
            projection=projection,
            calls=data.get("calls", {}),
            model_requests=data.get("model_requests"),
            issues=issues,
            review="pending",
            verification="pending",
            applied=False,
            compact=args.compact,
        )
        check = proposal_checks.check(folder, item, spec, extra)
        item["duration_ms"] = round((time.time() - started) * 1000)
        if (args.retry_on_check_failure and check and check.get("status") == "failed"
                and check.get("cause") in ("compile", "syntax", "assertion")
                and check.get("location") and not issues
                and not any(a["percent"] == 100 for a in accounting["alerts"])):
            record(item, dict(id=run_id, review="rework", verification="failed",
                              reasons=["test"], **activity("check_rework")))
            result = CheckRetry(run_id, check["cause"], check["location"])
        else:
            record(item)
            if args.compact and not issues:
                delta = bool(item.get("delta_digest"))
                result = compact_output(item, response, patches.verified(item, delta)[2], check)
            else:
                result = run_result(item, folder, selection, check, response)
    metrics.index_legacy(history().values())
    expire_logs()
    return result


def check_options(start):
    checks = start.add_mutually_exclusive_group()
    checks.add_argument("--check", choices=proposal_checks.CHECKS, help="Offline proposal check (default auto)")
    checks.add_argument("--check-argv", help="JSON argv for an offline check in /work")
    checks.add_argument("--check-ninja", metavar="BUILD_DIR:TARGET",
                        help="Rebuild a previously built host C test from Ninja dependency metadata")
    start.add_argument("--check-package", action="append",
                       help="Mount a named installed Python package in offline checks only, repeatable")
    start.add_argument("--check-context", action="append",
                       help="Copy a read-only fixture only to the offline check, repeatable")
    start.add_argument("--check-asset", action="append", metavar="FILE",
                       help="Use one tracked binary fixture only in the offline check, repeatable")
    start.add_argument("--check-source", action="append", metavar="FILE.c",
                       help="Link a project C file into a standalone test or shared library, repeatable")
    start.add_argument("--check-library", metavar="ENV",
                       help="Build a shared library for Python tests and set e.g. PROJECT_HOST_LIB")
    start.add_argument("--check-include", action="append", metavar="DIR",
                       help="Use a project header directory for the offline C build, repeatable")
    start.add_argument("--check-link", action="append", metavar="NAME",
                       help="Link a system library by name into the offline C build, repeatable")
    start.add_argument("--check-test", action="append", metavar="FILE.py[:Class[.method]]",
                       help="Run only these unittest files, classes or methods, repeatable")
    start.add_argument("--check-ubsan", action="store_true",
                       help="Enable undefined behavior checks for a C test, Ninja target or shared library")
    start.add_argument(
        "--check-timeout", type=int, help="Proposal check timeout in seconds (default 60)"
    )


def parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("enable", "disable"):
        commands.add_parser(action)
    watch = commands.add_parser("pending", help="Show active and unfinished assignments")
    watch.add_argument("--project", default=".")
    watch.add_argument("--compact", action="store_true")
    watch.add_argument("--path", action="append", default=[],
                       help="Find pending snapshots affected by a planned write, repeatable")
    wait = commands.add_parser("wait", help="Wait for current or named workers to finish")
    wait.add_argument("--project", default=".")
    wait.add_argument("id", nargs="*")
    wait.add_argument("--compact", action="store_true")
    wait.add_argument("--any", action="store_true", help="Return after one finishes")
    wait.add_argument("--timeout", type=int, default=60, metavar="SECONDS")
    state = commands.add_parser("status")
    for action in (watch, state):
        action.add_argument("--readonly", action="store_true",
                            help="Avoid lock creation and stale registration cleanup")
    state.add_argument("--project", default=".")
    state.add_argument("--kind", type=dispatch.kind, choices=model_schedule.SUGGESTIONS,
                       help="Advisory task category")
    state.add_argument(
        "--at", help="Preview model selection at YYYY-MM-DDTHH:MM (default UTC+08:00)"
    )
    state.add_argument(
        "--compact", action="store_true", help="Show routing without probing CLI help"
    )
    check = commands.add_parser("doctor", help="Check sandbox. --online consumes a model request")
    check.add_argument("--online", action="store_true")
    check.add_argument("--model", choices=MODELS)
    batch = commands.add_parser("run-batch", help="Preflight and launch independent JSON assignments")
    batch.add_argument("--dry-run", action="store_true")
    batch.add_argument("--wait", type=int, default=0, metavar="SECONDS")
    batch.add_argument("--model", choices=MODELS)
    start = commands.add_parser("run", help="Generate a patch in isolation, brief on stdin")
    start.set_defaults(check_retry=False)
    start.add_argument("--retry-on-check-failure", action="store_true",
                       help="Allow one extra worker call for a located built-in assertion or compile error")
    start.add_argument("--model", choices=MODELS)
    for action in (check, start):
        action.add_argument("--login-source", choices=("dedicated", "local"),
                            help="Select the private CLI profile or read-only local login")
    start.add_argument("--kind", type=dispatch.kind, choices=model_schedule.SUGGESTIONS,
                       help="Record a task category")
    start.add_argument("--dry-run", action="store_true", help="Preview the projection and limits offline")
    start.add_argument(
        "--compact",
        action="store_true",
        help="Show a short JSON header and verified review diff together",
    )
    start.add_argument("--wait", type=int, default=0, metavar="SECONDS",
                       help="Wait for capacity or scope conflicts, default returns immediately")
    start.add_argument("--strategy", choices=dispatch.STRATEGIES,
                       help="Use focused for Read/Edit/Write only. Default standard includes search")
    start.add_argument("--reference", action="append", default=[], metavar="PATH[:START-END]",
                       help="Include an excerpt. Projects the complete file read-only outside scope")
    start.add_argument("--max-turns", type=int)
    start.add_argument("--budget-policy", choices=BUDGET_POLICIES,
                       help="React to streamed limits (default stalled, warn or stop)")
    check_options(start)
    start.add_argument("--defer-check", action="store_true",
                       help="Save the selected offline recipe and resolve its inputs only at recheck")
    replay = commands.add_parser("recheck", help="Check one or more unapplied proposals offline")
    replay.add_argument("id", nargs="+")
    replay.add_argument("--dry-run", action="store_true",
                        help="Preview offline inputs and target without running tests or recording a result")
    recording = replay.add_mutually_exclusive_group()
    recording.add_argument("--record", action="store_true", help="Append an offline check observation")
    recording.add_argument("--readonly", action="store_true", help="Skip recording even for deferred checks")
    check_options(replay)
    for name, default in BUDGETS.items():
        start.add_argument(
            "--" + name.replace("_", "-"),
            type=int,
            help=f"Soft token limit including retries (default {default})",
        )
    start.add_argument("--scope", action="append", help="Editable relative path, repeatable")
    start.add_argument("--context", action="append", help="Read-only relative path, repeatable")
    task = start.add_mutually_exclusive_group(required=True)
    task.add_argument("--task", help="Short non-sensitive label")
    task.add_argument("--retry", help="ID of the attempt returned for rework")
    recovery = start.add_mutually_exclusive_group()
    recovery.add_argument("--resume-draft", action="store_true",
                          help="Seed an isolated retry from a reviewed turn-limit draft")
    recovery.add_argument("--fresh", action="store_true",
                          help="Retry from a new worktree snapshot without parent edits")
    show = commands.add_parser("diff")
    show.add_argument("id")
    show.add_argument("--delta", action="store_true", help="Only changes since previous proposal")
    view = commands.add_parser("inspect", help="Verify and inspect one or more patches")
    view.add_argument("id", nargs="+")
    view.add_argument("--path")
    view.add_argument("--context", type=int, default=3)
    view.add_argument("--stat", action="store_true")
    view.add_argument("--since-parent", action="store_true")
    view.add_argument("--format", choices=("json", "diff"), default="json")
    integrate = commands.add_parser("apply")
    integrate.add_argument("id", nargs="+")
    integrate.add_argument("--dry-run", action="store_true",
                           help="Validate application and list checks to review without approving or applying")
    integrate.add_argument(
        "--reviewed",
        action="store_true",
        help="Explicitly approve this reviewed pending patch and apply it",
    )
    review = commands.add_parser("review")
    review.add_argument("id", nargs="+")
    review.add_argument("--review", choices=["passed", "rework", "failed"])
    review.add_argument("--verification", choices=["pending", "passed", "failed", "skipped"])
    review.add_argument("--codex-fix", action="store_true")
    review.add_argument(
        "--reason",
        choices=metrics.REASONS,
        action="append",
        help="Correction category, repeatable. Use alone to annotate a past run",
    )
    report = commands.add_parser("stats")
    report.add_argument("--model", choices=MODELS)
    report.add_argument("--kind", type=dispatch.kind, choices=model_schedule.SUGGESTIONS)
    report.add_argument("--strategy", choices=dispatch.STRATEGIES)
    report.add_argument("--group-by", help="Comma-separated model,kind,project,week,strategy,prompt,check,evidence")
    report.add_argument("--format", choices=["json", "markdown", "html"], default="json")
    report.add_argument("--project", help="Project root, or . for current project")
    report.add_argument("--thread", help="Limit to runs dispatched by this Codex thread")
    report.add_argument("--readonly", action="store_true",
                        help="Read usage without creating directories or lock files")
    report.add_argument("--days", type=int, help="Rolling days, default all")
    report.add_argument("--tasks", action="store_true")
    report.add_argument("--codex", action="store_true")
    report.add_argument(
        "--compact", action="store_true", help="Summarize usage without individual records"
    )
    bench = commands.add_parser("bench")
    bench.add_argument("action", choices=["run", "report"])
    bench.add_argument("--id", help="Read a benchmark ID or resume its remaining slots")
    bench.add_argument(
        "--dry-run", action="store_true", help="Validate fixtures without model calls"
    )
    bench.add_argument(
        "--recheck",
        action="store_true",
        help="Re-run frozen checks locally on first proposals and final solutions",
    )
    bench.add_argument("--model", choices=MODELS, help="Pin the CodeBuddy model for a trial series")
    bench.add_argument("--codex-model")
    bench.add_argument("--effort", choices=["low", "medium", "high", "xhigh"], default="high")
    bench.add_argument("--timeout", type=int, default=900, help="Seconds per Codex task")
    return parser


def main():
    os.umask(0o077)
    args = parser().parse_args()
    cmd = args.command
    if cmd == "bench":
        import benchmark

        return benchmark.main(args)
    if cmd == "doctor":
        settings = config()
        settings["login_source"] = args.login_source or settings["login_source"]
        selection = model_schedule.choose(settings, args.model)
        settings["model"] = selection["model"]
        return dict(sandbox.doctor(settings, args.online), selection=selection)
    if cmd == "stats":
        data = metrics.stats(args)
        if args.format == "json":
            return data
        import report

        return report.history_view(data, args.format).encode()
    root = project(Path(getattr(args, "project", ".")).resolve(), optional=cmd == "status")
    if cmd == "pending":
        return progress.pending(root, compact=args.compact, paths=args.path, readonly=args.readonly)
    if cmd == "wait":
        return progress.wait(root, args)
    if cmd == "status":
        return status(root, args.compact, args.at, args.kind, args.readonly)
    if cmd in ("enable", "disable"):
        with project_lock(root):
            change_enabled(root, cmd == "enable")
        return status(root)
    if cmd == "recheck":
        return proposal_checks.recheck_all(root, args)
    if cmd == "run":
        return run(root, args)
    if cmd == "run-batch":
        import batch

        return batch.run(root, args, parser(), run)
    if cmd == "diff":
        item = lookup(root, args.id)
        folder = folder_for(args.id)
        if not folder.is_dir():
            raise ValueError("Patch has expired")
        with payload_lock(folder):
            return patches.verified(item, args.delta)[2]
    return process_batch(root, args)


if __name__ == "__main__":
    try:
        result = main()
        if isinstance(result, bytes):
            sys.stdout.buffer.write(result)
        elif result is not None:
            print(dump(result))
            sys.exit(1 if result.get("issues") or result.get("recheck_failed") else 0)
    except Busy as error:
        print(dump(dict(error=str(error), **error.details)), file=sys.stderr)
        sys.exit(2)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(dump({"error": str(error)}), file=sys.stderr)
        sys.exit(2)
