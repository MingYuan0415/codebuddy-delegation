"""Paired, single-turn experiments. The independent judge never uses a model."""

import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from statistics import median

import model_schedule
import sandbox
from cases import cases
from common import (
    BENCH,
    DEFAULTS,
    DEEPSEEK,
    KIMI,
    canonical_model,
    config,
    ID,
    MODELS,
    digest,
    dump,
    git,
    lock,
    mkdir,
    read_json,
    write_json,
)
from metrics import codex_usage
from report import write_html

HERE = Path(__file__).resolve().parent
BASELINES = HERE.parent / "references" / "baselines"
DELEGATE = HERE / "delegate.py"
ORDER = ("S1", "M1", "L1", "S2", "M2", "L2", "S3", "M3", "L3")
COMMON = """Complete this self-contained coding exercise in the current directory.
Read TASK.md, preserve the specified interfaces and solve the task. Inspect only this
fixture. Use shell and local file editing only. No other projects, credentials, services,
skills, web, git operations, background jobs or subagents. Keep trial.py, TASK.md, public.py
and non-target files intact. Run python3 -B public.py, inspect the final changes and fix
defects. Finish with a brief one-sentence result. No need to print the solution.
"""
LEGACY_ARMS = {
    "A": "Implement it yourself. Do not invoke trial.py.",
    "B": """Use the provided isolated CodeBuddy handoff. Your role is to plan the approach, review
and test. Handoff is mandatory for this experiment. The local trial.py interface supplies the
full task and source to Kimi and invokes the installed skill. No other delegation commands.
1. Run python3 -B trial.py propose 'your short implementation guidance'. It may take a minute.
2. Review the returned patch. If needed run python3 -B trial.py correct 'specific issue' for
a revised delta (at most twice). For a trivial defect, apply first and fix locally.
3. If acceptable run python3 -B trial.py apply to approve and apply. Only then can you edit.
4. Run the public tests and correct remaining defects yourself. If dispatch failed, report it.
""",
}


ARMS = {
    "A": LEGACY_ARMS["A"],
    "B": """Use the mandatory isolated CodeBuddy handoff. It already supplies the task and sources.
Start with cat TASK.md && python3 -B trial.py propose 'Follow the spec'
Review every hunk against the task and check relevant interfaces. If needed, request up to
two revisions via python3 -B trial.py correct 'defect'. After review, approve and test with
python3 -B trial.py apply && python3 -B public.py
Only edit after applying, to fix defects. Report dispatch failures.
""",
}
POLICY = "positive-output"
STRICT = "strict"


def fixture(case):
    return {**case.initial(), "trial.py": (HERE / "bench_client.py").read_text()}


def freeze(legacy=False):
    material = {key: [fixture(case), case.hidden, case.scope] for key, case in cases().items()}
    return digest(dump([material, ORDER, COMMON, LEGACY_ARMS if legacy else ARMS]).encode())


def initialize(work, case):
    mkdir(work)
    for name, contents in fixture(case).items():
        (work / name).write_text(contents, encoding="utf8")
    git(work, "init", "-q")
    git(work, "add", ".")
    git(
        work,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
        "Initial exercise",
    )


def inspect(work, case):
    expected = fixture(case)
    outside = []
    changed = []
    for name in expected.keys() | {p.name for p in work.iterdir()}:
        path = work / name
        if name == ".git" and path.is_dir() and not path.is_symlink():
            continue
        if name == "__pycache__" and path.is_dir() and not path.is_symlink():
            continue
        # The Codex workspace sandbox creates transient, empty protection
        # mountpoints while a tool is running. Persistent contents still fail.
        if name in (".agents", ".aws", ".codex") and not path.is_symlink():
            try:
                if not path.exists() or (path.is_dir() and not any(path.iterdir())):
                    continue
            except FileNotFoundError:
                continue
        if path.is_symlink() or (path.exists() and not path.is_file()):
            outside.append(name)
            continue
        if name in (".request.json", ".request.tmp", ".response.json"):
            continue
        if path.exists() and name in expected and path.read_bytes() == expected[name].encode():
            continue
        (changed if name in case.scope else outside).append(name)
    return sorted(changed), sorted(outside)


