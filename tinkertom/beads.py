"""Bounded local access to the pinned Beads CLI and embedded Dolt store."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from .optimization import suite_environment
from .storage import canonical_workspace, workspace_path


def _beads_prefix(workspace):
    """Return a stable, valid database/issue prefix for first-use workspaces."""
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", canonical_workspace(workspace).name).strip("-")
    if not name:
        name = "project"
    if not (name[0].isalpha() or name[0] == "_"):
        name = "project-" + name
    return name


def _validate_embedded_store(workspace, beads_root):
    """Keep embedded Dolt's database and .dolt tree project-local."""
    store = beads_root / "embeddeddolt"
    store = workspace_path(workspace, store)
    if not store.is_dir():
        return

    store_root = store.resolve()
    pending = [store]
    visited = set()
    while pending:
        directory = workspace_path(workspace, pending.pop())
        if not directory.is_dir():
            continue
        directory = directory.resolve()
        if not directory.is_relative_to(store_root):
            raise ValueError("Embedded Beads storage must stay inside the project")
        if directory in visited:
            continue
        visited.add(directory)
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                resolved = workspace_path(workspace, path)
                if not resolved.is_relative_to(store_root):
                    raise ValueError("Embedded Beads storage must not use a foreign alias")
                if entry.is_dir(follow_symlinks=True):
                    pending.append(resolved)


def beads_environment(workspace):
    workspace = canonical_workspace(workspace)
    beads_path = workspace / ".beads"
    beads_root = workspace_path(workspace, beads_path)
    if beads_root != beads_path:
        raise ValueError("Workspace .beads directory must not be a symlink")
    # These are the fixed bd metadata/data entry points. Resolve them even when
    # absent so a redirected child is rejected before bd can open foreign data.
    for path in (beads_root / "metadata.json", beads_root / "config.yaml",
                 beads_root / "embeddeddolt"):
        workspace_path(workspace, path)
    _validate_embedded_store(workspace, beads_root)
    redirect_path = beads_root / "redirect"
    redirect = workspace_path(workspace, redirect_path)
    if redirect != redirect_path:
        raise ValueError("Beads redirect must not be a symlink")
    if redirect.is_file():
        target_text = redirect.read_text(errors="replace").strip()
        target = None
        for line in target_text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                target = Path(line)
                break
        if target is None:
            target = beads_root
        if not target.is_absolute():
            target = beads_root.parent / target
        target = workspace_path(workspace, target)
        if target != beads_root:
            raise ValueError("Beads redirect must keep the project-local Beads database")
    env = suite_environment()
    # bd has several equivalent routing knobs across releases. Clear all
    # inherited Beads/Dolt routing first so none can select shared/server data.
    for key in list(env):
        if key.startswith(("BEADS_", "BD_", "DOLT_")):
            del env[key]
    env.update(BD_NON_INTERACTIVE="1", BEADS_DIR=str(beads_root), BEADS_ACTOR="tinkertom")
    return env


@contextmanager
def local_lock(workspace, name):
    workspace = canonical_workspace(workspace)
    directory = workspace_path(workspace, workspace / ".tinkertom")
    directory.mkdir(exist_ok=True, mode=0o700)
    lock_path = workspace_path(workspace, directory / name)
    with lock_path.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def bead_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}", value):
        raise ValueError("Supply an explicit Beads issue ID")
    return value


def text_arg(args, key, limit=16000):
    value = args.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{key} must contain 1..{limit} characters")
    return value


def beads_call(workspace: Path, args: dict):
    workspace = canonical_workspace(workspace)
    env = beads_environment(workspace)
    binary = shutil.which("bd", path=env["PATH"])
    if not binary:
        raise ValueError("Beads is missing. Run scripts/install-tools.py with the suite Python.")
    action = args.get("action", "ready")
    limit = args.get("limit", 20)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1..100")
    if action in {"init", "ready", "list", "recall"}:
        command = (["recall", bead_id(args["key"])] if args.get("key") else ["memories"]) if action == "recall" else [action]
        if action in {"ready", "list"}:
            command += ["--limit", str(limit)]
    elif action == "create":
        command = ["create", "--title", text_arg(args, "title", 300), "--type", "task"]
        if args.get("description"):
            command += ["--description", text_arg(args, "description")]
    elif action in {"show", "claim", "close", "update"}:
        command = ["update" if action in {"claim", "update"} else action, bead_id(args.get("id"))]
        if action == "claim":
            command.append("--claim")
        elif action == "update":
            status = args.get("status")
            if status not in {"open", "in_progress", "blocked", "deferred"}:
                raise ValueError("status must be open, in_progress, blocked or deferred")
            command += ["--status", status]
            if args.get("notes"):
                command += ["--append-notes", text_arg(args, "notes")]
        elif action == "close":
            command += ["--reason", text_arg(args, "notes") if args.get("notes") else "Verified by the coordinator"]
    elif action == "depend":
        command = ["dep", "add", bead_id(args.get("id")), bead_id(args.get("depends_on"))]
    elif action == "remember":
        notes = text_arg(args, "notes")
        key = bead_id(args["key"]) if args.get("key") else "tt-" + hashlib.sha256(notes.encode()).hexdigest()[:12]
        command = ["remember", "--key", key, "--", notes]
    else:
        raise ValueError(f"Unsupported Beads action: {action}")
    with local_lock(workspace, "beads.lock"):
        def execute(argv):
            result = subprocess.run([binary, "--sandbox", "--json", *argv], cwd=workspace, env=env,
                                    capture_output=True, text=True, timeout=60)
            if result.returncode:
                raise ValueError("Beads: " + (result.stderr or result.stdout)[-3000:])
            return result.stdout
        if not (workspace / ".beads/metadata.json").exists():
            execute(["init", "--prefix", _beads_prefix(workspace), "--stealth", "--skip-agents",
                     "--skip-hooks", "--non-interactive", "--quiet"])
        output = json.dumps({"initialized": True, "directory": str(workspace / ".beads")}) if action == "init" else execute(command)
    if len(output) > 24000:
        output = output[:24000] + "\n[Truncated; narrow the query or use bd show ID.]"
    return output, False


def append_bead_notes(workspace: Path, issue_id: str, notes: str):
    """Internal notes-only mutation; deliberately cannot change issue status."""
    workspace = canonical_workspace(workspace)
    env = beads_environment(workspace)
    binary = shutil.which("bd", path=env["PATH"])
    if not binary:
        raise ValueError("Beads is missing. Run scripts/install-tools.py with the suite Python.")
    with local_lock(workspace, "beads.lock"):
        result = subprocess.run([binary, "--sandbox", "--json", "update", bead_id(issue_id),
                                 "--append-notes", text_arg({"notes": notes}, "notes")],
                                cwd=workspace, env=env, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise ValueError("Beads: " + (result.stderr or result.stdout)[-3000:])
    return result.stdout
