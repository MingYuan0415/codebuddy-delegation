"""Run an optional host-selected check in a fresh, offline copy of a proposal."""

import json
import re
import shutil
import subprocess
import sysconfig
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

import coordination
import host_c
import patches
import sandbox
from common import (digest, dump, folder_for, history, lookup, payload_lock, project_lock,
                    read_json, record, write_json)

CHECKS = ("auto", "none", "deferred", "python-unittest", "python-syntax", "c-syntax", "c-test", "markdown")
RUNNER = Path(__file__).with_name("check_runner.py")
PACKAGE_ROOT = "/opt/check-packages"


def package_mounts(names):
    """Resolve only selected installed package directories for the offline process."""
    roots = {Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib")}
    mounts = []
    for name in sorted(set(names)):
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.libs)?", name):
            raise ValueError(f"Expected an installed Python package directory: {name}")
        matches = [root / name for root in roots if (root / name).is_dir()]
        if len(matches) != 1:
            raise ValueError(f"Missing or ambiguous check package: {name}")
        path = matches[0]
        if path.resolve() != path or not (name.endswith(".libs") or (path / "__init__.py").is_file()):
            raise ValueError(f"Invalid check package directory: {name}")
        mounts.extend(["--ro-bind", str(path), f"{PACKAGE_ROOT}/{name}"])
    if mounts:
        mounts.extend(["--setenv", "PYTHONPATH", PACKAGE_ROOT, "--setenv", "PYTHONDONTWRITEBYTECODE", "1"])
    return mounts


def test_paths(kind, paths):
    return kind in ("test", "regression", "mock") or all(
        "tests" in Path(p).parts or Path(p).name.startswith("test_") or Path(p).stem.endswith("_test")
        for p in paths
    )


def selected(spec, folder, item):
    """Resolve the recipe anew on every attempt, from verified changed paths."""
    mode = spec["kind"]
    if mode == "argv" or "argv" in spec:  # Includes previously saved unittest commands.
        return spec
    if mode == "none":
        return None
    if mode == "ninja":
        plan = spec["plan"]
        if not set(item["paths"]).intersection(plan["inputs"]):
            raise ValueError("The selected target does not cover a changed input")
        payload = dict(units=plan["units"], link=plan["link"])
        return dict(spec, builtin=True, argv=["/usr/bin/python3", "-I", "-B", "-c",
                                            RUNNER.read_text(), mode, dump(payload)])
    tests = test_paths(item["kind"], item["paths"])
    extensions = {
        "auto": {".py", ".md", ".c"} if tests else {".py", ".md"},
        "python-unittest": {".py"}, "python-syntax": {".py"},
        "c-test": {".c"}, "c-syntax": {".c"}, "markdown": {".md"},
    }
    names = [p for p in item["paths"] if Path(p).suffix.lower() in extensions[mode]
             and (folder / "work" / p).is_file()]
    if mode == "auto" and not names:
        return None
    if mode == "auto" and tests:
        mode = "auto-tests"
    return dict(spec, builtin=True, argv=["/usr/bin/python3", "-I", "-B", "-c",
                                        RUNNER.read_text(), mode, dump(names)])


def specification(args, previous):
    if args.check:
        spec = dict(kind=args.check)
    elif args.check_ninja is not None:
        spec = dict(kind="ninja", selector=args.check_ninja)
    elif args.check_argv is not None:
        argv = json.loads(args.check_argv)
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(s, str) and "\0" not in s for s in argv)
            or not argv[0]
        ):
            raise ValueError("--check-argv expects a JSON array of command arguments")
        spec = dict(kind="argv", argv=argv)
    elif previous and previous.get("check_digest"):
        spec = read_json(folder_for(previous["id"]) / "check.json")
        if digest(dump(spec).encode()) != previous["check_digest"]:
            raise ValueError("Retry check changed. Supply the intended check again")
    else:
        spec = dict(kind="auto")
    if args.check_timeout is not None and args.check_timeout <= 0:
        raise ValueError("Expected positive --check-timeout")
    if args.check_package:
        spec["packages"] = sorted(set(args.check_package))
    if args.check_context:
        spec["contexts"] = sorted(set(map(patches.path_name, args.check_context)))
    if args.command == "recheck" and spec["kind"] == "deferred" and not args.check:
        spec["kind"] = "auto"
    if spec["kind"] in ("none", "deferred"):
        if args.command == "recheck":
            raise ValueError("Select --check auto or an explicit offline recipe for recheck")
        if spec.get("packages") or spec.get("contexts"):
            raise ValueError("Check inputs need an enabled proposal check")
    if spec.get("packages"):
        package_mounts(spec["packages"])
    spec["timeout"] = args.check_timeout or spec.get("timeout", 60)
    return spec


