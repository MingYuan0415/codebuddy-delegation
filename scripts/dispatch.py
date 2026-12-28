"""Task guidance and excerpts from the validated candidate snapshot."""

import re
from itertools import islice
from pathlib import Path

import patches
from common import DEEPSEEK, TOOLS, dump

STRATEGIES = {"standard": TOOLS, "focused": ("Read", "Edit", "Write")}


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


def guidance(model, kind, scopes, work, strategy):
    test = kind in ("test", "regression") or all(
        "tests" in Path(p).parts or Path(p).name.startswith("test_") for p in scopes
    )
    if kind == "docs":
        task = "Update only specified facts and sections. Preserve adjacent text and paired translations."
    elif kind == "refactor":
        task = "Apply the requested transformation consistently. Preserve unrelated behavior."
    elif test:
        task = ("Reuse fixtures and helpers. Check observable behavior without duplicating "
                "implementation constants. Follow the supplied contract even for planned APIs.")
    else:
        task = "Use the nearby pattern and implement the requested behavior."
    if model == DEEPSEEK:
        version = "deepseek-9-merged"
        new = [p for p in scopes if not (work / p).exists()]
        if new:
            task += f" Write new files {dump(new)} directly from the example."
        if len(new) < len(scopes):
            task += " Use targeted Read(offset, limit) for existing locations, then Edit."
    else:
        version = "kimi-2-merged"
        task += " Check the acceptance list, boundaries, failure paths and callers."
    if strategy == "focused":
        task += " Use supplied locations and examples. Identify missing facts precisely."
    else:
        task += " Keep lookups local to the nearest relevant source."
    return version, task
