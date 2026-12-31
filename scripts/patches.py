"""Build an allowlisted projection and reviewable patches for the host worktree."""

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

import check_evidence
from common import canonical_model, digest, dump, folder_for, git, mkdir, project, read_json, write_json

PRIVATE = {
    ".git",
    ".codebuddy",
    ".codex",
    ".ssh",
    ".gnupg",
    ".aws",
    ".cache",
    ".env",
    "build",
    "managed_components",
    "node_modules",
    "__pycache__",
    ".venv",
    "sdkconfig",
    "sdkconfig.old",
    "weather_private_config.h",
    "credentials.json",
    "secrets.json",
    "secrets.toml",
    ".credentials",
    ".secrets",
    "credentials",
    "credentials.toml",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "id_rsa",
    "id_ed25519",
    "auth.json",
}
KEY_TYPES = (".key", ".pem", ".p12", ".pfx", ".keystore", ".jks")


def private(path):
    return any(
        p.lower() in PRIVATE
        or p.lower().startswith((".env.", "sdkconfig.old.", "sdkconfig.esp32"))
        or p.lower().endswith(KEY_TYPES)
        for p in path.parts
    )


def path_name(name):
    if not isinstance(name, str) or not name or any(ord(c) < 32 for c in name):
        raise ValueError("Invalid project path")
    path = Path(name)
    if path.is_absolute() or not path.parts or ".." in path.parts or private(path):
        raise ValueError(f"Excluded path: {name}")
    return path.as_posix()


def covered(name, prefixes):
    return any(name == prefix or name.startswith(prefix + "/") for prefix in prefixes)


def owner(root, name):
    """Reject links, hidden independent repositories and missing submodules."""
    here = root
    repo = root
    for part in Path(path_name(name)).parts:
        here /= part
        if here.is_symlink():
            raise ValueError(f"Symbolic link: {name}")
        if (here / ".git").exists():
            if project(here) != root:
                raise ValueError(f"Independent repository: {name}")
            repo = here
    return repo


def ignored(root, names):
    groups = {}
    for name in names:
        repo = owner(root, name)
        groups.setdefault(repo, []).append(str((root / name).relative_to(repo)))
    for repo, paths in groups.items():
        reply = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo), "check-ignore", "-z", "--stdin"],
            input=os.fsencode("\0".join(paths) + "\0"),
            capture_output=True,
        )
        if reply.returncode not in (0, 1):
            raise ValueError("Cannot verify Git ignore policy")
        if reply.stdout:
            raise ValueError("Ignored path: " + os.fsdecode(reply.stdout.split(b"\0")[0]))


def selected_files(root, requested):
    """Select indexed and untracked non-ignored text files from their owning repo."""
    ignored(root, requested)
    found = set()
    pending = [root]
    while pending:
        repo = pending.pop()
        rel = repo.relative_to(root)
        listing = git(repo, "ls-files", "--stage", "--others", "--exclude-standard", "-z")
        for row in listing.split("\0"):
            if not row:
                continue
            entry, sep, filename = row.partition("\t")
            if not sep:
                filename, entry = entry, ""
            name = (rel / filename).as_posix()
            if private(Path(name)):
                continue
            if entry.startswith("160000 "):
                if covered(name, requested) or any(covered(s, [name]) for s in requested):
                    sub = root / name
                    if sub.is_symlink() or not (sub / ".git").exists() or project(sub) != root:
                        raise ValueError(f"Unavailable submodule: {name}")
                    pending.append(sub)
                continue
            if not covered(name, requested):
                continue
            if sep and not entry.endswith(" 0"):
                raise ValueError(f"Unmerged path: {name}")
            if (root / name).is_symlink():
                raise ValueError(f"Symbolic link: {name}")
            if (root / name).is_file():
                owner(root, name)
                found.add(path_name(name))
    return sorted(found)