def judge(work, case):
    """Test only the fixture files inside a fresh, networkless disposable sandbox."""
    results = {}
    for kind, code in (("public", case.files["public.py"]), ("hidden", case.hidden)):
        with tempfile.TemporaryDirectory() as d:
            copy = Path(d)
            for name in set(case.files) | set(case.scope):
                src = work / name
                if src.is_file() and not src.is_symlink():
                    shutil.copyfile(src, copy / name)
            cmd = sandbox.environment("/usr/bin/python3", copy, network=False)
            cmd += ["/usr/bin/python3", "-B", "-"]
            try:
                p = subprocess.run(
                    cmd, input=code, cwd=copy, text=True, capture_output=True, timeout=30
                )
                results[kind] = p.returncode == 0
                if p.returncode:
                    # Store error classes only. Keep the private assertions out of both arms.
                    tail = p.stderr.strip().splitlines()[-1:] or ["failed"]
                    results[kind + "_error"] = tail[0].split(":")[0][:64]
            except subprocess.TimeoutExpired:
                results[kind] = False
                results[kind + "_error"] = "timeout"
    return results


def offline():
    CHECK = "import subprocess,tempfile\nwith tempfile.TemporaryDirectory() as d:\n"
    CHECK += "    subprocess.run(['cc','-x','c','-','-o',d+'/ok'],input='int main(void){return 0;}',text=True,check=True)\n"
    CHECK += "    subprocess.run([d+'/ok'],check=True)\n"
    fixtures = cases()
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        cmd = sandbox.environment("/usr/bin/python3", tmp, network=False)
        subprocess.run(
            cmd + ["/usr/bin/python3", "-B", "-"],
            cwd=tmp,
            input=CHECK,
            text=True,
            check=True,
            capture_output=True,
            timeout=20,
        )
        for key in ORDER:
            case = fixtures[key]
            for name, text in case.initial().items():
                if name.endswith(".py"):
                    compile(text, name, "exec")
            compile(case.hidden, key, "exec")
            work = tmp / key
            initialize(work, case)
            if inspect(work, case) != ([], []):
                raise ValueError(f"Nonreproducible fixture {key}")
            pre = judge(work, case)
            if pre["public"] or pre["hidden"]:
                raise ValueError(f"Seed must fail both checks for {key}")
    return dict(cases=list(ORDER), executions=18, fingerprint=freeze(), dry_run=True)


def run_delegate(work, env, *args, brief="", raw=False):
    p = subprocess.run(
        [sys.executable, "-B", str(DELEGATE), *args],
        cwd=work,
        env=env,
        input=brief,
        capture_output=True,
        text=True,
        timeout=625,
    )
    if p.returncode:
        try:
            result = json.loads(p.stdout or p.stderr)
        except ValueError:
            result = {}
        raise ValueError(
            str(result.get("issues") or result.get("error") or "Skill command failed")[:400]
        )
    return p.stdout if raw else json.loads(p.stdout)