def check_inputs(root, spec, scopes, contexts, kind=None):
    """Reserve only dependencies outside the model projection for a target check."""
    offline = list(spec.get("contexts", []))
    if any(coordination.overlaps(a, b) for a in offline for b in scopes + contexts):
        raise ValueError("Check-only inputs must be separate from the model projection")
    discovered = None
    if (spec["kind"] == "auto" and not offline and len(scopes) == 1
            and scopes[0].endswith(".c") and test_paths(kind, scopes)):
        try:
            discovered = host_c.discover(root, scopes[0])
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # Missing, stale or unsupported metadata leaves the built-in check in place.
        if discovered:
            spec.update(discovered)
    if spec["kind"] == "ninja":
        plan = discovered["plan"] if discovered else host_c.plan(root, spec["selector"])
        if "plan" in spec and plan != spec["plan"]:
            raise ValueError("Ninja recipe changed. Select the intended target again")
        if not any(patches.covered(path, scopes) for path in plan["inputs"]):
            raise ValueError("Select a Ninja target that uses the assigned scope")
        spec["plan"] = plan
        offline.extend(path for path in plan["inputs"]
                       if not patches.covered(path, scopes + contexts + offline))
    return sorted(offline)


def recheck(root, args):
    """Keep the original check and approval independent from a later offline observation."""
    with ExitStack() as held:
        trial = Path(held.enter_context(tempfile.TemporaryDirectory()))
        with project_lock(root, readonly=True):
            item = lookup(root, args.id, history(readonly=True))
            draft = patches.resumable(item)
            if item.get("applied") or not (patches.applicable(item) or draft):
                raise ValueError("Expected an unapplied clean proposal or verified turn-limit draft")
            save = not args.readonly and (args.record or item.get("check_mode") == "deferred")
            if save:
                held.enter_context(coordination.chain_lock(root, args.id))
                records = history(readonly=True)
                item = lookup(root, args.id, records)
                if any(r.get("parent") == args.id for r in records.values()):
                    raise ValueError("Record a recheck only on the latest attempt")
            held.enter_context(payload_lock(folder_for(args.id)))
            folder, meta, _ = patches.verified(item)
            patches.check_originals(root, meta, item["paths"])
            spec = specification(args, item)
            offline = check_inputs(root, spec, item["scopes"], item["contexts"], item["kind"])
            coordination.check_conflicts(coordination.active(root, readonly=True), [],
                                         item["scopes"] + item["contexts"] + offline)
            extra = patches.capture(root, trial / "check-inputs", [], offline) if offline else None
        shutil.copytree(folder / "work", trial / "work")
        result = check(trial, item, spec, extra, draft=draft)
        if not result:
            raise ValueError("No matching check. Supply an explicit recipe")
        patches.check_originals(root, meta, item["paths"])
        if extra:
            patches.check_originals(root, extra, [])
        outcome = dict(id=args.id, recorded=save, proposal_check=result, draft=draft,
                       recheck_failed=result["status"] != "passed")
        if item.get("check_contexts"):
            try:
                patches.check_inputs(root, folder, meta, item)
            except (OSError, ValueError) as error:
                outcome["apply_blocked"] = str(error)
        if save:
            observation = {k: result[k] for k in ("kind", "status", "duration_ms", "cause", "performed")
                           if k in result}
            if "apply_blocked" in outcome:
                observation["apply_blocked"] = True
            record(dict(id=args.id, event="recheck", event_time=time.time(), recheck_result=observation))
        return outcome


