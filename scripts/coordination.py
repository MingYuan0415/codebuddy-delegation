"""Coordinate overlapping work in one outer checkout, including its submodules."""

import fcntl
import json
import os
from contextlib import contextmanager

from common import Busy, STATE, ancestry, digest, dump, history, lock, lookup, mkdir, project_lock


def directory(root):
    return STATE / "active" / digest(os.fsencode(root))


def active(root, readonly=False):
    """Called under the project lock. A dead owner releases its file lock on exit."""
    runs = []
    for path in sorted(directory(root).glob("*.json")):
        try:
            with path.open() as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    runs.append(json.load(handle))
                else:
                    if readonly:
                        continue
                    path.unlink(missing_ok=True)
        except FileNotFoundError:
            # The owner just finished and removed its registration.
            continue
    return runs


def status(root, limit, compact, readonly=False):
    runs = []
    if root and directory(root).is_dir():
        with project_lock(root, readonly=readonly):
            runs = active(root, readonly=readonly)
    result = dict(
        max_parallel=limit, active_runs=len(runs), available_slots=max(0, limit - len(runs))
    )
    if not compact:
        result["active"] = runs
    return result


def overlaps(a, b):
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def check_conflicts(runs, scopes, contexts):
    for run in runs:
        pairs = (
            (scopes, run["scopes"] + run["contexts"] + run.get("check_contexts", [])),
            (contexts, run["scopes"]),
        )
        for requested, reserved in pairs:
            for a in requested:
                for b in reserved:
                    if overlaps(a, b):
                        raise Busy(
                            "Overlapping active assignment",
                            code="scope_conflict",
                            run_id=run["id"],
                            path=a,
                            active_path=b,
                        )


@contextmanager
def reserve(root, limit, run_id, task, scopes, contexts, parent, references=()):
    """Enter under project_lock, then keep only the reservation during inference."""
    runs = active(root)
    check_conflicts(runs, scopes, contexts)
    if len(runs) >= limit:
        raise Busy(
            "No free assignment slots",
            code="capacity",
            max_parallel=limit,
            active_runs=[run["id"] for run in runs],
        )
    path = mkdir(directory(root)) / (run_id + ".json")
    with path.open("x") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.write(
                dump(dict(id=run_id, task=task, scopes=scopes, contexts=contexts, parent=parent, references=references))
            )
            handle.flush()
            yield
        finally:
            path.unlink(missing_ok=True)


@contextmanager
def chain_lock(root, run_id):
    # The parent links never change. Refresh mutable state after taking the lock.
    records = history()
    first = ancestry(lookup(root, run_id, records), records)[0]
    try:
        with lock(STATE / "chains" / (first["id"] + ".lock"), False):
            yield
    except Busy as error:
        if error.details["code"] == "busy":
            raise Busy("Task chain already in use", code="chain_busy", run_id=run_id) from None
        raise