class Handoff:
    """A fixed, finite protocol. The host chooses the model, files and commands."""

    def __init__(self, work, case, key, arm, instance, model):
        self.model = model
        self.work, self.case, self.key, self.arm = work, case, key, arm
        self.instance = instance
        self.env = dict(os.environ, CBD_INSTANCE=str(instance))
        self.env.pop("CODEX_THREAD_ID", None)
        self.latest = None
        self.attempts = 0
        self.review_bytes = 0
        self.operations = Counter()
        self.applied = {}
        self.errors = []
        write_json(
            instance / "config.json",
            {**DEFAULTS, "login_source": config().get("login_source", "dedicated"),
             "projects": [str(work)] if arm == "B" else []},
        )

    def command(self, *args, **kwargs):
        return run_delegate(self.work, self.env, *args, **kwargs)

    def exchange(self, action, note):
        if self.arm != "B" or self.applied or self.errors:
            raise ValueError("Invalid trial phase")
        if inspect(self.work, self.case) != ([], []):
            raise ValueError("Fixture changed before approval")
        if action == "apply" and self.latest:
            self.command("apply", self.latest, "--reviewed")
            self.applied = self.signatures()
            return "Applied."
        if not isinstance(note, str) or not note.strip() or len(note) > 1200:
            raise ValueError("Expected concise guidance")
        if action == "propose" and self.attempts == 0:
            args = ["run", "--task", self.key, "--model", self.model]
            for name in self.case.scope:
                args += ["--scope", name]
            for name in self.case.initial():
                if name not in self.case.scope:
                    args += ["--context", name]
        elif action == "correct" and self.latest and self.attempts < 3:
            self.command("review", self.latest, "--review", "rework", "--verification", "skipped")
            args = ["run", "--retry", self.latest, "--model", self.model]
        else:
            raise ValueError("Invalid trial action")
        self.attempts += 1
        message = self.command(*args, "--compact", brief="Read TASK.md. " + note, raw=True)
        header, sep, patch = message.partition("\n")
        result = json.loads(header)
        if (
            not sep
            or not patch.endswith("-- end review\n")
            or canonical_model([result["model"]]) != self.model
        ):
            raise ValueError("Missing review diff or incorrect model")
        self.latest = result["id"]
        self.review_bytes += len(message.encode())
        return message

    def service(self):
        request = self.work / ".request.json"
        if not request.exists():
            return
        if request.is_symlink() or not request.is_file() or request.stat().st_size > 10000:
            raise ValueError("Invalid request file")
        try:
            body = read_json(request)
            message = self.exchange(body["action"], body["note"])
            reply = dict(message=message, failed=False)
        except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError) as e:
            self.errors.append(str(e))
            reply = dict(message=str(e), failed=True)
        request.unlink()
        write_json(self.work / ".response.json", reply)

    def signatures(self):
        return {
            name: digest((self.work / name).read_bytes())
            for name in self.case.scope
            if (self.work / name).is_file() and not (self.work / name).is_symlink()
        }

    def finish(self, success):
        if self.arm != "B":
            return None
        if self.latest and self.applied:
            fix = self.signatures() != self.applied
            self.command(
                "review",
                self.latest,
                "--review",
                "passed" if success else "failed",
                "--verification",
                "passed" if success else "failed",
                *(["--codex-fix"] if fix else []),
            )
        elif self.latest:
            self.command("review", self.latest, "--review", "failed", "--verification", "skipped")
        return self.command("stats", "--tasks")


def cli_model(override):
    if override:
        return override
    file = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    if file.exists():
        for line in file.read_text(encoding="utf8").splitlines():
            if line.lstrip().startswith("["):
                break
            found = re.fullmatch(r"""\s*model\s*=\s*["']([^'"]+)["']\s*(?:#.*)?""", line)
            if found:
                return found[1]
    raise ValueError("Set --codex-model to pin the Codex model for both arms")


def codex_events(file, operations=None):
    events, threads = [], []
    invalid = False
    for line in file:
        try:
            event = json.loads(line)
        except ValueError:
            invalid = True
            continue
        if event.get("type") == "item.completed" and operations is not None:
            item = event.get("item") or {}
            if item.get("type") in ("command_execution", "file_change"):
                operations[item["type"]] += 1
        if event.get("type") == "thread.started":
            threads.append(event.get("thread_id"))
        if event.get("type") == "turn.failed":
            invalid = True
        if event.get("type") == "turn.completed":
            events.append(codex_usage(event.get("usage")))
    if invalid or len(events) != 1 or len(threads) != 1 or not threads[0]:
        return None, None
    return threads[0], events[0]


