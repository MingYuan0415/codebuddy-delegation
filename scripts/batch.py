"""Validate a batch before starting independent CLI processes."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import coordination
from common import check_enabled, dump

ENTRY = Path(__file__).with_name("delegate.py")
MULTIPLE = {"scope", "context", "reference", "check_package", "check_context", "check_asset", "check_source",
            "check_test", "check_include", "check_link"}
STRINGS = {"task", "kind", "strategy", "check", "check_ninja", "model", "budget_policy", "login_source",
           "check_library"}
INTEGERS = {"max_turns", "check_timeout", "budget_input", "budget_uncached", "budget_output"}


def arguments(row):
    if not isinstance(row, dict) or not {"task", "brief", "scope"} <= row.keys():
        raise ValueError("Each assignment requires task, brief and scope")
    if not isinstance(row["brief"], str) or not row["brief"].strip():
        raise ValueError("Each brief must be nonempty text")
    result = ["run", "--compact"]
    for key, value in row.items():
        option = "--" + key.replace("_", "-") + "="
        if key == "brief":
            continue
        if key in ("retry_on_check_failure", "check_ubsan", "defer_check") and type(value) is bool:
            if value:
                result.append(option[:-1])
        elif key in MULTIPLE:
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError(f"Expected a path array for {key}")
            result.extend(option + name for name in value)
        elif key in INTEGERS and type(value) is int:
            result.append(option + str(value))
        elif key in STRINGS and isinstance(value, str):
            result.append(option + value)
        elif key == "check_argv" and isinstance(value, list):
            result.append(option + dump(value))
        else:
            raise ValueError(f"Unexpected option or value type: {key}")
    if any("\0" in v for v in result):
        raise ValueError("Invalid batch argument")
    return result


def execute(job):
    argv, row = job
    try:
        process = subprocess.run(
            [sys.executable, "-B", str(ENTRY), *argv], input=row["brief"],
            stdout=subprocess.PIPE, text=True, check=False,
        )
        if process.returncode == 0:
            # Keep the whole proposal on disk. Independent review uses inspect/diff.
            head = json.loads(process.stdout.partition("\n")[0])
            return dict(task=row["task"], **head)
        if process.returncode == 1 and process.stdout:
            failure = json.loads(process.stdout)
            return {k: failure.get(k) for k in ("task", "id", "issues", "resumable", "models",
                                                "parent", "check_retry")}
        return dict(task=row["task"], issues=[f"Dispatch exited {process.returncode}. See stderr"])
    except (OSError, ValueError) as error:
        return dict(task=row["task"], issues=[str(error)])


def run(root, args, parser, dispatch):
    settings = check_enabled(root)
    rows = json.load(sys.stdin)
    if not isinstance(rows, list) or not rows:
        raise ValueError("Supply a nonempty JSON array of assignments")
    plans, jobs, reservations = [], [], []
    for row in rows:
        argv = arguments(row) + [f"--wait={args.wait}"]
        if args.model:
            if "model" in row and row["model"] != args.model:
                raise ValueError("Conflicting batch and task models")
            argv.append("--model=" + args.model)
        plan = dispatch(root, parser.parse_args([*argv, "--dry-run"]), row["brief"].strip())
        if any(p["task"] == plan["task"] for p in plans):
            raise ValueError("Use distinct labels within a batch")
        coordination.check_conflicts(reservations, plan["scopes"], plan["contexts"] + plan["check_contexts"])
        reservations.append(dict(plan, id=plan["task"]))
        plans.append(plan)
        jobs.append((argv, row))
    slots = coordination.status(root, settings["max_parallel"], True, readonly=True)
    if args.dry_run:
        return dict(dry_run=True, plans=plans, **slots)
    workers = min(len(jobs), max(1, slots["available_slots"]))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(execute, job) for job in jobs]
        try:
            results = [future.result() for future in futures]
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    errors = [result["task"] for result in results if result.get("issues")]
    checks = [row["task"] for row in results if row.get("runtime_unconfirmed")
              or row.get("proposal_check", {}).get("status")
              in ("failed", "timeout", "unavailable", "skipped", "deferred")]
    return dict(runs=results, issues=errors, checks_to_review=checks)
