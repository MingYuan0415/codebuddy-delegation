"""Task guidance and excerpts from the validated candidate snapshot."""

import re
from collections import Counter
from itertools import islice
from pathlib import Path

import check_evidence
import patches
from common import DEEPSEEK, TOOLS, dump

STRATEGIES = {"standard": TOOLS, "focused": ("Read", "Edit", "Write")}
ALIASES = {"tests": "test", "documentation": "docs", "regressions": "regression"}
IDENTIFIER = re.compile(r"(?:--)?[A-Za-z0-9_][A-Za-z0-9_.-]{3,}")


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
    mixed = len({Path(name).suffix for name in scopes} & {".c", ".cpp", ".py"}) > 1
    if category in ("test", "regression", "mock") and (mixed or len(inputs) > 12 or projection["bytes"] > 131072):
        hints.append("split_fixture_and_cases")
    if projection["bytes"] > 65536 and not excerpts:
        hints.append("provide_line_references")
    if category == "docs" and len(scopes) > 2:
        hints.append("limit_to_one_topic_and_its_translation")
    if category == "docs" and strategy == "focused" and len(scopes) <= 2 and projection["bytes"] <= 32768:
        hints.append("consider_local_for_short_factual_edits")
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


def doc_ranges(work, scopes, brief):
    """Point focused reads at distinctive terms, without copying long documents."""
    terms = Counter(word.rstrip(".").lower() for word in IDENTIFIER.findall(brief)
                    if word.startswith("--") or "_" in word or "." in word.rstrip(".")
                    or any(c.isupper() for c in word[1:]))
    windows = {}
    if not terms:
        return windows
    for name in scopes:
        source = work / name
        if len(windows) == 4:
            break
        if source.suffix.lower() != ".md" or not source.is_file() or source.stat().st_size < 16384:
            continue
        lines = source.read_text(encoding="utf8").splitlines()
        hits = {}
        for index, line in enumerate(lines, 1):
            words = {w.rstrip(".").lower() for w in IDENTIFIER.findall(line)}
            words.update(w.rsplit(".", 1)[0] for w in tuple(words) if "." in w)
            if matched := words.intersection(terms):
                hits[index] = matched
        counts = Counter(word for row in hits.values() for word in row)
        # Favor a term's introduction and nearby matches across separate sections.
        first = {}
        for index, row in hits.items():
            for word in row:
                first.setdefault(word, index)
        weights = {i: sum(terms[w] * (2 if first[w] == i else 1) / counts[w]
                          for w in sorted(row)) for i, row in hits.items()}
        scores = {i: sum(weights.get(j, 0) for j in range(i - 8, i + 9)) for i in hits}
        choices = []
        for index in sorted(scores, key=lambda i: -scores[i]):
            if all(abs(index - other) >= 32 for other in choices):
                choices.append(index)
                if len(choices) == 4:
                    break
        if choices:
            windows[name] = [[max(i - 12, 1), min(len(lines), i + 19)] for i in sorted(choices)]
    return windows


def guidance(model, kind, scopes, work, strategy):
    test = check_evidence.test_paths(kind, scopes)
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
        version = "deepseek-13"
        new = [p for p in scopes if not (work / p).exists()]
        if new:
            task += f" New destinations {dump(new)} are absent. Write them directly from the contract."
        if len(new) < len(scopes):
            task += " Use targeted Read(offset, limit) for existing locations, then Edit."
        task += (" Reuse excerpts. Read only projected paths. Files mentioned as future dependencies "
                 "or examples may be absent. Never probe alternative directory prefixes. "
                 "Reserve the last two calls for unfinished edits and the final reply.")
        if kind == "docs":
            task += (" Preserve headings, wrapping, code fences, switches and the existing terminology. "
                     "Match paths, flags and defaults in both languages. Report conflicting facts "
                     "without inferring new prerequisites, ownership or build behavior.")
        elif kind == "mock":
            task += (" Size call logs for all attempts, including failures and re-entry. Check capacity "
                     "before indexing and reset per-case counters independently of live resources.")
        elif test:
            task += (" Check the API argument representation, units and return types against the "
                     "contract. Use public behavior and a small independent oracle. For missing "
                     "members or callbacks, report the missing contract instead of guessing. "
                     "Bound loops and verify paths and subprocess output streams against the fixture.")
    else:
        version = "kimi-7"
        new = [p for p in scopes if not (work / p).exists()]
        if new:
            task += f" New paths {dump(new)} are absent. Write them directly."
        task += (" Read only projected paths. When a file is absent, use the supplied contract "
                 "or report the missing fact. Never guess missing APIs or try alternate directory prefixes. "
                 "Match the example's names and layout. Avoid duplicate cases and unrelated edits.")
        if kind == "docs":
            task += " Keep the section order, heading levels and table structure. Update paired facts together."
        elif kind == "mock" or (test and any(re.search(r"(mock|fake)", Path(p).stem, re.I) for p in scopes)):
            task += (" Implement only observed calls. Reset state between cases. Follow ownership, "
                     "callback order and teardown rules, including partial initialization.")
        elif kind == "algorithm":
            task += (" Verify units, rounding, tolerances and return shape at boundaries. For selection "
                     "and pruning, trace a tie and a strict improvement. Check the specified order "
                     "against an independent small oracle. Guard intermediate overflow.")
        elif test:
            task += (" Verify types and units. Derive expected values independently. "
                     "Preserve unscaled fields. Check adjacent bounds after offsets and scaling. "
                     "Use a small fixture that reaches the intended branch, including ties and exclusions "
                     "where relevant. Check preconditions, inject faults on the intended operation, "
                     "wait for observable events and verify repeated cleanup.")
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