def run_codex(handoff, model, effort, timeout):
    # The restricted Codex shell can post one fixed-scope proposal, two
    # corrections and an approval. Only the controller runs CodeBuddy.
    cmd = [
        "codex",
        "exec",
        "--json",
        "--ephemeral",
        "--no-read-memories",
        "--no-subagents",
        "--web-search",
        "disabled",
        "--sandbox",
        "workspace-write",
        "--model",
        model,
        "--effort",
        effort,
        "-C",
        str(handoff.work),
        "-",
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("CODEX_THREAD_ID", "CODEX_TURN_ID", "CODEX_SESSION_ID", "CBD_INSTANCE")
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with tempfile.TemporaryFile() as events, tempfile.TemporaryFile() as errors:
        with subprocess.Popen(
            cmd,
            cwd=handoff.work,
            env=env,
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=events,
            stderr=errors,
        ) as proc:
            try:
                start = time.monotonic()
                proc.stdin.write((COMMON + ARMS[handoff.arm]).encode())
                proc.stdin.close()
                while proc.poll() is None:
                    if time.monotonic() - start > timeout:
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    handoff.service()
                    time.sleep(0.25)
            finally:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
            events.seek(0)
            thread, usage = codex_events(events, handoff.operations)
            return proc.returncode, thread, usage


def execute(key, arm, manifest, folder):
    case = cases()[key]
    result = dict(
        case=key,
        arm=arm,
        model=manifest["model"],
        effort=manifest["effort"],
        fixture=digest(dump(fixture(case)).encode()),
        issues=[],
        quota=None,
    )
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="cbd-bench-") as d:
        work = Path(d) / "exercise"
        initialize(work, case)
        handoff = Handoff(work, case, key, arm, folder / "instance", manifest["codebuddy"])
        try:
            rc, thread, usage = run_codex(
                handoff, manifest["model"], manifest["effort"], manifest["timeout"]
            )
            result.update(exit_code=rc, thread=thread, codex=usage)
            if rc or not usage:
                result["issues"].append("Codex CLI failure or missing usage")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result["issues"].append(type(exc).__name__)
        changed, outside = inspect(work, case)
        result.update(
            changed=changed,
            outside=outside,
            operations=dict(handoff.operations),
            review_bytes=handoff.review_bytes,
        )
        if (
            outside
            or not changed
            or git(work, "diff", "--cached", "--name-only")
            or git(work, "rev-list", "--count", "HEAD").strip() != "1"
        ):
            result["issues"].append("Scope, index or empty edit")
        if arm == "B" and not handoff.applied:
            result["issues"].append("No approved CodeBuddy patch")
        result["issues"].extend(handoff.errors)
        result["checks"] = judge(work, case)
        if not all(result["checks"][k] for k in ("public", "hidden")):
            result["issues"].append("Acceptance failed")
        stats = handoff.finish(not result["issues"])
        if stats is not None:
            result["codebuddy"] = stats
            if stats["unverified"] or stats["attempt_usage_missing"] or stats["flagged"]:
                result["issues"].append("Incomplete or flagged CodeBuddy evidence")
        # Only the synthetic solution, machine counters and check results persist.
        mkdir(folder / "solution")
        for name in changed:
            path = work / name
            if path.is_file() and not path.is_symlink():
                shutil.copyfile(path, folder / "solution" / name)
    result["duration_ms"] = round((time.monotonic() - start) * 1000)
    return result


def schedule():
    return [
        (key, arm) for index, key in enumerate(ORDER) for arm in ("AB" if index % 2 == 0 else "BA")
    ]


def delivery_passed(row):
    checks = row.get("checks") or {}
    return (
        not row.get("issues")
        and not row.get("outside")
        and checks.get("public") is True
        and checks.get("hidden") is True
    )


def measured(row):
    counts = row.get("codex")
    return bool(counts and codex_usage(counts) == counts)


