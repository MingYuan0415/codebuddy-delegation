"""Measure text retained in the verified worktree, relative to each proposal's base."""

from collections import Counter
from contextlib import nullcontext
from difflib import SequenceMatcher

import patches
from common import ancestry, folder_for, payload_lock


def changes(before, after):
    if before == after:
        return set(), set()
    removed, added = set(), set()
    for tag, a, b, c, d in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag != "equal":
            removed.update(range(a, b))
            added.update(range(c, d))
    return removed, added


def compare(base, proposed, final):
    """Count equal lines only when both sides introduced them relative to the base."""
    removed, added = changes(base, proposed)
    retained = set(added)
    kept_removed = len(removed)
    local_added = local_removed = 0
    if proposed != final:
        final_removed, final_added = changes(base, final)
        kept_removed = len(removed & final_removed)
        retained.clear()
        matches = SequenceMatcher(None, proposed, final, autojunk=False).get_matching_blocks()
        common = 0
        for a, b, size in matches:
            common += size
            retained.update(a + i for i in range(size) if a + i in added and b + i in final_added)
        local_added = len(final) - common
        local_removed = len(proposed) - common
    return dict(
        added_lines=len(added),
        retained_additions=len(retained),
        retained_bytes=sum(
            len(line if isinstance(line, bytes) else line.encode("utf-8"))
            for line in (proposed[i] for i in retained)
        ),
        deleted_lines=len(removed),
        retained_deletions=kept_removed,
        local_additions=local_added,
        local_deletions=local_removed,
    )


def read(path):
    if not path.exists():
        return None, []
    identity, data = patches.read_text_file(path)
    lines = data.splitlines(keepends=True)
    return identity, lines


def measure(root, item, *, locked):
    if not patches.applicable(item):
        return None
    try:
        folder = folder_for(item["id"])
        with nullcontext() if locked else payload_lock(folder):
            patches.verified(item)
            patches.ignored(root, item["paths"])
            counts = Counter(files=len(item["paths"]), identical_files=0)
            for name in item["paths"]:
                _, base = read(folder / "base" / name)
                proposal_id, proposed = read(folder / "work" / name)
                final_id, final = read(root / name)
                counts["identical_files"] += int(proposal_id == final_id)
                counts.update(compare(base, proposed, final))
            return dict(counts, **rates(counts))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        # Missing or stale evidence must not invalidate an independent verification.
        return None


def sample(root, item, records):
    first = ancestry(item, records)[0]
    latest = measure(root, item, locked=True)
    original = None
    if not first.get("parent"):
        original = latest if first is item else measure(root, first, locked=False)
    return dict(initial=original, latest=latest)


def rates(counts):
    result = {}
    for name, numerator, denominator in (
        ("file_rate", "identical_files", "files"),
        ("addition_rate", "retained_additions", "added_lines"),
        ("deletion_rate", "retained_deletions", "deleted_lines"),
    ):
        result[name] = counts[numerator] / counts[denominator] if counts[denominator] else None
    return result


def summary(tasks):
    eligible = [t for t in tasks if t["final_pass"]]
    result = {}
    for point in ("initial", "latest"):
        samples = [t["retention"][point] for t in eligible if (t.get("retention") or {}).get(point)]
        totals = Counter()
        for sample in samples:
            totals.update({key: n for key, n in sample.items() if not key.endswith("_rate")})
        result[point] = dict(
            samples=len(samples),
            eligible=len(eligible),
            coverage=len(samples) / len(eligible) if eligible else None,
            **rates(totals),
            **totals,
        )
    return result
