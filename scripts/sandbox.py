"""Run the native CodeBuddy CLI in an isolated filesystem with a selected login."""

import json
import os
import pwd
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from common import PROFILE, TOOLS, canonical_model, dump, mkdir, write_json
from tokens import BudgetStop, checked_usage, measure, number, stages


AUTH = ".local/share/CodeBuddyExtension/Data/Public/auth"
DEVICES = (".codebuddy/device-id", ".codebuddy/device-id.machine")


def local_login():
    """Expose only the native CLI login and device markers, never the host profile."""
    args = ["--tmpfs", "/home/worker", "--dir", "/home/worker/.codebuddy"]
    for relative in (AUTH, *DEVICES):
        path = Path.home() / relative
        if path.resolve() != path:
            raise ValueError("Unexpected link in local CodeBuddy login path")
        if relative == AUTH:
            if not path.is_dir() or not any(path.iterdir()):
                raise ValueError("Missing local CodeBuddy login. Sign in with codebuddy in WSL/Linux")
        elif not path.exists():
            continue
        elif not path.is_file():
            raise ValueError("Invalid CodeBuddy device marker")
        if path.stat().st_uid != os.getuid():
            raise ValueError("Expected local CodeBuddy login owned by this user")
        args += ["--ro-bind", str(path), "/home/worker/" + relative]
    return args


def environment(cli, work, context=(), network=True, login_source="dedicated"):
    executable = Path(cli).resolve(strict=True)
    bwrap = shutil.which("bwrap")
    if not bwrap or not executable.is_file():
        raise ValueError("Isolated execution requires Bubblewrap and the native CodeBuddy CLI")
    if login_source == "dedicated" and (PROFILE.is_symlink() or PROFILE.resolve() != PROFILE):
        raise ValueError("Expected a dedicated CLI home")
    name = pwd.getpwuid(os.getuid()).pw_name
    cmd = [
        bwrap,
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--new-session",
        "--die-with-parent",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "HOME",
        "/home/worker",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "USER",
        name,
        "--setenv",
        "LOGNAME",
        name,
    ]
    if network:
        cmd.append("--share-net")
    elif Path("/etc/alternatives/cc").exists():
        cmd += ["--symlink", str(Path("/etc/alternatives/cc").resolve()), "/etc/alternatives/cc"]
    for path in (
        "/usr",
        "/lib",
        "/lib64",
        "/etc/ssl/certs",
        "/etc/resolv.conf",
        "/etc/hosts",
        "/etc/nsswitch.conf",
        "/etc/localtime",
        "/etc/ca-certificates",
        "/etc/passwd",
        "/etc/group",
        "/etc/machine-id",
    ):
        if Path(path).exists():
            cmd += ["--ro-bind", path, path]
    cmd += ["--symlink", "usr/bin", "/bin", "--ro-bind", str(executable), "/opt/codebuddy"]
    if network and login_source == "local":
        cmd += local_login()
    elif network and PROFILE.is_dir():
        if PROFILE.stat().st_uid != os.getuid() or PROFILE.stat().st_mode & 0o077:
            raise ValueError("Dedicated CLI home must be private to this user (0700)")
        cmd += ["--bind", str(PROFILE), "/home/worker"]
    else:
        cmd += ["--tmpfs", "/home/worker"]
    cmd += ["--bind", str(work), "/work", "--chdir", "/work"]
    for relative in context:
        cmd += ["--ro-bind", str(work / relative), "/work/" + relative]
    return cmd + ["--"]


def options(settings, tools=TOOLS):
    # Login comes from the selected mounts. Projects,
    # extensions, hooks and MCP configuration are not part of the assignment.
    denies = [
        f"{tool}(//{directory}/**)"
        for directory in ("home", "proc", "dev", "etc", "tmp", "opt")
        for tool in ("Read", "Edit")
    ]
    return [
        "/opt/codebuddy",
        "-p",
        "--model",
        settings["model"],
        "--permission-mode",
        "acceptEdits",
        "--effort",
        settings["effort"],
        "--max-turns",
        str(settings["max_turns"]),
        "--tools",
        ",".join(tools),
        "--output-format",
        "stream-json",
        "--setting-sources",
        "user",
        "--settings",
        dump({"permissions": {"deny": denies}, "disableAllHooks": True, "enabledPlugins": {}}),
        "--session-id",
        str(uuid.uuid4()),
        "--no-session-persistence",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
    ]


def probe(cli, work):
    # Use neither the host home nor network for local health checks.
    cmd = environment(cli, work, network=False)
    p = subprocess.run(
        cmd + ["/opt/codebuddy", "--version"], text=True, capture_output=True, cwd=work, timeout=15
    )
    if p.returncode or not p.stdout.strip():
        raise ValueError("Isolated CLI did not start. Check bwrap and user namespaces")
    return p.stdout.strip().splitlines()[-1]