def aggregate(rows, policy=POLICY):
    if policy not in (POLICY, STRICT):
        raise ValueError("Unknown comparison policy")
    pairs, groups = {}, {}
    totals = {}
    for arm in "AB":
        subset = [v for (case, a), v in rows.items() if a == arm]
        counts = Counter()
        for row in subset:
            if measured(row):
                counts.update(row["codex"])
        totals[arm] = dict(
            executions=len(subset),
            codex=dict(counts),
            missing=sum(not measured(row) for row in subset),
            duration_ms=sum(row["duration_ms"] for row in subset),
            accepted=sum(delivery_passed(row) for row in subset),
        )
    for key in ORDER:
        a, b = rows.get((key, "A")), rows.get((key, "B"))
        if not a or not b:
            continue
        x, y = a.get("codex"), b.get("codex")
        ok = bool(
            measured(a)
            and measured(b)
            and x["output_tokens"]
            and x["uncached_input"]
            and a["fixture"] == b["fixture"]
            and a["model"] == b["model"]
            and a["effort"] == b["effort"]
            and a.get("thread")
            and b.get("thread")
            and a["thread"] != b["thread"]
        )
        eligible = ok and delivery_passed(a) and delivery_passed(b)
        pairs[key] = dict(
            valid=eligible,
            a_pass=delivery_passed(a),
            b_pass=delivery_passed(b),
            output_saving_pct=(x["output_tokens"] - y["output_tokens"]) * 100 / x["output_tokens"]
            if ok
            else None,
            extra_uncached_input_pct=(y["uncached_input"] - x["uncached_input"])
            * 100
            / x["uncached_input"]
            if ok
            else None,
        )
    for group in "SML":
        group_rows = [v for k, v in pairs.items() if k.startswith(group)]
        count = sum(v["valid"] for v in group_rows)
        if len(group_rows) < 3 or count < 3:
            reason = "insufficient"
            if any(
                row.get("outside")
                or "Acceptance failed" in row.get("issues", [])
                or any(
                    (row.get("checks") or {}).get(check) is False for check in ("public", "hidden")
                )
                for (key, arm), row in rows.items()
                if key.startswith(group)
            ):
                reason = "quality_failed"
            groups[group] = dict(valid_pairs=count, decision=reason)
            continue
        summary = {}
        for metric in ("output_saving_pct", "extra_uncached_input_pct"):
            values = [p[metric] for p in group_rows]
            summary[metric] = dict(median=median(values), min=min(values), max=max(values))
        saving = summary["output_saving_pct"]["median"]
        high_input = summary["extra_uncached_input_pct"]["median"] > 15
        strict = saving >= 20 and not high_input
        worth = strict if policy == STRICT else saving > 0
        output = {
            arm: sum(rows[(k, arm)]["codex"]["output_tokens"] for k in ORDER if k.startswith(group))
            for arm in "AB"
        }
        groups[group] = dict(
            valid_pairs=3,
            decision="candidate" if worth else "local",
            strict_pass=strict,
            input_warning=high_input,
            total_output_saving_pct=(output["A"] - output["B"]) * 100 / output["A"],
            **summary,
        )
    kimi = Counter()
    for r in rows.values():
        info = r.get("codebuddy") or {}
        kimi.update(info.get("usage", {}))
        kimi.update(
            {
                k: info.get(k) or 0
                for k in (
                    "attempts",
                    "retries",
                    "model_requests",
                    "duration_ms",
                    "attempt_usage_missing",
                )
            }
        )
        kimi["codex_fixes"] += info.get("tasks", {}).get("codex_fixes", 0)
    if "input_tokens" in kimi and "cache_read_input_tokens" in kimi:
        kimi["uncached_input"] = kimi["input_tokens"] - kimi["cache_read_input_tokens"]
    return dict(
        policy=policy, totals=totals, codebuddy=dict(kimi), pairs=pairs, groups=groups, quota=None
    )


