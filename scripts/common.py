"""Private storage, worktree identity and locking for the local skill."""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

NAME = "codebuddy-delegation"
HOME = Path.home()
# Test and benchmark worktrees get separate settings, locks and usage ledgers.
BOX = os.environ.get("CBD_INSTANCE")
STATE = Path(BOX) / "state" if BOX else HOME / ".local/state" / NAME
CACHE = Path(BOX) / "cache" if BOX else HOME / ".cache" / NAME
CONFIG = Path(BOX) / "config.json" if BOX else HOME / ".config" / NAME / "config.json"
RUNS = CACHE / "runs"
PROFILE = HOME / ".local/state" / NAME / "cli-home"
BENCH = STATE / "bench"
KIMI = "kimi-k3.2-flash"
DEEPSEEK = "deepseek-v4.1-flash"
DEEPSEEK_FREE = "deepseek-v4.1-flash-free"
MODELS = (KIMI, DEEPSEEK)
BUDGETS = dict(budget_input=500000, budget_uncached=64000, budget_output=32000)
BUDGET_POLICIES = ("stalled", "warn", "stop")
DEFAULTS = dict(
    **BUDGETS,
    budget_policy="stalled",
    model=KIMI,
    model_policy="schedule",
    login_source="dedicated",
    effort="low",
    max_turns=18,
    timeout_seconds=600,
    max_rework=2,
    max_parallel=4,
    projects=[],
)
TOOLS = ("Read", "Grep", "Glob", "Edit", "Write")
TOKENS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
ID = re.compile(r"[0-9a-f]{32}")


def canonical_model(models):
    """Resolve provider observations for comparison without rewriting the ledger."""
    if not models:
        return None
    if all(name in (DEEPSEEK, DEEPSEEK_FREE) for name in models):
        return DEEPSEEK
    return models[0] if len(models) == 1 else None


def dump(data):
    return json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def mkdir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise ValueError(f"Unsafe state directory: {path}")
    return path


def write_json(path, data):
    mkdir(path.parent)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as file:
            file.write(dump(data) + "\n")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_json(path):
    return json.loads(path.read_bytes())


class Busy(ValueError):
    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


@contextlib.contextmanager
def lock(path, blocking=True, *, create_parent=True):
    if create_parent:
        mkdir(path.parent)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            raise Busy("Another operation is active", code="busy") from None
        yield


def project_lock(root, *, readonly=False):
    return (read_lock if readonly else lock)(STATE / (digest(os.fsencode(root)) + ".lock"))


def payload_lock(folder, blocking=True):
    # Never recreate a directory pruned while waiting for its lock.
    return lock(folder / "payload.lock", blocking, create_parent=False)


def config():
    settings = {**DEFAULTS, **(read_json(CONFIG) if CONFIG.exists() else {})}
    for key in ("max_turns", "timeout_seconds", "max_rework", "max_parallel", *BUDGETS):
        minimum = 0 if key == "max_rework" else 1
        if type(settings[key]) is not int or settings[key] < minimum:
            raise ValueError(f"Invalid config: {key}")
    if settings["login_source"] not in ("dedicated", "local"):
        raise ValueError("Expected login_source dedicated or local")
    if settings["budget_policy"] not in BUDGET_POLICIES:
        raise ValueError("Expected budget_policy stalled, warn or stop")
    if settings["model_policy"] not in ("schedule", "fixed"):
        raise ValueError("Expected model_policy schedule or fixed")
    if settings["model"] not in MODELS or not isinstance(settings["projects"], list):
        raise ValueError("Invalid model or project list")
    return settings


def change_enabled(root, enable):
    with lock(CONFIG.with_suffix(".lock")):
        settings = config()
        projects = set(settings["projects"])
        (projects.add if enable else projects.discard)(str(root))
        settings["projects"] = sorted(projects)
        write_json(CONFIG, settings)


def git(repo, *args, optional=False, stdin=None):
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), *args], input=stdin, capture_output=True
    )
    if result.returncode and not optional:
        raise ValueError(os.fsdecode(result.stderr).strip() or "Git failed")
    return os.fsdecode(result.stdout)


def project(cwd, optional=False):
    root = git(cwd, "rev-parse", "--show-toplevel", optional=optional).removesuffix("\n")
    if not root:
        return None
    path = Path(root).resolve()
    while parent := git(path, "rev-parse", "--show-superproject-working-tree").removesuffix("\n"):
        path = Path(parent).resolve()
    return path


def folder_for(run_id):
    if not ID.fullmatch(run_id):
        raise ValueError("Invalid run ID")
    return RUNS / run_id


def check_enabled(root):
    settings = config()
    if str(root) not in settings["projects"]:
        raise ValueError("Project disabled")
    return settings


@contextlib.contextmanager
def read_lock(path):
    """Share the writer's lock without creating files or requiring a writable home."""
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        # A fresh instance may have no lock or ledger yet.
        yield
    else:
        with handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            yield


def history(*, readonly=False):
    result = {}
    path = STATE / "usage.jsonl"
    with (read_lock if readonly else lock)(STATE / "usage.lock"):
        if path.is_file():
            with path.open(encoding="utf8") as source:
                before = os.fstat(source.fileno())
                for line in source:
                    if line.strip():
                        entry = json.loads(line)
                        item = result.setdefault(entry["id"], {})
                        if "time" not in entry:
                            item.setdefault("events", []).append(entry)
                        item.update(entry)
                if readonly:
                    after = path.stat()
                    if (not os.path.samestat(before, after)
                            or before.st_mtime_ns != after.st_mtime_ns
                            or before.st_size != after.st_size):
                        raise ValueError("Usage ledger changed during the read. Retry stats")
    return result


def record(*entries):
    with lock(STATE / "usage.lock"):
        with (STATE / "usage.jsonl").open("a", encoding="utf8") as sink:
            sink.write("".join(dump(entry) + "\n" for entry in entries))


def lookup(root, run_id, runs=None):
    item = (history() if runs is None else runs).get(run_id)
    if not item or item["project"] != str(root):
        raise ValueError("Unknown run in this project")
    return item


def ancestry(item, records):
    steps = [item]
    seen = {item["id"]}
    while item.get("parent") in records and item["parent"] not in seen:
        item = records[item["parent"]]
        steps.append(item)
        seen.add(item["id"])
    return steps[::-1]


def expire_logs():
    # Runs from other projects also share the cache. Only the payload lock
    # protects a given snapshot during inspection, retry and application.
    import shutil

    cutoff = time.time() - 7 * 86400
    for folder in RUNS.iterdir():
        if folder.is_symlink() or not ID.fullmatch(folder.name) or not folder.is_dir():
            continue
        try:
            if folder.stat().st_mtime < cutoff:
                with payload_lock(folder, False):
                    shutil.rmtree(folder)
        except (ValueError, OSError):
            pass