def run_check(folder, meta, spec, expected, extra=None):
    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryFile() as output:
        copy = Path(d) / "candidate"
        shutil.copytree(folder / "work", copy)
        candidate = patches.tree(copy)
        if patches.snapshot_digest(candidate) != expected:
            raise ValueError("Candidate changed while preparing the check")
        readonly = list(meta["readonly"])
        if extra:
            # Inputs for offline validation are never present in the model's /work.
            source = folder / "check-inputs" / "base"
            if patches.tree(source) != extra["files"]:
                raise ValueError("Offline check inputs changed")
            shutil.copytree(source, copy, dirs_exist_ok=True)
            if patches.tree(copy) != {**candidate, **extra["files"]}:
                raise ValueError("Offline check inputs changed while copying")
            readonly.extend(extra["readonly"])
        cmd = sandbox.environment("/usr/bin/python3", copy, readonly, network=False)
        cmd[-1:-1] = package_mounts(spec.get("packages", []))
        process = subprocess.run(
            cmd + spec["argv"],
            cwd=copy,
            timeout=spec["timeout"],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            check=False,
        )
        if not process.returncode:
            if spec.get("builtin"):
                output.seek(max(0, output.tell() - 256))
                lines = output.read().decode("utf8", errors="replace").splitlines()
                if not lines or not lines[-1].startswith("proposal-check "):
                    return "failed", "The proposal check exited before reporting its result"
                return "passed", lines[-1].removeprefix("proposal-check ")[:160]
            return "passed", ""
        output.seek(max(0, output.tell() - 2048))
        tail = output.read().decode("utf-8", errors="replace").strip()
        unavailable = tail.startswith("bwrap:") or (spec.get("builtin") and (
            "ModuleNotFoundError:" in tail or "No such file or directory" in tail
            or "ImportError: cannot import name" in tail or "undefined reference to" in tail
        ))
        status = "unavailable" if unavailable else "failed"
        return status, tail or f"Exit {process.returncode}"


def diagnosis(status, text, paths):
    """Expose a fixed category and optional changed-file location, never arbitrary output."""
    if status == "unavailable":
        if "fatal error:" in text and "No such file or directory" in text:
            return dict(cause="missing_header", hint="check_ninja_or_check_context")
        if "undefined reference to" in text:
            return dict(cause="missing_symbol", hint="check_ninja_or_check_argv")
        if "ModuleNotFoundError:" in text or "ImportError:" in text:
            return dict(cause="missing_import", hint="check_context_or_check_package")
        return dict(cause="environment")
    if status != "failed":
        return {}
    # A caller or "included from" line can mention the candidate even when
    # the failure belongs to a separate test fixture. Use the actual error site.
    if "AssertionError" in text or "SyntaxError:" in text or "IndentationError:" in text:
        cause = "assertion" if "AssertionError" in text else "syntax"
        frames = re.findall(r'File "(/work/[^"\n]+)", line (\d{1,7})\b', text)
        location = frames[-1] if frames else None
    else:
        match = re.search(r'/work/([^\n]+?):(\d{1,7}):\d+: (?:fatal )?error:', text)
        cause = "compile"
        if not match:
            match = re.search(r'/work/([^\n]+?):(\d{1,7}): [^\n]*Assertion [^\n]*failed\.', text)
            cause = "assertion"
        if not match:
            return dict(cause="other")
        location = "/work/" + match[1], match[2]
    result = dict(cause=cause)
    if location and location[0].removeprefix("/work/") in paths:
        result["location"] = dict(path=location[0].removeprefix("/work/"), line=int(location[1]))
    return result


def check(folder, item, spec, extra=None, *, draft=False):
    if not spec:
        return None
    write_json(folder / "check.json", spec)
    item["check_digest"] = digest(dump(spec).encode())
    item["check_mode"] = spec["kind"]
    eligible = patches.applicable(item) or (draft and patches.resumable(item))
    if spec["kind"] == "deferred" and eligible:
        item["proposal_check"] = dict(kind="deferred", status="deferred")
        return dict(item["proposal_check"], recheck_recommended=True)
    if spec["kind"] == "none" or (spec["kind"] == "auto" and not eligible):
        return None
    started = time.monotonic()
    status, summary = "skipped", ""
    if eligible:
        try:
            _, meta, _ = patches.verified(item)
            recipe = selected(spec, folder, item)
            if recipe is None:
                return None
            status, summary = run_check(folder, meta, recipe, item["candidate_digest"], extra)
        except subprocess.TimeoutExpired:
            status, summary = "timeout", f"Check exceeded {spec['timeout']} seconds"
        except (OSError, ValueError) as error:
            status, summary = "unavailable", str(error)[-600:]
    result = dict(
        kind=spec["kind"], status=status, duration_ms=round((time.monotonic() - started) * 1000)
    )
    if spec["kind"] == "ninja":
        plan = spec["plan"]
        result.update(target=plan["target"], units=len(plan["units"]), inputs=len(plan["inputs"]))
        if spec.get("automatic"):
            result["automatic"] = True
    if spec["kind"] != "argv":
        result.update(diagnosis(status, summary, item["paths"]))
    if summary and status == "passed":
        try:
            checks = json.loads(summary)
            if isinstance(checks, list) and all(c in CHECKS for c in checks):
                result["performed"] = checks
        except ValueError:
            pass
        summary = ""
    item["proposal_check"] = result
    if summary:
        result = dict(result, summary=summary[-600:])
        write_json(folder / "check-result.json", result)
    return result