def recheck(folder, manifest):
    """Re-run the frozen acceptance suite on each saved solution and first draft."""
    if manifest["fingerprint"] not in (freeze(), freeze(legacy=True)):
        raise ValueError("These fixtures have changed. Use the original judge")
    import patches

    checks = {}
    for key, arm in schedule():
        slot = folder / (key + arm)
        if not (slot / "record.json").is_file():
            continue
        record = read_json(slot / "record.json")
        case = cases()[key]
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            for name, content in case.files.items():
                (tree / name).write_text(content)
            for name in case.scope:
                source = slot / "solution" / name
                if source.is_file() and not source.is_symlink():
                    shutil.copyfile(source, tree / name)
                elif name in record["changed"]:
                    (tree / name).unlink(missing_ok=True)
            result = dict(delivery=judge(tree, case))
        details = (record.get("codebuddy") or {}).get("tasks", {}).get("details", [])
        if arm == "B" and details and ID.fullmatch(details[0]["id"]):
            rid = details[0]["id"]
            first = slot / "instance" / "cache" / "runs" / rid / "work"
            ledger = slot / "instance" / "state" / "usage.jsonl"
            if first.is_dir() and ledger.is_file():
                items = [json.loads(line) for line in ledger.read_text().splitlines()]
                entry = next((r for r in items if r["id"] == rid), {})
                if (
                    entry.get("candidate_digest") == patches.snapshot_digest(patches.tree(first))
                    and canonical_model(entry.get("models")) == manifest["codebuddy"]
                    and not entry.get("issues")
                ):
                    result["first_proposal"] = judge(first, case)
        checks[key + arm] = result
    write_json(folder / "recheck.json", checks)
    return checks


def recommendations(model, groups, policy, **source):
    if policy not in (POLICY, STRICT):
        raise ValueError("Unknown comparison policy")
    decisions = {}
    for key in "SML":
        decision = groups[key]["decision"]
        if decision not in ("candidate", "local", "quality_failed", "insufficient"):
            raise ValueError("Unknown group decision")
        if decision == "candidate" and groups[key].get("valid_pairs") != 3:
            raise ValueError("Incomplete candidate group")
        decisions[key] = "candidate" if decision == "candidate" else "local"
    eligible = [k for k in decisions if decisions[k] == "candidate"]
    return dict(
        by_group=decisions, evidence_model=model, policy=policy, **source,
        input_warning=[k for k in eligible if groups[k].get("input_warning")],
        total_warning=[k for k in eligible if groups[k].get("total_output_saving_pct", 1) <= 0],
    )


def bundled_advice(model):
    """Only accept the aggregate schema for the current fixtures and policy."""
    try:
        data = read_json(BASELINES / (model + ".json"))
        if (data["schema"] != 1 or data["model"] != model or data["policy"] != POLICY
                or data["fingerprint"] != freeze()):
            return None
        groups = data["groups"]
        for key in "SML":
            row = groups[key]
            if row["valid_pairs"] != 3:
                return None
            for field in ("output_saving_pct", "extra_uncached_input_pct", "total_output_saving_pct"):
                if type(row[field]) not in (int, float) or not math.isfinite(row[field]):
                    return None
            expected = "candidate" if row["output_saving_pct"] > 0 else "local"
            if row["decision"] != expected:
                return None
            row["input_warning"] = row["extra_uncached_input_pct"] > 15
        return recommendations(model, groups, POLICY, evidence_source="bundled")
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None


def routing_advice(model):
    # Keep explicit assignments available even when automatic handoff is unjustified.
    local = {key: "local" for key in "SML"}
    if model not in MODELS:
        return dict(by_group=local, reason="different model")
    fingerprint = freeze()
    manifests = []
    for path in BENCH.glob("*/manifest.json"):
        try:
            manifests.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    for _, manifest in sorted(manifests, reverse=True):
        file = manifest.parent / "report.json"
        try:
            result = read_json(file)
            if (
                result["completed"] != 18
                or result["manifest"]["codebuddy"] != model
                or result["manifest"]["fingerprint"] != fingerprint
                or result["manifest"] != read_json(manifest)
            ):
                continue
            return recommendations(model, result["groups"], result.get("policy", STRICT),
                                   report=result["id"], evidence_source="local")
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return dict(by_group=local, reason="no completed comparison")


def workload_advice(model):
    """Never override a completed comparison with a fallback recommendation."""
    if model not in MODELS:
        return routing_advice(model)
    for source in ([model, KIMI] if model == DEEPSEEK else [model]):
        advice = routing_advice(source)
        if "report" not in advice:
            advice = bundled_advice(source)
        if advice:
            if source != model:
                advice["provisional"] = True
            return advice
    return dict(by_group=dict(S="local", M="candidate", L="candidate"),
                evidence_source="default", evidence_model=None, provisional=True,
                reason="no compatible comparison")


