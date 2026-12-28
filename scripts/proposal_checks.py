"""Run an optional host-selected check in a fresh, offline copy of a proposal."""

import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import patches
import sandbox
from common import digest, dump, folder_for, read_json, write_json

# A projection often contains nested tests without their package marker files.
UNITTEST = """\
import importlib.util
import pathlib
import sys
import unittest

root = pathlib.Path.cwd()
suite = unittest.TestSuite()
for index, file in enumerate(sorted(root.rglob('test*.py'))):
    parent = file.parent
    while parent != root and (parent / '__init__.py').is_file():
        parent = parent.parent
    sys.path[:0] = [str(parent), str(file.parent)]
    name = '.'.join(file.relative_to(parent).with_suffix('').parts)
    if parent == file.parent:
        name = f'proposal_test_{index}'
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    suite.addTests(unittest.TestLoader().loadTestsFromModule(module))
if not suite.countTestCases():
    sys.exit('No unittest cases found in the projection')
sys.exit(not unittest.TextTestRunner().run(suite).wasSuccessful())
"""


def specification(args, previous):
    if args.check:
        spec = dict(kind=args.check, argv=["/usr/bin/python3", "-B", "-c", UNITTEST])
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
    elif args.check_timeout is not None:
        raise ValueError("--check-timeout requires a proposal check")
    else:
        return None
    if args.check_timeout is not None and args.check_timeout <= 0:
        raise ValueError("Expected positive --check-timeout")
    spec["timeout"] = args.check_timeout or spec.get("timeout", 60)
    return spec


def run_check(folder, meta, spec, expected):
    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryFile() as output:
        copy = Path(d) / "candidate"
        shutil.copytree(folder / "work", copy)
        if patches.snapshot_digest(patches.tree(copy)) != expected:
            raise ValueError("Candidate changed while preparing the check")
        cmd = sandbox.environment("/usr/bin/python3", copy, meta["readonly"], network=False)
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
            return "passed", ""
        output.seek(max(0, output.tell() - 2048))
        tail = output.read().decode("utf-8", errors="replace").strip()
        status = "unavailable" if tail.startswith("bwrap:") else "failed"
        return status, tail[-600:] or f"Exit {process.returncode}"


def check(folder, item, spec):
    if not spec:
        return None
    write_json(folder / "check.json", spec)
    item["check_digest"] = digest(dump(spec).encode())
    started = time.monotonic()
    status, summary = "skipped", ""
    if patches.applicable(item):
        try:
            _, meta, _ = patches.verified(item)
            status, summary = run_check(folder, meta, spec, item["candidate_digest"])
        except subprocess.TimeoutExpired:
            status, summary = "timeout", f"Check exceeded {spec['timeout']} seconds"
        except (OSError, ValueError) as error:
            status, summary = "unavailable", str(error)[-600:]
    result = dict(
        kind=spec["kind"], status=status, duration_ms=round((time.monotonic() - started) * 1000)
    )
    item["proposal_check"] = result
    if summary:
        result = dict(result, summary=summary)
        write_json(folder / "check-result.json", result)
    return result
