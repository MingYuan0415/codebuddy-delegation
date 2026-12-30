"""Distinguish successful runtime tests from syntax, documentation and command checks."""

from collections import Counter
from pathlib import Path


def test_paths(kind, paths):
    if kind == "docs":
        return False
    return kind in ("test", "regression", "mock") or bool(paths) and all(
        "tests" in Path(p).parts or Path(p).name.startswith("test_") or Path(p).stem.endswith("_test")
        for p in paths
    )


def level(result):
    """Use only completed built-in actions. A custom argv may merely compile a test."""
    if not result:
        return "unchecked"
    if result.get("status") != "passed":
        return result.get("status") or "unknown"
    if result.get("kind") == "argv":
        return "command"
    actions = set(result.get("performed") or ())
    if actions & {"python-unittest", "c-test"}:
        return "partial" if result.get("skipped_tests") else "runtime"
    if actions & {"python-syntax", "c-syntax"}:
        return "syntax"
    if "markdown" in actions:
        return "markdown"
    return "unknown"


def latest(item):
    return item.get("recheck_result") or item.get("proposal_check")


def feedback(item, result):
    evidence = level(result)
    fields = dict(check_level=evidence)
    if evidence == "partial" or (
            evidence in ("syntax", "command", "unknown", "unchecked", "markdown")
            and test_paths(item.get("kind"), item.get("paths"))
            and (result or item.get("check_mode") != "none")):
        fields["runtime_unconfirmed"] = True
    return fields


def observations(item):
    """Recover all recorded rechecks, including superseded diagnostics."""
    rows = [e["recheck_result"] for e in item.get("events", ())
            if e.get("event") == "recheck" and e.get("recheck_result")]
    if not rows and item.get("recheck_result"):
        rows.append(item["recheck_result"])
    return rows


def summary(details):
    tests = [d for d in details if d["test_task"]]
    passed = sum(d["evidence"] == "runtime" for d in tests)
    events = [entry for d in details for entry in d["recheck_history"]]
    results = [d.get("latest_test") or {} for d in details]
    targets = [r for r in results if "target_passed" in r]
    return dict(
        levels=Counter(d["evidence"] for d in details),
        native=Counter(d["evidence"] for d in details if (d.get("latest_test") or {}).get("native")),
        targets=dict(samples=len(targets), passed=sum(r["target_passed"] for r in targets),
                     skipped=sum(r.get("target_skipped", 0) for r in targets)),
        test_tasks=dict(count=len(tests), runtime_passed=passed,
                        rate=passed / len(tests) if tests else None,
                        levels=Counter(d["evidence"] for d in tests)),
        observations=dict(count=len(events),
                          statuses=Counter(e["status"] for e in events),
                          causes=Counter(e["cause"] for e in events if e.get("cause")),
                          duration_ms=sum(e.get("duration_ms", 0) for e in events)),
    )