def prior_comparison(data):
    """Compare completed turns only across matching experiments, separately from A vs B."""
    manifest = data["manifest"]
    fingerprints = {freeze(), freeze(legacy=True)}
    if manifest["fingerprint"] not in fingerprints or not manifest.get("created"):
        return None

    def comparable(run):
        other = run["manifest"]
        if run["completed"] != 18 or other["fingerprint"] not in fingerprints:
            return False
        if any(
            dump(other.get(k)) != dump(manifest.get(k))
            for k in ("cli", "model", "effort", "codebuddy", "order")
        ):
            return False
        return len(run["records"]) == 18 and all(run["pairs"][k]["valid"] for k in ORDER)

    def sources(run):
        return {(r["case"], r["arm"]): r["fixture"] for r in run["records"]}

    if not comparable(data):
        return None
    current = sources(data)
    if set(current) != set(schedule()):
        return None
    # Compare control and delegated arms separately to surface baseline drift.
    latest = 0
    previous = None
    for path in BENCH.glob("*/manifest.json"):
        if path.parent.name == data["id"] or not ID.fullmatch(path.parent.name):
            continue
        try:
            when = read_json(path)["created"]
            if not latest < when < manifest["created"]:
                continue
            prior = read_json(path.parent / "report.json")
            if (
                prior["id"] != path.parent.name
                or not comparable(prior)
                or sources(prior) != current
            ):
                continue
            earlier = prior.get("completed_turns_only") or prior
            recent = data.get("completed_turns_only") or data
            previous = dict(
                id=prior["id"],
                prior=earlier["totals"],
                current=recent["totals"],
                prior_interruptions=len(prior.get("interruptions", [])),
                current_interruptions=len(data.get("interruptions", [])),
            )
            latest = when
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return previous


def report(folder, manifest):
    rows = {}
    for key, arm in schedule():
        file = folder / (key + arm) / "record.json"
        if file.is_file():
            rows[(key, arm)] = read_json(file)
    interruptions = [read_json(p) for p in sorted(folder.glob("interrupted/*/record.json"))]
    retest = read_json(folder / "recheck.json") if (folder / "recheck.json").exists() else {}
    for (key, arm), row in rows.items():
        rerun = retest.get(key + arm, {}).get("delivery")
        if (
            rerun
            and not all(rerun.get(k) for k in ("public", "hidden"))
            and "Acceptance failed" not in row["issues"]
        ):
            row["issues"].append("Acceptance failed")
    policy = manifest.get(
        "policy", STRICT if manifest["fingerprint"] == freeze(legacy=True) else POLICY
    )
    observed = aggregate(rows, policy)
    # Keep pre-dispatch infrastructure cost in the primary results. Also expose
    # a diagnostic view of the completed turns separately for reproducibility.
    combined = {k: dict(v) for k, v in rows.items()}
    for earlier in interruptions:
        row = combined.get((earlier["case"], earlier["arm"]))
        if row is not None:
            row["duration_ms"] += earlier["duration_ms"]
            if row.get("codex") and earlier.get("codex"):
                sum_usage = Counter(row["codex"])
                sum_usage.update(earlier["codex"])
                row["codex"] = dict(sum_usage)
            else:
                row["codex"] = None
    data = dict(
        id=folder.name,
        manifest=manifest,
        completed=len(rows),
        **aggregate(combined, policy),
        records=[*rows.values()],
        interruptions=interruptions,
        recheck=retest,
        completed_turns_only=observed if interruptions else None,
    )
    data["comparison"] = prior_comparison(data)
    write_json(folder / "report.json", data)
    write_html(folder / "report.html", data)
    return {
        k: v
        for k, v in data.items()
        if k
        not in (
            "records",
            "manifest",
            "completed_turns_only",
            "recheck",
            "interruptions",
            "comparison",
        )
    } | {
        "interrupted": len(interruptions),
        "report": str(folder / "report.json"),
        "html": str(folder / "report.html"),
        "issues": [key + arm for (key, arm), r in rows.items() if not delivery_passed(r)],
    }


