"""Run an optional host-selected check in a fresh, offline copy of a proposal."""

import copy
import json
import re
import shutil
import subprocess
import sysconfig
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

import check_evidence
import coordination
import host_c
import patches
import sandbox
from common import (digest, dump, folder_for, history, lookup, payload_lock, project_lock,
                    read_json, record, write_json)

CHECKS = ("auto", "none", "deferred", "python-unittest", "python-syntax", "c-syntax", "c-test", "markdown")
RUNNER = Path(__file__).with_name("check_runner.py")
PACKAGE_ROOT = "/opt/check-packages"


def package_paths(names, *, companions=False):
    """Select package directories and their same-name native wheel libraries."""
    roots = {Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib")}
    selected = {}
    for name in sorted(set(names)):
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.libs)?", name):
            raise ValueError(f"Expected an installed Python package directory: {name}")
        matches = [root / name for root in roots if (root / name).is_dir()]
        if len(matches) != 1:
            raise ValueError(f"Missing or ambiguous check package: {name}")
        path = matches[0]
        if path.resolve() != path or not (name.endswith(".libs") or (path / "__init__.py").is_file()):
            raise ValueError(f"Invalid check package directory: {name}")
        selected[name] = path
        if companions and not name.endswith(".libs"):
            sibling = path.with_name(name + ".libs")
            if sibling.is_symlink():
                raise ValueError(f"Invalid check package directory: {sibling.name}")
            if sibling.is_dir():
                selected[sibling.name] = sibling
    return selected


def package_mounts(names):
    mounts = []
    for name, path in package_paths(names).items():
        mounts.extend(["--ro-bind", str(path), f"{PACKAGE_ROOT}/{name}"])
    if mounts:
        mounts.extend(["--setenv", "PYTHONPATH", PACKAGE_ROOT, "--setenv", "PYTHONDONTWRITEBYTECODE", "1"])
    return mounts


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
        payload = dict(units=plan["units"], link=plan["link"], ubsan=spec.get("ubsan", False))
        return dict(spec, builtin=True, argv=["/usr/bin/python3", "-I", "-B", "-c",
                                            RUNNER.read_text(), mode, dump(payload)])
    tests = check_evidence.test_paths(item["kind"], item["paths"])
    extensions = {
        "auto": {".py", ".md", ".c"} if tests else {".py", ".md"},
        "python-unittest": {".py"}, "python-syntax": {".py"},
        "c-test": {".c"}, "c-syntax": {".c"}, "markdown": {".md"},
    }
    names = [p for p in item["paths"] if Path(p).suffix.lower() in extensions[mode]
             and p not in spec.get("sources", ()) and (folder / "work" / p).is_file()]
    if mode == "auto" and not names:
        return None
    if mode == "auto" and tests:
        mode = "auto-tests"
    payload = dict(files=names, sources=spec.get("sources", []), ubsan=spec.get("ubsan", False),
                   library=spec.get("library"), includes=spec.get("includes", []),
                   links=spec.get("links", []), tests=spec.get("tests", {}))
    return dict(spec, builtin=True, argv=["/usr/bin/python3", "-I", "-B", "-c",
                                        RUNNER.read_text(), mode, dump(payload)])


def unittest_targets(values):
    targets = {}
    for value in values:
        name, sep, case = value.partition(":")
        path = patches.path_name(name)
        if not path.endswith(".py") or (sep and not re.fullmatch(r"[^\W\d]\w*(?:\.[^\W\d]\w*)?", case)):
            raise ValueError("Expected --check-test FILE.py[:Class[.method]]")
        names = targets.setdefault(path, [])
        if case not in names:
            names.append(case)
        if len(names) > 1 and "" in names:
            raise ValueError("Select a whole test module or individual cases within it")
    return targets


