"""Execute inside the offline proposal copy only. Inputs are projected relative paths."""

import ast
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote


class TestResult(unittest.TextTestResult):
    """Leave a short source marker for a timed-out test without printing its data."""

    passed = 0

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed += 1

    def startTest(self, test):
        super().startTest(test)
        method = getattr(test, getattr(test, "_testMethodName", ""), None)
        code = getattr(method, "__code__", None)
        if code:
            print("\nproposal-case " + json.dumps([code.co_filename, code.co_firstlineno]), flush=True)


def python_checks(files, mode):
    root = Path.cwd()
    suite = unittest.TestSuite()
    count = 0
    for index, file in enumerate(files):
        source = file.read_bytes()
        compile(source, str(file), "exec")
        imports = ast.walk(ast.parse(source, str(file)))
        unit = any(
            (isinstance(node, ast.ImportFrom) and node.module == "unittest")
            or (isinstance(node, ast.Import) and any(a.name == "unittest" for a in node.names))
            for node in imports
        )
        if mode != "python-unittest" and not (mode == "auto-tests" and unit):
            continue
        count += 1
        parent = file.parent
        while parent != root and (parent / "__init__.py").is_file():
            parent = parent.parent
        sys.path[:0] = [str(parent), str(file.parent), str(root)]
        name = ".".join(file.relative_to(parent).with_suffix("").parts)
        if parent == file.parent:
            name = f"proposal_test_{index}"
        spec = importlib.util.spec_from_file_location(name, file)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        suite.addTests(unittest.TestLoader().loadTestsFromModule(module))
    if count:
        if not suite.countTestCases():
            sys.exit("No unittest cases found in changed tests")
        result = unittest.TextTestRunner(resultclass=TestResult, failfast=True).run(suite)
        if not result.wasSuccessful():
            sys.exit(1)
        if not (result.passed or result.expectedFailures):
            sys.exit("All unittest cases were skipped")
        return "python-unittest", len(result.skipped)
    return "python-syntax", 0


def markdown_checks(files):
    for file in files:
        text = file.read_text(encoding="utf8")
        # Limit link checks to simple fragments in this file. A missing sibling may
        # simply be outside the projection. Ignore fenced examples.
        prose = re.sub(r"(?ms)^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[ \t]*$", "", text)
        headings = re.findall(r"(?m)^#{1,6}[ \t]+(.+?)\s*$", prose)
        anchors = {re.sub(r"[^\w -]", "", s.lower()).replace(" ", "-") for s in headings}
        anchors.update(re.findall(r'''(?:id|name)=["']([^"']+)["']''', prose))
        for anchor in re.findall(r"\]\(#([\w%-]+)\)", prose):
            name = unquote(anchor)
            if name not in anchors and not re.search(r"-\d+$", name):
                sys.exit(f"Check local heading link in {file}: #{name}")
        if file.name not in ("README.md", "README_ZH.md"):
            continue
        name = "README_ZH.md" if file.name == "README.md" else "README.md"
        twin = file.with_name(name)
        if not twin.is_file():
            continue
        first = text.partition("\n")[0]
        other = twin.read_text(encoding="utf8").partition("\n")[0]
        if f"({name})" in first or f"({file.name})" in other:
            if f"({name})" not in first or f"({file.name})" not in other:
                sys.exit(f"Check reciprocal language links in {file} and {twin}")


def include_paths():
    """Resolve quoted includes using only unambiguous suffixes in the isolated tree."""
    root = Path.cwd()
    headers = list(root.rglob("*.h"))
    sources = headers + list(root.rglob("*.c"))
    directories = set()
    for source in sources:
        text = source.read_text(encoding="utf8")
        for name in re.findall(r'(?m)^[ \t]*#[ \t]*include[ \t]*"([^"\n]+)"', text):
            parts = Path(name).parts
            if not parts or ".." in parts or Path(name).is_absolute():
                continue
            matches = [path for path in headers if path.parts[-len(parts):] == parts]
            if len(matches) == 1:
                directories.add(matches[0].parents[len(parts) - 1])
    return [arg for directory in sorted(directories) for arg in ("-iquote", str(directory))]


def c_check(file, includes, mode, sources, options):
    args = ["cc", "-std=c11", "-I.", "-Wall", "-Wextra", *options, *includes]
    source = file.read_text(encoding="utf8")
    standalone = re.search(r"\bint\s+main\s*\(\s*(?:void\s*)?\)", source)
    if mode == "c-test" or (mode == "auto-tests" and standalone):
        with tempfile.TemporaryDirectory() as directory:
            exe = directory + "/test"
            subprocess.run([*args, str(file), *sources, "-o", exe, "-lm"], check=True)
            subprocess.run([exe], check=True)
        return "c-test"
    subprocess.run([*args, "-fsyntax-only", str(file)], check=True)
    return "c-syntax"


def target_test(recipe, options):
    """Recompile every translation unit from the isolated candidate and fixtures."""
    with tempfile.TemporaryDirectory() as directory:
        objects = []
        for index, unit in enumerate(recipe["units"]):
            obj = f"{directory}/{index}.o"
            subprocess.run(["cc", *unit["flags"], *options, "-c", "/work/" + unit["source"], "-o", obj],
                           check=True)
            objects.append(obj)
        exe = directory + "/test"
        subprocess.run(["cc", *objects, *options, *recipe["link"], "-o", exe], check=True)
        subprocess.run([exe], check=True)


def main():
    mode, payload = sys.argv[1], json.loads(sys.argv[2])
    options = ["-fsanitize=undefined", "-fno-sanitize-recover=undefined"] if payload.get("ubsan") else []
    if mode == "ninja":
        target_test(payload, options)
        print('\nproposal-check {"performed":["c-test"]}')
        return
    paths = [Path.cwd() / name for name in payload["files"]]
    if mode == "python-unittest":
        paths = sorted(Path.cwd().rglob("test*.py"))
    if not paths:
        sys.exit("No matching files for this proposal check")
    if Path("/opt/check-packages").is_dir():
        sys.path.insert(0, "/opt/check-packages")
    completed = []
    skipped = 0
    sources = [p for p in paths if p.suffix == ".c"]
    if sources:
        includes = include_paths()
        helpers = [str(Path.cwd() / name) for name in payload.get("sources", ())]
        for file in sources:
            completed.append(c_check(file, includes, mode, helpers, options))
    docs = [p for p in paths if p.suffix.lower() == ".md"]
    if docs:
        markdown_checks(docs)
        completed.append("markdown")
    scripts = [p for p in paths if p.suffix == ".py"]
    if scripts:
        action, skipped = python_checks(scripts, mode)
        completed.append(action)
    if not completed:
        sys.exit("No checks performed")
    print("\nproposal-check " + json.dumps(dict(performed=sorted(set(completed)), skipped_tests=skipped)))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(f"{error.cmd[0]} exited with status {error.returncode}")
