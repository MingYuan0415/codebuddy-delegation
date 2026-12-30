"""Translate one trusted, previously built Ninja C target to an offline test recipe.

Only query Ninja metadata. No project command line, object or executable from
the build directory is run or copied. The sandbox uses its own system compiler.
"""

import os
import re
import shlex
import subprocess
from itertools import islice
from pathlib import Path

import patches

COMPILERS = {"cc", "gcc", "/usr/bin/cc", "/usr/bin/gcc"}
COMPILE = {
    "-Wall", "-Wextra", "-Wpedantic", "-Werror", "-Wno-unused-parameter", "-Wno-variadic-macros",
    "-UNDEBUG", "-pthread", "-g", "-fno-common", "-fno-omit-frame-pointer",
    "-ffunction-sections", "-fdata-sections",
}
LINK = {"-pthread", "-lpthread", "-lm", "-lrt", "-ldl", "-Wl,--gc-sections"}
STANDARD = re.compile(r"-std=(?:gnu|c)(?:99|11|17|18|23|2x)")
DEFINE = re.compile(r"-D[A-Za-z_]\w*(?:=[-+\w.]+)?", re.ASCII)
TARGET = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.+-]*")
INCLUDE = re.compile(r'(?m)^[ \t]*#[ \t]*include[ \t]*(?:"([^"\n]+)"|<([^>\n]+)>)')


def query(directory, tool, *names):
    result = subprocess.run(
        ["ninja", "-C", str(directory), "-t", tool, *names],
        capture_output=True, timeout=15, text=True, env={**os.environ, "LC_ALL": "C"},
    )
    if result.returncode or not result.stdout.strip():
        raise ValueError(f"Ninja {tool} unavailable. Select a built host C executable")
    return result.stdout.splitlines()


def local(root, directory, name, *, include=False):
    path = directory / name
    normalized = Path(os.path.abspath(path))
    if not normalized.is_relative_to(root) or path.resolve() != normalized:
        raise ValueError("Ninja check requires project-local inputs without links")
    if include and normalized == root:
        return "."
    return patches.path_name(normalized.relative_to(root).as_posix())


def compile_unit(root, directory, words):
    source = output = None
    compile_only = False
    flags = []
    it = iter(words)
    for flag in it:
        if flag in ("-MD", "-MMD", "-MP"):
            continue
        if flag in ("-MF", "-MT", "-MQ"):
            next(it)
        elif flag == "-o" and not output:
            output = next(it)
        elif flag == "-c":
            compile_only = True
        elif not flag.startswith(("-", "@")) and flag.endswith(".c") and not source:
            source = local(root, directory, flag)
        elif flag.startswith("-I"):
            flags.append("-I/work/" + local(root, directory, flag[2:] or next(it), include=True))
        elif flag == "-include":
            flags.extend([flag, "/work/" + local(root, directory, next(it))])
        elif flag in COMPILE or STANDARD.fullmatch(flag) or re.fullmatch("-O[0123gs]", flag):
            flags.append(flag)
        elif DEFINE.fullmatch(flag) and flag.split("=")[0] != "-DNDEBUG":
            flags.append(flag)
        else:
            raise ValueError("Unsupported Ninja compiler option. Use an explicit offline check")
    if (not compile_only or not source or not output or not output.endswith(".o")
            or output.startswith("-")):
        raise ValueError("Expected a C compile rule with one object output")
    return output, dict(source=source, flags=flags)


def link_units(words, objects, target):
    units, flags = [], []
    output = None
    it = iter(words)
    for flag in it:
        if flag in objects:
            units.append(objects.pop(flag))
        elif flag == "-o" and not output:
            output = next(it)
        elif flag.startswith("-Wl,--dependency-file="):
            continue
        elif flag in LINK or re.fullmatch(r"-Wl,--wrap=[A-Za-z_]\w*", flag, re.ASCII):
            flags.append(flag)
        else:
            raise ValueError("Unsupported Ninja link option or input. Select a simple C host test")
    if objects or not units or output != target:
        raise ValueError("Expected one executable directly linked from the selected C objects")
    return dict(units=units, link=flags)


def headers(root, objects, dependencies):
    """Complete Ninja's depfiles before dispatch, including forwarding headers.

    Only follow literal includes from host-selected inputs. A worker adding
    an include cannot cause another read from the checkout.
    """
    # Resolve each header in its own translation unit's include order.
    pending = set()
    for obj, unit in objects.items():
        dirs = tuple(f.removeprefix("-I/work/") for f in unit["flags"] if f.startswith("-I/work/"))
        pending.update((path, dirs) for path in dependencies[obj])
    visited = set()
    inputs = set()
    while pending:
        new = {source for source, _ in pending} - inputs
        patches.ignored(root, sorted(new))
        inputs.update(new)
        visited.update(pending)
        sources, pending = pending, set()
        for source, dirs in sources:
            _, data = patches.read_text_file(root / source)
            for quoted, angled in INCLUDE.findall(data.decode("utf8")):
                name = Path(quoted or angled)
                if name.is_absolute() or ".." in name.parts or name.suffix not in (".h", ".inc"):
                    continue
                search = (Path(source).parent, *dirs) if quoted else dirs
                for prefix in search:
                    if (root / prefix / name).is_file():
                        path = local(root, root, Path(prefix) / name)
                        if (path, dirs) not in visited:
                            pending.add((path, dirs))
                        break
    return sorted(inputs)