def test_options(args, spec):
    if args.check_test:
        spec["tests"] = unittest_targets(args.check_test)
    if args.check_library is not None:
        name = args.check_library
        if (not re.fullmatch(r"[A-Z][A-Z0-9_]*_(?:LIB|LIBRARY|SO)(?:_PATH)?", name)
                or name.startswith(("LD_", "DYLD_", "PYTHON"))):
            raise ValueError("Expected a project variable such as PROJECT_HOST_LIB")
        spec["library"] = name
    if spec.get("tests") or spec.get("library"):
        if spec["kind"] not in ("auto", "python-unittest"):
            raise ValueError("Use --check python-unittest for named tests and shared libraries")
        spec["kind"] = "python-unittest"
    if args.check_include:
        spec["includes"] = list(dict.fromkeys(map(patches.path_name, args.check_include)))
    if args.check_link:
        if any(not re.fullmatch(r"(?:[A-Za-z0-9_][\w.+-]*|:lib[\w.+-]+\.so(?:\.\d+)*)", name, re.ASCII)
               for name in args.check_link):
            raise ValueError("Expected a library name such as m or :libexample.so.1")
        spec["links"] = list(dict.fromkeys(args.check_link))
    if args.check_source:
        spec["sources"] = list(dict.fromkeys(map(patches.path_name, args.check_source)))
        if any(not name.endswith(".c") for name in spec["sources"]):
            raise ValueError("--check-source expects a project C source file")
    if spec.get("library"):
        if not spec.get("sources"):
            raise ValueError("--check-library requires at least one --check-source")
    elif spec.get("sources") or spec.get("includes") or spec.get("links"):
        if spec["kind"] not in ("auto", "c-test"):
            raise ValueError("Select a standalone C test or --check-library")
        spec["kind"] = "c-test"
    if args.check_ubsan:
        if spec["kind"] not in ("auto", "ninja", "c-test") and not spec.get("library"):
            raise ValueError("--check-ubsan requires a C test, Ninja target or shared library")
        spec["ubsan"] = True


def specification(args, previous):
    defer = getattr(args, "defer_check", False)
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
        if spec.get("recipe"):
            defer = args.command != "recheck"
            spec = spec["recipe"]
    else:
        spec = dict(kind="auto")
    if args.check_timeout is not None and args.check_timeout <= 0:
        raise ValueError("Expected positive --check-timeout")
    if args.check_package:
        if any(not re.fullmatch(r"[A-Za-z_]\w*(?:\.libs)?", name) for name in args.check_package):
            raise ValueError("Expected a Python package directory name")
        spec["packages"] = sorted(set(args.check_package))
    if args.check_context:
        spec["contexts"] = sorted(set(map(patches.path_name, args.check_context)))
    if args.command == "recheck" and spec["kind"] == "deferred" and not args.check:
        spec["kind"] = "auto"
    if args.check_asset:
        spec["assets"] = sorted(set(map(patches.path_name, args.check_asset)))
    test_options(args, spec)
    if spec["kind"] in ("none", "deferred"):
        if defer or args.command == "recheck":
            raise ValueError("Select --check auto or an explicit offline recipe for recheck")
        if spec.get("packages") or spec.get("contexts") or spec.get("assets"):
            raise ValueError("Use --defer-check with a recipe to resolve inputs at recheck")
    spec["timeout"] = args.check_timeout or spec.get("timeout", 60)
    if defer:
        return dict(kind="deferred", recipe=spec)
    if spec.get("packages"):
        spec["packages"] = sorted(package_paths(spec["packages"], companions=True))
    return spec


def shared_contracts(root, offline, assets, scopes, contexts):
    """An explicit contract inside a larger offline tree already has its own fingerprint."""
    reused = set()
    for path in offline:
        if any(coordination.overlaps(path, s) for s in scopes):
            raise ValueError("Check-only inputs must be separate from editable scope")
        for name in contexts:
            if not coordination.overlaps(path, name):
                continue
            if path in assets or not name.startswith(path + "/") or not (root / name).is_file():
                raise ValueError("Only a read-only file inside a check directory can be reused")
            reused.add(name)
    return sorted(reused)


