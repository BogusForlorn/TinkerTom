"""Atomic task records and a workspace-wide single-writer lease (POSIX)."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid


_CONTEXT_PATH_KEYS = ("TINKERTOM_CONFIG_PATH", "TINKERTOM_NATIVE_DIR", "TINKERTOM_TASK_DIR")
_CONTEXT_VALUE_KEYS = ("TINKERTOM_PROVIDER", "TINKERTOM_PROFILE", "TINKERTOM_HELPER",
                       "TINKERTOM_MANAGED", "TINKERTOM_ATTEMPT", "TINKERTOM_RTK",
                       "TINKERTOM_HEADROOM", "TINKERTOM_COMMAND_COMPRESSION",
                       "TINKERTOM_SESSION_REF", "TINKERTOM_SESSION_UNRESOLVED")


def canonical_workspace(workspace: Path | str) -> Path:
    """Return the real project directory used for all project-local state."""
    path = Path(workspace).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"Workspace does not exist: {path}")
    return path


def local_storage_path(workspace: Path | str, path: Path | str | None = None) -> Path:
    """Validate a path below the workspace's real, local .tinkertom directory.

    A .tinkertom symlink which escapes the project is deliberately rejected. This
    is used for inherited routing variables as well as explicit bootstrap paths.
    """
    workspace = canonical_workspace(workspace)
    root = workspace / ".tinkertom"
    real_root = root.resolve()
    if not real_root.is_relative_to(workspace) or real_root != root:
        raise ValueError("Workspace .tinkertom directory must be local to the workspace")
    candidate = root if path is None else Path(path)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    candidate = candidate.resolve()
    if not candidate.is_relative_to(real_root):
        raise ValueError("Path must stay under the workspace .tinkertom directory")
    return candidate


def sanitize_context(workspace: Path | str) -> bool:
    """Drop inherited TinkerTom context when its routing paths are foreign.

    A process with no path context is left alone for compatibility with direct
    CLI use. Once a path context is present, all of it must resolve locally;
    otherwise provider, profile, helper and optimizer flags are one stale
    context and must not leak into this workspace.
    """
    workspace = canonical_workspace(workspace)
    paths = [os.environ[key] for key in _CONTEXT_PATH_KEYS if os.environ.get(key)]
    if not paths:
        # Direct CLI invocations may intentionally provide provider/profile
        # without a legacy directory; there is no foreign path to invalidate.
        return True
    trusted = True
    for value in paths:
        try:
            local_storage_path(workspace, value)
        except ValueError:
            trusted = False
            break
    if not trusted:
        for key in (*_CONTEXT_PATH_KEYS, *_CONTEXT_VALUE_KEYS):
            os.environ.pop(key, None)
        return False
    return True


def workspace_path(workspace: Path | str, path: Path | str) -> Path:
    """Resolve a project artifact and reject cross-workspace symlinks."""
    workspace = canonical_workspace(workspace)
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    candidate = candidate.resolve()
    if not candidate.is_relative_to(workspace):
        raise ValueError("Path must stay inside the workspace")
    return candidate


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


class Store:
    def __init__(self, workspace: Path):
        self.workspace = canonical_workspace(workspace)
        self.root = local_storage_path(self.workspace)
        self.root.mkdir(mode=0o700, exist_ok=True)

    def task_dir(self, task_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{12}", task_id):
            raise ValueError("Task ID must be the 12-character ID returned by start")
        path = self.root / "tasks" / task_id
        # Keep the task directory itself owned by this task.  Resolving it here
        # would otherwise silently turn a task-directory alias into another
        # task's storage.
        for ancestor in (self.root / "tasks", path):
            if ancestor.is_symlink():
                raise ValueError(f"Task directory path must not contain a symlink: {ancestor}")
        return local_storage_path(self.workspace, path)

    def validate_task_artifacts(self, task_id: str) -> None:
        """Reject symlinked paths anywhere in a task's artifact subtree.

        Task artifacts are all supervisor-owned.  In particular, do not let an
        ``attempts`` directory or a checkpoint/log leaf redirect provider or
        verifier output into another task (or another workspace).  Regular
        pre-existing files remain untouched.
        """
        directory = self.task_dir(task_id)
        if directory.is_symlink():
            raise ValueError(f"Task directory must not be a symlink: {directory}")
        if not directory.exists():
            raise ValueError(f"Task directory does not exist: {directory}")
        for current, directories, files in os.walk(directory, followlinks=False):
            current_path = Path(current)
            for name in (*directories, *files):
                path = current_path / name
                if path.is_symlink():
                    raise ValueError(f"Task artifact must not be a symlink: {path}")

    def load(self, task_id: str) -> dict:
        return json.loads(local_storage_path(self.workspace, self.task_dir(task_id) / "state.json").read_text())

    def save(self, state: dict) -> None:
        state["updated_at"] = time.time()
        atomic_write(local_storage_path(self.workspace, self.task_dir(state["id"]) / "state.json"), json.dumps(state, indent=2) + "\n")

    def create(self, objective: str, config: dict, session: str | None = None) -> dict:
        task_id = uuid.uuid4().hex[:12]
        self.task_dir(task_id).mkdir(parents=True, mode=0o700)
        state = {
            "id": task_id, "workspace": str(self.workspace), "objective": objective,
            "config": config, "provider": config["provider"], "session_id": session,
            "status": "pending", "created_at": time.time(), "attempts": 0,
            "turns": 0, "session_turns": 0, "next_run_at": None,
            "failure_count": 0, "stall_count": 0, "last_progress": None,
            "feedback": "", "usage": {}, "runner_pid": None,
        }
        self.save(state)
        atomic_write(self.task_dir(task_id) / "checkpoint.md", "No milestones completed yet.\n")
        return state

    def event(self, task_id: str, event: str, **fields) -> None:
        path = local_storage_path(self.workspace, self.task_dir(task_id) / "events.jsonl")
        with path.open("a") as stream:
            stream.write(json.dumps({"at": time.time(), "event": event, **fields}) + "\n")

    def tasks(self) -> list[dict]:
        tasks = local_storage_path(self.workspace, self.root / "tasks")
        return [json.loads(local_storage_path(self.workspace, path).read_text())
                for path in sorted(tasks.glob("*/state.json"))]

    @contextmanager
    def mailbox(self, task_id: str):
        with local_storage_path(self.workspace, self.task_dir(task_id) / "mailbox.lock").open("a+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def send(self, task_id: str, message: str) -> str:
        if not message.strip():
            raise ValueError("Message cannot be empty")
        if len(message) > 32000:
            raise ValueError("Message exceeds 32000 characters; save longer instructions in a file")
        self.load(task_id)
        with self.mailbox(task_id):
            message_id = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"
            atomic_write(local_storage_path(self.workspace, self.task_dir(task_id) / "inbox" / f"{message_id}.json"),
                         json.dumps({"id": message_id, "text": message, "at": time.time()}))
        return message_id

    def pending_messages(self, state: dict) -> list[dict]:
        acknowledged = set(state.get("acknowledged_messages", []))
        inbox = local_storage_path(self.workspace, self.task_dir(state["id"]) / "inbox")
        return [json.loads(local_storage_path(self.workspace, path).read_text()) for path in sorted(inbox.glob("*.json"))
                if path.stem not in acknowledged]

    def active_task(self) -> str | None:
        path = local_storage_path(self.workspace, self.root / "active-task")
        return path.read_text().strip() if path.exists() else None

    @contextmanager
    def lease(self):
        with local_storage_path(self.workspace, self.root / "runner.lock").open("a+") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("A runner already owns this workspace; use a separate worktree for parallel tasks") from exc
            # Closing releases the lease. Do not LOCK_UN: children inherit it, so a
            # supervisor crash cannot allow another runner alongside a living child.
            yield stream.fileno()

    def is_running(self) -> bool:
        try:
            with self.lease():
                return False
        except ValueError:
            return True
