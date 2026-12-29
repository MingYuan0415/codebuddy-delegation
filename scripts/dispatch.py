"""Task guidance and excerpts from the validated candidate snapshot."""

import re
from itertools import islice
from pathlib import Path

import patches
from common import DEEPSEEK, TOOLS, dump

STRATEGIES = {"standard": TOOLS, "focused": ("Read", "Edit", "Write")}
ALIASES = {"tests": "test", "documentation": "docs", "regressions": "regression"}


def kind(value):
    return ALIASES.get(value, value)


def turn_limit(cap, explicit, category, strategy, scopes, projection):
    """Leave room for the final response, and preserve both lower caps and explicit choices."""
    if explicit is not None:
        return explicit
    if strategy == "focused" and len(scopes) == 1 and projection["files"] <= 5:
        if projection["bytes"] <= 32768 and category in ("test", "regression", "docs"):
            return min(12, cap)
    return cap


def describe(work, instructions, excerpts, category, strategy, scopes, cap, explicit):
    inputs = sorted(p for p in work.rglob("*") if p.is_file())
    projection = dict(files=len(inputs), bytes=sum(p.stat().st_size for p in inputs),
                      brief_bytes=len(instructions.encode()), reference_bytes=len(excerpts.encode()))
    limit = turn_limit(cap, explicit, category, strategy, scopes, projection)
    hints = []
    if category in ("test", "regression") and (len(inputs) > 12 or projection["bytes"] > 131072):
        hints.append("split_fixture_and_cases")
    if projection["bytes"] > 65536 and not excerpts:
        hints.append("provide_line_references")
    if category == "docs" and len(scopes) > 2:
        hints.append("limit_to_one_topic_and_its_translation")
    # Only expose the inventory of the existing projection. Never expand the input set.
    inventory = []
    for file in inputs[:24]:
        name = file.relative_to(work).as_posix()
        inventory.append([name, len(file.read_bytes().splitlines())])
    return projection, limit, hints, inventory


def selectors(values):
    result = []
    for value in dict.fromkeys(values):
        name, sep, window = value.partition(":")
        start, end = 1, None
        if sep:
            if not re.fullmatch(r"[0-9]+-[0-9]+", window):
                raise ValueError("Expected --reference PATH[:START-END]")
            start, end = map(int, window.split("-"))
            if not 1 <= start <= end:
                raise ValueError("Invalid reference range")
        result.append((patches.path_name(name), start, end))
    return result


def excerpts(work, selections):
    blocks = []
    for name, start, end in selections:
        source = work / name
        if not source.is_file() or source.resolve() != source:
            raise ValueError(f"Missing reference in isolated snapshot: {name}")
        with source.open(encoding="utf-8") as stream:
            lines = islice(stream, start - 1, end)
            text = "".join(f"{i}\t{line}" for i, line in enumerate(lines, start))
        if not text and end is not None:
            raise ValueError(f"Reference starts past the end of {name}")
        blocks.append(f"/work/{name}\n{text}".rstrip("\n"))
    return "\n\n".join(blocks)


def example(work, scopes, contexts):
    """Choose one short sibling example from already projected read-only files."""
    for scope in scopes:
        target = Path(scope)
        if target.suffix.lower() not in (".py", ".md", ".c", ".h", ".cpp", ".hpp"):
            continue
        parent = work / target.parent
        if not parent.is_dir():
            continue
        siblings = sorted(p for p in parent.iterdir()
                          if p.suffix == target.suffix and p.is_file() and not p.is_symlink()
                          and patches.covered(p.relative_to(work).as_posix(), contexts))
        for sibling in siblings:
            name = sibling.relative_to(work).as_posix()
            with sibling.open(encoding="utf8") as stream:
                lines = list(islice(stream, 48))
            # Prefer the first definition or section over a license or include list.
            pattern = {
                ".md": r"^#{1,4} ",
                ".py": r"^(?:async )?(?:def|class) ",
            }.get(target.suffix.lower(), r"^[\w *]+\([^;]*$")
            start = next((i for i, line in enumerate(lines) if re.match(pattern, line[:256])), 0)
            end = min(len(lines), start + 12)
            while end > start and len("".join(lines[start:end]).encode()) > 768:
                end -= 1
            if "".join(lines[start:end]).strip():
                return [(name, start + 1, end)]
    return []


def guidance(model, kind, scopes, work, strategy):
    test = kind in ("test", "regression", "mock") or all(
        "tests" in Path(p).parts or Path(p).name.startswith("test_") for p in scopes
    )
    if kind == "docs":
        task = ("Patch only the specified facts in place. Preserve adjacent wording and paired "
                "translations. Keep names, limits and behavior equivalent across languages. "
                "Omit speculation, recaps and claims about unverified behavior or hardware.")
    elif kind == "refactor":
        task = "Apply the requested transformation consistently. Preserve unrelated behavior."
    elif test:
        task = ("Reuse existing fixtures. Check externally visible outcomes and boundary cases. "
                "Follow supplied contracts for planned APIs. Reset mocks and release resources "
                "between cases. Avoid reproducing production logic in the test.")
    else:
        task = "Use the nearby pattern and implement the requested behavior."
    if model == DEEPSEEK:
        version = "deepseek-11"
        new = [p for p in scopes if not (work / p).exists()]
        if new:
            task += f" Write new files {dump(new)} directly from the example."
        if len(new) < len(scopes):
            task += " Use targeted Read(offset, limit) for existing locations, then Edit."
        task += (" Reuse excerpts. After a failed lookup, narrow it once or report the missing "
                 "contract. Finish the smallest complete edit before exploring another path. "
                 "Reserve the last two calls for unfinished edits and the final reply.")
        if test:
            task += " Implement only the assigned mocks and scenarios. Keep the fixture small."
    else:
        version = "kimi-5"
        new = [p for p in scopes if not (work / p).exists()]
        if new:
            task += f" New paths {dump(new)} are absent. Write them directly."
        task += (" Match the nearest example's names, layout and level of detail. "
                 "Avoid extra abstractions, unrelated cleanup and duplicate cases.")
        if kind == "docs":
            task += " Keep the section order, heading levels and table structure. Update paired facts together."
        elif kind == "mock" or (test and any(re.search(r"(mock|fake)", Path(p).stem, re.I) for p in scopes)):
            task += (" Implement only observed calls. Reset state between cases. Follow ownership, "
                     "callback order and teardown rules, including partial initialization.")
        elif kind == "algorithm":
            task += (" Derive expected values independently. State units, rounding and tolerances. "
                     "Check both sides of discontinuities and guard intermediate overflow.")
        elif test:
            task += (" Use the smallest fixture that fits the assigned cases. Derive expected "
                     "values independently. For ranges, calculate the last valid and first "
                     "invalid examples in the same units. For state changes, check preconditions, "
                     "failure and repeated cleanup. Inject faults only on the intended operation. "
                     "Wait for observable events instead of guessing a delay.")
            if kind == "regression":
                task += " Show the exact trigger, observable failure and a neighboring passing control."
        elif kind != "refactor":
            task += (" Preserve caller contracts. Check boundaries, ownership transfer and error "
                     "propagation. Release each acquired resource once on partial failure.")
    if strategy == "focused":
        task += " Use supplied locations and examples. Identify missing facts precisely."
    else:
        task += " Keep lookups local to the nearest relevant source."
    return version, task