def check_inputs(root, spec, scopes, contexts, kind=None):
    """Reserve only dependencies outside the model projection for a target check."""
    if "recipe" in spec:
        # Validate the plan's boundaries now without probing future dependencies.
        plan = spec["recipe"]
        if plan["kind"] == "ninja":
            host_c.parse_selector(plan["selector"])
        assets = plan.get("assets", [])
        paths = list(plan.get("contexts", [])) + assets
        paths.extend(name for name in plan.get("includes", []) if not patches.covered(name, scopes + contexts))
        shared_contracts(root, paths, assets, scopes, contexts)
        if set(assets).intersection([*plan.get("tests", {}), *plan.get("sources", [])]):
            raise ValueError("A binary asset cannot supply a test or C source")
        return []
    offline = list(spec.get("contexts", []))
    offline.extend(spec.get("assets", []))
    for name in spec.get("includes", ()):
        if not (root / name).is_dir():
            raise ValueError("Expected a project header directory for --check-include")
        if not patches.covered(name, scopes + contexts + offline):
            offline.append(name)
    reused = shared_contracts(root, offline, spec.get("assets", ()), scopes, contexts)
    spec.pop("reused", None)
    if reused:
        spec["reused"] = reused
    for path in [*spec.get("sources", []), *spec.get("tests", {})]:
        if path in spec.get("assets", []) or (root / path).is_dir() or (
                not patches.covered(path, scopes) and not (root / path).is_file()):
            raise ValueError(f"Expected a regular check source or test file: {path}")
        if not patches.covered(path, scopes + contexts + offline):
            offline.append(path)
    discovered = None
    if (spec["kind"] == "auto" and not offline and len(scopes) == 1
            and scopes[0].endswith(".c") and check_evidence.test_paths(kind, scopes)):
        try:
            discovered = host_c.discover(root, scopes[0])
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # Missing, stale or unsupported metadata leaves the built-in check in place.
        if discovered:
            spec.update(discovered)
    if spec["kind"] in ("auto", "c-test") and (spec.get("sources") or spec.get("ubsan")):
        if not any((p.endswith(".c") and p not in spec.get("sources", ())) or (root / p).is_dir()
                   for p in scopes):
            raise ValueError("Select a standalone C test in scope or use a Ninja target")
        spec["kind"] = "c-test"
    if spec["kind"] == "ninja":
        plan = discovered["plan"] if discovered else host_c.plan(root, spec["selector"])
        if "plan" in spec and plan != spec["plan"]:
            raise ValueError("Ninja recipe changed. Select the intended target again")
        if not any(patches.covered(path, scopes) for path in plan["inputs"]):
            raise ValueError("Select a Ninja target that uses the assigned scope")
        spec["plan"] = plan
        offline.extend(path for path in plan["inputs"]
                       if not patches.covered(path, scopes + contexts + offline))
    return sorted(set(offline))


@dataclass(frozen=True)
class OfflineInputs:
    base: Path
    snapshot: dict

    @property
    def digest(self):
        return patches.snapshot_digest(self.snapshot)


def capture_inputs(root, folder, spec, offline, held):
    """Retain only fingerprints for stale-input checks. Never cache asset bytes."""
    if not offline:
        return None
    trial = Path(held.enter_context(tempfile.TemporaryDirectory()))
    try:
        snapshot = patches.capture(root, trial, [], offline, assets=spec.get("assets", ()),
                                   reused=spec.get("reused", ()))
    except patches.NonTextFile as error:
        raise ValueError(f"{error}. For a tracked binary fixture, use --check-asset FILE") from None
    write_json(folder / "check-inputs" / "before.json", snapshot)
    return OfflineInputs(trial / "base", snapshot)


def preview(spec, offline, projection=None):
    """Show requested inputs and inferred dependencies before running user code."""
    projection = dict(projection or {})
    if spec["kind"] == "ninja" and "plan" in spec:
        plan = spec["plan"]
        projection["offline_target"] = dict(name=plan["target"], units=len(plan["units"]),
                                            inputs=len(plan["inputs"]), selector=spec["selector"],
                                            automatic=spec.get("automatic", False))
    elif spec["kind"] == "ninja":
        projection["offline_target"] = dict(selector=spec["selector"])
    if spec.get("recipe"):
        projection["recheck_plan"] = preview(spec["recipe"], spec["recipe"].get("contexts", []))
    return dict(check=spec["kind"], check_contexts=offline, projection=projection,
                reused_contexts=spec.get("reused", []),
                check_library=spec.get("library"), check_tests=spec.get("tests", {}),
                check_includes=spec.get("includes", []), check_links=spec.get("links", []),
                check_assets=spec.get("assets", []), check_sources=spec.get("sources", []),
                check_ubsan=spec.get("ubsan", False), check_packages=spec.get("packages", []))