def help_listed(cli, model):
    try:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            p = subprocess.run(
                environment(cli, work, network=False) + ["/opt/codebuddy", "--help"],
                text=True,
                capture_output=True,
                cwd=work,
                timeout=15,
            )
            if p.returncode == 0:
                return bool(re.search(r"(?<![\w.-])" + re.escape(model) + r"(?![\w.-])", p.stdout))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def tool_calls(event):
    if event.get("type") == "function_call":
        yield event["name"], event.get("arguments")
    elif event.get("type") == "assistant":
        for block in event["message"].get("content", []):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                yield block["name"], block.get("input")


def parse_log(path):
    raw = path.read_bytes()
    try:
        events = json.loads(raw)
    except json.JSONDecodeError:
        events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    if isinstance(events, dict):
        events = [events]
    if not events or events[-1].get("type") != "result":
        raise ValueError("Missing final CodeBuddy result")
    result = events[-1]
    if any(e.get("type") == "result" for e in events[:-1]):
        raise ValueError("Multiple final CodeBuddy results")
    models, calls, writes = set(), {}, set()
    missing_target = False
    for event in events:
        model = (event.get("providerData") or {}).get("model")
        if model:
            models.add(model)
        if event.get("type") == "assistant" and event["message"].get("model"):
            models.add(event["message"]["model"])
        for stage in stages(event):
            if stage.get("source") == "model" and stage.get("model"):
                models.add(stage["model"])
        for tool, args in tool_calls(event):
            calls[tool] = calls.get(tool, 0) + 1
            if tool not in ("Write", "Edit"):
                continue
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = None
            target = args.get("file_path") if isinstance(args, dict) else None
            if not isinstance(target, str) or not target:
                missing_target = True
            else:
                writes.add(target)
    # The system/init model is the configured choice, not a provider observation.
    if not models:
        models.update((result.get("modelUsage") or {}).keys())
    usage = result.get("usage")
    tokens = checked_usage(usage)
    if tokens is not None and number(usage.get("cache_creation_input_tokens")):
        tokens["cache_creation_input_tokens"] = usage["cache_creation_input_tokens"]
    counts = measure(events, usage)
    if path.suffix == ".jsonl":
        write_json(path.with_suffix(".json"), events)
        path.unlink()
    return dict(
        models=sorted(models),
        calls=calls,
        writes=sorted(writes),
        usage=tokens,
        **counts,
        missing_target=missing_target,
        success=(
            result.get("subtype") == "success"
            and result.get("is_error") is False
            and not str(result.get("terminal_reason", "")).startswith("aborted")
        ),
        denials=len(result.get("permission_denials") or []),
        errors=result.get("errors") or [],
        result=result.get("result", ""),
    )