def build_directories(root):
    """Look only in conventional native test locations, never crawl a checkout."""
    for name in ("build", "build/host", "build-host", "tests/build"):
        yield root / name
    host = root / "build/agent/host"
    if host.resolve() == host and host.is_dir():
        variants = list(islice(host.glob("*/none"), 33))
        if len(variants) > 32:
            raise ValueError("Too many host builds to select a target automatically")
        yield from variants


def outputs(directory, name):
    lines = query(directory, "query", name)
    if "  outputs:" not in lines:
        return []
    return [line[4:] for line in lines[lines.index("  outputs:") + 1:]
            if line.startswith("    ")]


def discover(root, source):
    """Find a unique direct executable from a host-selected test, before dispatch."""
    path = root / source
    if not path.is_file() or path.resolve() != path:
        return None
    matches = set()
    for directory in build_directories(root):
        if directory.resolve() != directory or any(
            (directory / file).is_symlink() or not (directory / file).is_file()
            for file in ("build.ninja", ".ninja_deps")
        ):
            continue
        for name in (str(path), os.path.relpath(path, directory)):
            try:
                objects = outputs(directory, name)
            except ValueError:  # This spelling isn't present in this graph.
                continue
            for obj in objects:
                if not obj.endswith(".o") or obj.startswith("-"):
                    continue
                for target in outputs(directory, obj):
                    if TARGET.fullmatch(target):
                        matches.add(f"{directory.relative_to(root)}:{target}")
                        if len(matches) > 1:
                            return None
    if matches:
        selector = matches.pop()
        recipe = plan(root, selector)
        if any(unit["source"] == source for unit in recipe["units"]):
            return dict(kind="ninja", selector=selector, plan=recipe, automatic=True)
    return None


def parse_selector(selector):
    directory, sep, target = selector.rpartition(":")
    relative = Path(directory)
    if (not sep or not TARGET.fullmatch(target) or not relative.parts or relative.is_absolute()
            or ".." in relative.parts or not directory.isprintable()):
        raise ValueError("Expected --check-ninja PROJECT_BUILD_DIR:TARGET")
    return relative, target


def plan(root, selector):
    relative, target = parse_selector(selector)
    # A build directory is metadata only. Check inputs still follow the regular
    # private path, ignore, repository and text policies when captured.
    directory = root / relative
    if (directory.resolve() != directory or not (directory / "build.ninja").is_file()
            or any((directory / f).is_symlink() for f in ("build.ninja", ".ninja_deps"))):
        raise ValueError("Expected a local Ninja build directory")
    commands = query(directory, "commands", target)
    objects = {}
    try:
        for i, line in enumerate(commands):
            words = shlex.split(line)
            if words[:2] == [":", "&&"] and words[-2:] == ["&&", ":"]:
                words = words[2:-2]
            if not words or words[0] not in COMPILERS:
                raise ValueError("Expected plain host C compiler and linker rules")
            if i == len(commands) - 1:
                recipe = link_units(words[1:], objects.copy(), target)
            else:
                name, unit = compile_unit(root, directory, words[1:])
                if name in objects:
                    raise ValueError("Duplicate Ninja object output")
                objects[name] = unit
    except StopIteration:
        raise ValueError("Incomplete Ninja compiler or linker option") from None

    # Use actual transitive dependencies, including forced headers, conditional
    # includes and source files included directly by a test.
    dependencies = {obj: {unit["source"]} for obj, unit in objects.items()}
    remaining = set(objects)
    obj = None
    for line in query(directory, "deps", *objects):
        if not line:
            continue
        if not line.startswith("    "):
            obj, marker, _ = line.partition(": #deps ")
            if not marker or obj not in remaining or not line.endswith("(VALID)"):
                raise ValueError("Missing or stale Ninja dependencies. Rebuild the selected test")
            remaining.remove(obj)
            continue
        name = line[4:]
        if name.startswith(("/usr/include/", "/usr/lib/")):
            continue
        if obj is None:
            raise ValueError("Missing Ninja dependency record")
        path = local(root, directory, name)
        if not path.endswith((".c", ".h", ".inc", ".def")):
            raise ValueError("Unsupported project dependency in Ninja C target")
        dependencies[obj].add(path)
    if remaining:
        raise ValueError("Incomplete Ninja dependency information")
    return dict(recipe, inputs=headers(root, objects, dependencies), target=target)