def recheck_all(root, args):
    """Process independent proposals in order. One unavailable dependency need not hide the rest."""
    if len(set(args.id)) != len(args.id):
        raise ValueError("Duplicate run ID")
    if args.dry_run and args.record:
        raise ValueError("A recheck preview has no result to record")
    rows = []
    for key in args.id:
        single = copy.copy(args)
        single.id = key
        try:
            row = recheck(root, single)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            if len(args.id) == 1:
                raise
            row = dict(id=key, error=str(exc), **getattr(exc, "details", {}))
        if len(args.id) == 1:
            return row
        rows.append(row)
    issues = [r["id"] for r in rows if r.get("error") or r.get("recheck_failed") or r.get("apply_blocked")]
    review = [r["id"] for r in rows if r["id"] in issues or r.get("runtime_unconfirmed")]
    return dict(runs=rows, issues=issues, checks_to_review=review, dry_run=args.dry_run)


def recheck(root, args):
    """Keep the original check and approval independent from a later offline observation."""
    with ExitStack() as held:
        trial = Path(held.enter_context(tempfile.TemporaryDirectory()))
        with project_lock(root, readonly=True):
            item = lookup(root, args.id, history(readonly=True))
            draft = patches.resumable(item)
            if item.get("applied") or not (patches.applicable(item) or draft):
                raise ValueError("Expected an unapplied clean proposal or verified turn-limit draft")
            save = not (args.readonly or args.dry_run) and (args.record or item.get("check_mode") == "deferred")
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
            extra = capture_inputs(root, trial, spec, offline, held)
        outcome = dict(id=args.id, recorded=save, draft=draft)
        if args.dry_run:
            if selected(spec, folder, item) is None:
                raise ValueError("No matching check. Supply an explicit recipe")
            outcome.update(dry_run=True, **preview(spec, offline))
        else:
            shutil.copytree(folder / "work", trial / "work")
            result = check(trial, item, spec, extra, draft=draft)
            if not result:
                raise ValueError("No matching check. Supply an explicit recipe")
            patches.check_originals(root, meta, item["paths"])
            if extra:
                patches.check_originals(root, extra.snapshot, [])
            outcome.update(proposal_check=result, **check_evidence.feedback(item, result),
                           recheck_failed=result["status"] != "passed")
        if item.get("check_contexts"):
            try:
                patches.check_inputs(root, folder, meta, item)
            except (OSError, ValueError) as error:
                outcome["apply_blocked"] = str(error)
        if save:
            result = outcome["proposal_check"]
            observation = {k: result[k] for k in ("kind", "status", "duration_ms", "cause", "performed",
                                                  "ubsan", "hint", "location", "skipped_tests",
                                                  "passed_tests", "target_passed", "target_skipped", "native")
                           if k in result}
            if "apply_blocked" in outcome:
                observation["apply_blocked"] = True
            if extra and result["status"] == "passed":
                write_json(folder / "recheck-inputs.json", extra.snapshot)
                observation["inputs_digest"] = extra.digest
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
            assets = extra.snapshot.get("assets", ())
            if patches.tree(extra.base, assets=assets) != extra.snapshot["files"]:
                raise ValueError("Offline check inputs changed")
            shutil.copytree(extra.base, copy, dirs_exist_ok=True)
            if patches.tree(copy, assets=assets) != {**candidate, **extra.snapshot["files"]}:
                raise ValueError("Offline check inputs changed while copying")
            readonly.extend(extra.snapshot["readonly"])
        cmd = sandbox.environment("/usr/bin/python3", copy, readonly, network=False)
        cmd[-1:-1] = package_mounts(spec.get("packages", []))
        try:
            process = subprocess.run(
                cmd + spec["argv"],
                cwd=copy,
                timeout=spec["timeout"],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            output.seek(max(0, output.tell() - 2048))
            tail = output.read().decode("utf8", errors="replace")
            return "timeout", tail if spec.get("builtin") else ""
        if not process.returncode:
            if spec.get("builtin"):
                output.seek(max(0, output.tell() - 1024))
                lines = output.read().decode("utf8", errors="replace").splitlines()
                if not lines or not lines[-1].startswith("proposal-check "):
                    return "failed", "The proposal check exited before reporting its result"
                return "passed", lines[-1].removeprefix("proposal-check ")
            return "passed", ""
        output.seek(max(0, output.tell() - 2048))
        tail = output.read().decode("utf-8", errors="replace").strip()
        unavailable = tail.startswith("bwrap:") or (spec.get("builtin") and (
            "ModuleNotFoundError:" in tail or "No such file or directory" in tail
            or "ImportError: cannot import name" in tail or "undefined reference to" in tail
        ))
        status = "unavailable" if unavailable else "failed"
        return status, tail or f"Exit {process.returncode}"


def test_counts(report):
    if not isinstance(report, dict):
        return {}
    keys = ("passed_tests", "skipped_tests", "target_passed", "target_skipped")
    return {key: report[key] for key in keys if type(report.get(key)) is int
            and report[key] >= (1 if key == "skipped_tests" else 0)}


def diagnosis(status, text, paths):
    """Expose a fixed category and optional changed-file location, never arbitrary output."""
    if status == "timeout":
        result = dict(cause="timeout", hint="inspect_last_test_and_bound_loops")
        cases = re.findall(r"(?m)^proposal-case (.+)$", text)
        if cases:
            try:
                path, line = json.loads(cases[-1])
                if (isinstance(path, str) and path.startswith("/work/") and path[6:] in paths
                        and type(line) is int and 0 < line <= 9999999):
                    result["location"] = dict(path=path[6:], line=line)
            except (ValueError, TypeError):
                pass
        return result
    if status == "unavailable":
        if "fatal error:" in text and "No such file or directory" in text:
            return dict(cause="missing_header", hint="check_ninja_or_check_context")
        if "undefined reference to" in text:
            return dict(cause="missing_symbol", hint="check_ninja_or_check_source")
        if "ModuleNotFoundError:" in text or "ImportError:" in text:
            return dict(cause="missing_import", hint="check_context_or_check_package")
        if "FileNotFoundError:" in text:
            return dict(cause="missing_file", hint="check_context_or_check_asset")
        return dict(cause="environment")
    if status != "failed":
        return {}
    if text.endswith(("All unittest cases were skipped", "All targeted unittest cases were skipped")):
        result = dict(cause="skipped_tests", hint="check_test_prerequisites")
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-2].startswith("proposal-counts "):
            try:
                result.update(test_counts(json.loads(lines[-2].removeprefix("proposal-counts "))))
            except ValueError:
                pass
        return result
    if text.endswith("No unittest cases found in changed tests"):
        return dict(cause="empty_suite", hint="select_test_modules_or_check_argv")
    if text.endswith("Selected unittest case was not found"):
        return dict(cause="missing_test", hint="check_test_selector")
    runtime = re.search(r"/work/([^\n]+?):(\d{1,7}):\d+: runtime error:", text)
    if runtime:
        result = dict(cause="undefined_behavior", hint="review_index_bounds_and_lifetime")
        if runtime[1] in paths:
            result["location"] = dict(path=runtime[1], line=int(runtime[2]))
        return result
    # A caller or "included from" line can mention the candidate even when
    # the failure belongs to a separate test fixture. Use the actual error site.
    errors = re.findall(r"(?m)^(AssertionError|SyntaxError|IndentationError|IndexError|TypeError|"
                        r"ValueError|AttributeError|KeyError|NameError|OverflowError|RuntimeError)\b", text)
    if errors:
        cause = {"AssertionError": "assertion", "SyntaxError": "syntax",
                 "IndentationError": "syntax"}.get(errors[-1], "python_error")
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
        if "recipe" in spec:
            item["proposal_check"]["planned"] = spec["recipe"]["kind"]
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
    if spec.get("ubsan"):
        result["ubsan"] = True
    if spec.get("library"):
        result["native"] = True
    if status == "timeout":
        summary = f"Check exceeded {spec['timeout']} seconds"
    elif spec.get("assets") and status != "passed":
        # Even an assertion's message can contain a fixture's full contents.
        summary = ""
    if summary and status == "passed":
        try:
            report = json.loads(summary)
            if isinstance(report, dict):
                checks = report.get("performed")
                if isinstance(checks, list) and all(c in CHECKS for c in checks):
                    result["performed"] = checks
                result.update(test_counts(report))
        except ValueError:
            pass
        summary = ""
    item["proposal_check"] = result
    if summary:
        result = dict(result, summary=summary[-600:])
        write_json(folder / "check-result.json", result)
    return result