def regular_mode(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError("Expected a regular unlinked file: " + str(path.name))
    if st.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
        raise ValueError("Unsupported file mode")
    return st.st_mode & 0o777


class NonTextFile(ValueError):
    """A named project input cannot be used as UTF-8 text."""


def read_text_file(path):
    mode = regular_mode(path)
    data = path.read_bytes()
    if b"\0" in data:
        raise NonTextFile(f"Binary file outside text workflow: {path.name}")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise NonTextFile(f"Expected UTF-8 text: {path.name}") from None
    return [mode, digest(data)], data


def file_info(path, *, asset=False):
    if asset:
        mode = regular_mode(path)
        checksum = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
        return [mode, checksum.hexdigest()]
    return read_text_file(path)[0]


def tree(folder, *, assets=()):
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError("Missing isolated snapshot")
    result = {}
    for current, dirs, names in os.walk(folder):
        for name in dirs:
            if (Path(current) / name).is_symlink():
                raise ValueError("Directory link in candidate")
        for name in sorted(names):
            path = Path(current) / name
            relative = path_name(path.relative_to(folder).as_posix())
            result[relative] = file_info(path, asset=relative in assets)
    return dict(sorted(result.items()))


def repo_meta(repo):
    return [
        git(repo, "symbolic-ref", "-q", "HEAD", optional=True).strip(),
        git(repo, "rev-parse", "-q", "--verify", "HEAD", optional=True).strip(),
    ]


def tracked_asset(root, name):
    """Require an exact regular index entry in its owning Git worktree."""
    repo = owner(root, name)
    relative = (root / name).relative_to(repo).as_posix()
    row = git(repo, "ls-files", "--stage", "-z", "--", ":(literal)" + relative)
    if not row.startswith(("100644 ", "100755 ")) or not row.endswith(" 0\t" + relative + "\0"):
        raise ValueError(f"Select one tracked, regular file for --check-asset: {name}")


def capture(root, folder, scopes, contexts, *, assets=(), reused=()):
    if assets and (scopes or not set(assets).issubset(contexts)):
        raise ValueError("Binary assets are limited to named offline check inputs")
    for name in assets:
        tracked_asset(root, name)
    before = mkdir(folder / "base")
    files = selected_files(root, scopes + contexts)
    for name in contexts:
        if not any(covered(f, [name]) for f in files):
            raise ValueError(f"Missing or empty context: {name}")
    if reused:
        if scopes or not set(reused).issubset(files) or set(reused).intersection(assets):
            raise ValueError("Expected projected read-only files within the check directory")
        files = sorted(set(files).difference(reused))
    repos = {root} | {owner(root, n) for n in files + scopes}
    repo_ids = {str(repo.relative_to(root)): repo_meta(repo) for repo in repos}
    readonly = [f for f in files if not covered(f, scopes)]
    for name in files:
        source = root / name
        info = file_info(source, asset=name in assets)
        destination = before / name
        mkdir(destination.parent)
        shutil.copyfile(source, destination)
        destination.chmod(info[0])
        if file_info(destination, asset=name in assets) != info:
            raise ValueError("File changed during snapshot")
    for name in scopes:
        source = root / name
        if source.is_dir():
            mkdir(before / name)
        elif source.exists() and name not in files:
            raise ValueError(f"Cannot safely project: {name}")
        else:
            mkdir((before / name).parent)
    value = dict(
        scopes=scopes,
        contexts=contexts,
        readonly=readonly,
        files=tree(before, assets=assets),
        repositories=repo_ids,
    )
    if assets:
        value["assets"] = sorted(assets)
    if reused:
        value["reused"] = sorted(reused)
    write_json(folder / "before.json", value)
    return value


def snapshot_digest(meta):
    return digest(dump(meta).encode())


def check_originals(root, meta, touched):
    for repo, identity in meta["repositories"].items():
        directory = root / repo
        if directory.resolve() != directory or repo_meta(directory) != identity:
            raise ValueError("Worktree or submodule identity changed")
    tracked = meta["files"]
    selected = selected_files(root, meta["scopes"] + meta["contexts"])
    expected = set(tracked).union(meta.get("reused", ()))
    if set(selected) != expected:
        changed = min(set(selected).symmetric_difference(expected))
        raise ValueError(f"Worktree changed since snapshot: {changed}")
    names = set(tracked) | set(touched)
    if names:
        ignored(root, names)
    assets = meta.get("assets", ())
    for name in assets:
        tracked_asset(root, name)
    for name in sorted(names):
        path = root / name
        actual = file_info(path, asset=name in assets) if path.exists() else None
        if actual != tracked.get(name):
            raise ValueError(f"Worktree changed since snapshot: {name}")


def resumable(item):
    """Only a final, model-verified turn-limit result can seed an explicit draft retry."""
    return bool(
        item.get("limit_draft") and item.get("execution") == "failed"
        and item.get("schema") == 2 and item.get("patch_digest")
        and not item.get("applied") and not item.get("outside")
        and item.get("requested_model")
        and canonical_model(item.get("models")) == item["requested_model"]
        and item.get("issues") == [f"Max turns ({item.get('max_turns')}) exceeded"]
    )


def prepare(root, folder, scopes, contexts, previous=None, *, resume=False):
    if any(covered(p, contexts) for p in scopes) or any(covered(p, scopes) for p in contexts):
        raise ValueError("Editable scope and read-only context must be disjoint")
    if resume and (not previous or not resumable(previous) or previous["review"] != "rework"):
        raise ValueError("Expected a verified turn-limit draft marked for rework")
    if previous and not previous.get("applied") and (applicable(previous) or resume):
        old, meta, _ = verified(previous)
        if scopes != meta["scopes"] or contexts != meta["contexts"]:
            raise ValueError("Keep the same scope and context for a retry")
        check_originals(root, meta, previous["paths"])
        shutil.copytree(old / "base", folder / "base")
        shutil.copytree(old / "work", folder / "previous")
        write_json(folder / "before.json", meta)
    else:
        meta = capture(root, folder, scopes, contexts)
    start = "previous" if (folder / "previous").exists() else "base"
    shutil.copytree(folder / start, folder / "work")
    return meta


def differences(before, after):
    return dict(
        added=sorted(after.keys() - before.keys()),
        deleted=sorted(before.keys() - after.keys()),
        modified=sorted(k for k in before.keys() & after.keys() if before[k] != after[k]),
    )


def clean_git(cwd, *args, data=None):
    # Use literal bytes in both directions, independently of the caller's
    # Git environment, conversion rules and clean/smudge filters.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1")
    return subprocess.run(
        ["git", "--no-optional-locks", *args],
        input=data,
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
    )


def patch(folder, start, *, context=3, path=None, stat=False):
    left, right = start, "work"
    if path:
        left = f"{start}/{path}" if (folder / start / path).is_file() else os.devnull
        right = f"work/{path}" if (folder / "work" / path).is_file() else os.devnull
    # No project hooks, Git clean filters, renames, text conversion or index writes.
    result = clean_git(
        folder,
        "diff",
        "--no-index",
        "--no-prefix",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        *(["--numstat"] if stat else [f"--unified={context}"] if context != 3 else []),
        "--",
        left,
        right,
    )
    if result.returncode not in (0, 1):
        raise ValueError("Unable to build patch")
    return result.stdout


def review_patch(data):
    """Drop redundant Git metadata only for textual hunks with their own file headers."""
    return re.sub(
        rb"^diff --git [^\n]*\n((?:(?:new file|deleted file) mode [0-7]+\n)?)"
        rb"index [0-9a-f]+\.\.[0-9a-f]+(?: [0-7]+)?\n(?=--- )",
        rb"\1",
        data,
        flags=re.MULTILINE,
    )


def reported_name(name):
    path = Path(name)
    if path.is_absolute():
        path = path.relative_to("/work")
    return path_name(path.as_posix())


def finish(root, folder, meta, data, issues):
    changes = {}
    touched, outside = [], []
    result = {"before_digest": snapshot_digest(meta)}
    try:
        after = tree(folder / "work")
        changes = differences(meta["files"], after)
        touched = sorted(name for values in changes.values() for name in values)
        for name in set(touched + data.get("writes", [])):
            try:
                clean = reported_name(name)
                if not covered(clean, meta["scopes"]):
                    outside.append(name)
            except ValueError:
                outside.append(name)
        if outside:
            issues.append("Out-of-scope path or edit attempt")
        if not touched:
            issues.append("No file changes")
        step = (
            differences(tree(folder / "previous"), after)
            if (folder / "previous").is_dir()
            else changes
        )
        result["step_paths"] = sorted(name for values in step.values() for name in values)
        if (folder / "previous").is_dir() and not result["step_paths"]:
            issues.append("No correction on retry")
        for name in changes["modified"]:
            if meta["files"][name][0] != after[name][0]:
                raise ValueError("Mode changes require local review outside the patch workflow")
        ignored(root, touched)
        if not outside and touched:
            full = patch(folder, "base")
            if not full:
                raise ValueError("Candidate changes cannot be represented by a text patch")
            (folder / "changes.patch").write_bytes(full)
            result.update(patch_digest=digest(full), candidate_digest=snapshot_digest(after))
            if (folder / "previous").is_dir():
                delta = patch(folder, "previous")
                (folder / "delta.patch").write_bytes(delta)
                result["delta_digest"] = digest(delta)
    except (ValueError, OSError) as exc:
        issues.append("Inspection failed: " + str(exc))
    write_json(
        folder / "changes.json",
        dict(changes=changes, outside=sorted(outside), scopes=meta["scopes"], issues=issues),
    )
    return dict(**result, paths=touched, outside=sorted(outside), files=len(touched))


def verified(item, delta=False):
    folder = folder_for(item["id"])
    if item.get("schema") != 2 or not item.get("patch_digest"):
        raise ValueError("This attempt has no isolated patch")
    meta = read_json(folder / "before.json")
    if snapshot_digest(meta) != item["before_digest"] or tree(folder / "base") != meta["files"]:
        raise ValueError("Snapshot changed")
    if snapshot_digest(tree(folder / "work")) != item["candidate_digest"]:
        raise ValueError("Candidate changed")
    name = "delta" if delta else "changes"
    data = (folder / (name + ".patch")).read_bytes()
    if digest(data) != item.get("delta_digest" if delta else "patch_digest") or data != patch(
        folder, "previous" if delta else "base"
    ):
        raise ValueError("Patch changed")
    return folder, meta, data


def applicable(item):
    return (
        not item.get("issues")
        and item.get("patch_digest")
        and canonical_model(item.get("models")) == item["requested_model"]
        and item.get("execution") == "success"
    )


def check_followup(item):
    """An offline observation never changes the original proposal or review."""
    original = item.get("proposal_check") or {}
    latest = item.get("recheck_result")
    fields = dict(recheck_result=latest) if latest else {}
    if not item.get("applied") and (applicable(item) or resumable(item)):
        fields.update(check_evidence.feedback(item, latest or original))
        if (latest or original).get("status") in ("deferred", "unavailable", "timeout", "failed"):
            fields["recheck_recommended"] = True
            if original.get("planned"):
                fields["planned_check"] = original["planned"]
        if resumable(item):
            fields["draft_only"] = True
    return fields


def inspect(item, args):
    delta = args.since_parent
    folder, _, data = verified(item, delta)
    paths = item["step_paths"] if delta else item["paths"]
    if args.context < 0:
        raise ValueError("Expected nonnegative --context")
    path = path_name(args.path) if args.path else None
    if path and path not in paths:
        raise ValueError("Select a changed file in this view")
    if args.stat or path or args.context != 3:
        data = patch(folder, "previous" if delta else "base",
                     context=args.context, path=path, stat=args.stat)
    return dict(id=item["id"], view="delta" if delta else "full",
                paths=[path] if path else paths, issues=item["issues"],
                proposal_check=item.get("proposal_check"), resumable=resumable(item),
                **check_followup(item),
                signals=item.get("progress", {}).get("signals", {}),
                **{"stat" if args.stat else "diff": data.decode("utf-8")})


def check_inputs(root, folder, meta, item):
    check_originals(root, meta, item["paths"])
    if item.get("check_contexts"):
        extra = read_json(folder / "check-inputs" / "before.json")
        if snapshot_digest(extra) != item.get("check_inputs_digest"):
            raise ValueError("Check input snapshot changed")
        check_originals(root, extra, [])


def stale_recheck(root, item, changes=()):
    """Later check-only dependencies inform the reviewer without altering approval inputs."""
    fingerprint = (item.get("recheck_result") or {}).get("inputs_digest")
    if not fingerprint:
        return False
    try:
        inputs = read_json(folder_for(item["id"]) / "recheck-inputs.json")
        if snapshot_digest(inputs) != fingerprint:
            return True
        # Another patch in this application may replace a dependency even
        # while the current worktree still matches the recorded recheck.
        if any(covered(path, inputs["contexts"]) for path in changes):
            return True
        check_originals(root, inputs, [])
        return False
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


def approved(root, item):
    if (
        not applicable(item)
        or item["review"] != "passed"
        or item.get("applied")
        or item.get("approved_digest") != item.get("patch_digest")
    ):
        raise ValueError("Expected an unapplied, clean, reviewed patch")
    folder, meta, data = verified(item)
    check_inputs(root, folder, meta, item)
    return folder, meta, data


def apply_all(root, items, *, dry_run=False):
    """Verify every input and replay all independent changes in one Git operation."""
    checked = [approved(root, item) for item in items]
    data = b"".join(patch_bytes for _, _, patch_bytes in checked)
    with tempfile.TemporaryDirectory(dir=checked[0][0]) as tmp:
        private = Path(tmp)
        repo = private / "git"
        clean_git(private, "init", "--quiet", "--bare", "--template=", str(repo)).check_returncode()
        attrs = mkdir(repo / "info") / "attributes"
        attrs.write_text("* -text -ident -filter -crlf -working-tree-encoding\n")
        trial = private / "test"
        expected = {}
        for folder, _, _ in checked:
            shutil.copytree(folder / "base", trial, dirs_exist_ok=True)
            expected.update(tree(folder / "work"))

        def replay(target, *extra):
            return clean_git(
                target, "--git-dir=" + str(repo), "--work-tree=" + str(target),
                "apply", "--whitespace=nowarn", "-p1", *extra, data=data,
            ).check_returncode()

        replay(trial)
        actual = tree(trial)
        if {p: v[1] for p, v in actual.items()} != {p: v[1] for p, v in expected.items()}:
            raise ValueError("Patch cannot reproduce reviewed content")
        replay(root, "--check")
        for item, (folder, meta, _) in zip(items, checked, strict=True):
            check_inputs(root, folder, meta, item)
        if dry_run:
            return
        replay(root)
    for item in items:
        for name in item["paths"]:
            dest = root / name
            if name in expected:
                mode, fingerprint = expected[name]
                if dest.is_symlink() or digest(dest.read_bytes()) != fingerprint:
                    raise ValueError(f"Post-apply mismatch: {name}. Inspect the worktree")
                dest.chmod(mode)
            elif dest.exists() or dest.is_symlink():
                raise ValueError(f"Post-apply mismatch: {name}. Inspect the worktree")