def main(args):
    if args.recheck and args.action != "report":
        raise ValueError("--recheck is a local bench report option")
    if args.model and args.action != "run":
        raise ValueError("--model applies to bench run")
    if args.timeout < 1:
        raise ValueError("Expected positive timeout")
    if args.action == "report" and not args.id:
        options = [f for f in BENCH.glob("*/manifest.json") if ID.fullmatch(f.parent.name)]
        if not options:
            raise ValueError("No benchmark found")
        args.id = max(options, key=lambda p: p.stat().st_mtime).parent.name
    if args.id and not ID.fullmatch(args.id):
        raise ValueError("Invalid benchmark ID")
    folder = BENCH / (args.id or uuid.uuid4().hex)
    if args.id:
        manifest = read_json(folder / "manifest.json")
        if manifest["codebuddy"] not in MODELS or (
            args.model and args.model != manifest["codebuddy"]
        ):
            raise ValueError("Resume requires the same CodeBuddy model")
        if args.dry_run:
            return dict(offline(), codebuddy=manifest["codebuddy"])
        if args.recheck:
            recheck(folder, manifest)
        if args.action == "report" or all(
            (folder / (key + arm) / "record.json").is_file() for key, arm in schedule()
        ):
            return report(folder, manifest)
        if manifest["fingerprint"] != freeze():
            raise ValueError("Fixture or prompt changed. Start a separate benchmark")
        if manifest["cli"] != subprocess.check_output(["codex", "--version"], text=True).strip():
            raise ValueError("Codex CLI changed. Start a separate benchmark")
        if args.codex_model and manifest["model"] != args.codex_model:
            raise ValueError("Resume requires the same Codex model")
    else:
        ready = offline()
        worker = model_schedule.choose(config(), args.model)["model"]
        if args.dry_run:
            return dict(ready, codebuddy=worker)
        mkdir(folder)
        manifest = dict(
            model=cli_model(args.codex_model),
            effort=args.effort,
            timeout=args.timeout,
            codebuddy=worker,
            policy=POLICY,
            fingerprint=freeze(),
            order=schedule(),
            created=time.time(),
            cli=subprocess.check_output(["codex", "--version"], text=True).strip(),
        )
        write_json(folder / "manifest.json", manifest)
    with lock(BENCH / "run.lock", False):
        print("Benchmark " + folder.name, file=sys.stderr, flush=True)
        preflight_path = folder / "preflight.json"
        worker = manifest["codebuddy"]
        probe = {}
        if preflight_path.exists() and time.time() - preflight_path.stat().st_mtime < 3600:
            probe = read_json(preflight_path)
        if probe.get("login") != "verified" or canonical_model(probe.get("models")) != worker:
            probe = sandbox.doctor({**DEFAULTS, "model": worker}, True)
            write_json(preflight_path, probe)
        if (
            probe["issues"]
            or probe.get("login") != "verified"
            or canonical_model(probe.get("models")) != worker
        ):
            raise ValueError("CodeBuddy preflight failed. See preflight.json")
        for key, arm in schedule():
            trial = folder / (key + arm)
            if (trial / "record.json").is_file():
                continue
            if trial.exists():
                raise ValueError("Unfinished slot. Inspect before spending additional model usage")
            mkdir(trial)
            print("Starting " + key + arm, file=sys.stderr, flush=True)
            outcome = execute(key, arm, manifest, trial)
            write_json(trial / "record.json", outcome)
            print(
                key
                + arm
                + " "
                + dump({k: outcome.get(k) for k in ("codex", "issues", "duration_ms")}),
                file=sys.stderr,
                flush=True,
            )
            if (
                not outcome.get("codex")
                or (arm == "B" and not outcome.get("codebuddy", {}).get("attempts"))
                or any(
                    s in outcome["issues"]
                    for s in ("TimeoutExpired", "Codex CLI failure or missing usage")
                )
            ):
                break
        return report(folder, manifest)