def summary(result, folder):
    """Keep complete local output. Expose a bounded, explicitly marked preview."""
    data = result
    if isinstance(result, str):
        try:
            data = json.loads(result.strip().removeprefix("```json").removesuffix("```"))
        except ValueError:
            pass
    if not isinstance(data, dict):
        data = {"summary": str(data)}
    write_json(folder / "result.json", data)
    preview = {}
    shortened = False
    for key in ("summary", "changes", "risks", "checks", "commands", "blockers"):
        if key not in data:
            continue
        value = data[key] if isinstance(data[key], str) else dump(data[key])
        limit = 1200 if key == "summary" else 512
        if len(value) > limit:
            value = value[: limit // 2] + " […] " + value[-limit // 2 :]
            shortened = True
        preview[key] = value
    if set(data) - set(preview):
        shortened = True
    return dict(
        summary=preview.get("summary", ""),
        details=preview,
        summary_truncated=shortened,
        full_result=str(folder / "result.json"),
    )


def read_stream(process, output, timeout, budget):
    deadline = time.monotonic() + timeout
    pending = bytearray()
    with selectors.DefaultSelector() as reader:
        reader.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not reader.select(remaining):
                raise subprocess.TimeoutExpired(process.args, timeout)
            block = os.read(process.stdout.fileno(), 65536)
            if not block:
                break
            output.write(block)
            output.flush()
            if budget is None:
                continue
            pending.extend(block)
            while (pos := pending.find(b"\n")) >= 0:
                line = pending[:pos]
                del pending[: pos + 1]
                try:
                    event = json.loads(line)
                    if isinstance(event, dict):
                        budget.observe(event)
                except (ValueError, TypeError, AttributeError, KeyError):
                    # Pretty-printed JSON and unsupported events are checked in full at EOF.
                    continue
    return process.wait(timeout=max(0, deadline - time.monotonic()))


def invoke(cmd, prompt, folder, timeout, budget):
    with (
        (folder / "events.jsonl").open("wb") as out,
        (folder / "stderr.log").open("wb") as err,
        tempfile.TemporaryFile() as task,
    ):
        task.write(prompt.encode())
        task.seek(0)
        with subprocess.Popen(
            cmd,
            cwd=folder,
            start_new_session=True,
            umask=0o077,
            stdin=task,
            stdout=subprocess.PIPE,
            stderr=err,
        ) as process:
            try:
                return read_stream(process, out, timeout, budget)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise


def execute(settings, work, context, prompt, folder, issues, tools=TOOLS, budget=None):
    cli = shutil.which("codebuddy")
    if not cli:
        issues.append("CodeBuddy CLI is unavailable")
        return {}
    try:
        cmd = environment(cli, work, context, login_source=settings["login_source"])
        cmd += options(settings, tools)
        code = invoke(cmd, prompt, folder, settings["timeout_seconds"], budget)
        if code:
            issues.append(f"Isolated CLI exit {code}")
    except BudgetStop as stop:
        issues.append(str(stop))
        return {}
    except subprocess.TimeoutExpired:
        issues.append("CLI timeout")
    except KeyboardInterrupt:
        issues.append("Interrupted")
    except (OSError, ValueError) as error:
        issues.append(str(error))
    limit = f"Max turns ({settings['max_turns']}) exceeded"
    errors = folder / "stderr.log"
    if errors.is_file():
        content = errors.read_bytes().lower()
        if limit.lower().encode() in content:
            issues.append(limit)
        if b"authentication required" in content or b"/login" in content:
            issues.append("CodeBuddy login required. Run doctor for instructions")
    log = folder / "events.jsonl"
    if not log.is_file() or not log.stat().st_size:
        if not issues:
            issues.append("Empty CLI output. Check isolated CLI logs")
        return {}
    try:
        data = parse_log(log)
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
        issues.append(f"Invalid CLI output ({type(error).__name__})")
        return {}
    if limit not in issues and limit.lower() in str(data["errors"]).lower():
        issues.append(limit)
    data["success"] = not issues and data["success"]
    if data["denials"]:
        issues.append("CLI permissions denied")
    if not data["success"] and not issues:
        issues.append("CLI failed")
    if canonical_model(data["models"]) != settings["model"]:
        issues.append("Unexpected or unverified model")
    if set(data["calls"]) - set(tools):
        issues.append("Unexpected tool")
    if data["missing_target"]:
        issues.append("Missing edit path in CLI output")
    return data


def doctor(settings, online=False):
    cli = shutil.which("codebuddy")
    sessions = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"
    result = dict(
        cli=cli,
        bwrap=shutil.which("bwrap"),
        model=settings["model"],
        login_source=settings["login_source"],
        login="unchecked",
        issues=[],
        codex_cli=shutil.which("codex"),
        session_metadata_available=sessions.is_dir() and os.access(sessions, os.R_OK | os.X_OK),
        git=shutil.which("git"),
        host_compiler=shutil.which("cc"),
    )
    if settings["login_source"] == "local":
        result["login_command"] = "(cd ~ && codebuddy)"
    else:
        result["profile"] = str(PROFILE)
        mkdir(PROFILE)
        login_work = mkdir(PROFILE / "login")
        result["login_command"] = f'(cd "{login_work}" && HOME="{PROFILE}" codebuddy)'
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        work = mkdir(folder / "work")
        if not cli:
            result["issues"].append("CodeBuddy CLI is unavailable")
            return result
        result["version"] = probe(cli, work)
        result["model_listed"] = help_listed(cli, settings["model"])
        result["isolated"] = True
        if settings["login_source"] == "local":
            try:
                cmd = environment(cli, work, login_source="local")
                # Check mount visibility and read-only permissions without reading credentials.
                cmd.remove("--share-net")
                check = subprocess.run(
                    cmd + ["/bin/sh", "-c", 'test -r "$1" && test ! -w "$1"',
                           "probe", "/home/worker/" + AUTH],
                    capture_output=True, cwd=work, timeout=15,
                )
                if check.returncode:
                    raise ValueError("Local read-only login mount failed")
                result["login_mount"] = "read-only"
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                result["issues"].append(str(exc))
                return result
        if online:
            data = execute(
                {**settings, "max_turns": 3, "timeout_seconds": 60},
                work,
                (),
                "Model and login preflight. No tools. Reply only OK.",
                folder,
                result["issues"],
                tools=(),
            )
            result.update(
                login="failed" if result["issues"] else "verified",
                models=data.get("models", []),
                usage=data.get("usage"),
            )
    return result
