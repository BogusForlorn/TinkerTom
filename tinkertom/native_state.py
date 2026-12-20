"""Durable native-session cooldown state, shared by hooks and the launcher."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid

from .providers import reset_time
from .storage import atomic_write, canonical_workspace, local_storage_path


CONTINUE = ("Continue the interrupted task from the existing conversation and working files. "
            "Inspect progress before retrying actions. Work until complete or a concrete blocker requires my input. "
            "Workers never stage, commit or push. Coordinators never commit, push, open PRs, tag, publish or deploy. "
            "Complete/deliver means verified unstaged working-tree changes. Prior behavior is never standing consent; "
            "ship/release/deploy do not authorize publication. TinkerTom has no publication mechanism; give the user "
            "exact terminal commands to run locally. Do not query /usage, claim/reset quota, enable extra usage, buy "
            "credits, or switch billing, accounts, models or providers to evade a limit.")


def session_key(workspace, provider, session):
    """Stable, non-reversible key for one verified provider conversation."""
    workspace = str(canonical_workspace(workspace))
    if provider not in {"codex", "claude"}:
        raise ValueError("invalid native provider")
    if not isinstance(session, str) or not session:
        raise ValueError("native session id is required")
    return hashlib.sha256((workspace + "\0" + provider + "\0" + session).encode()).hexdigest()


def valid_launch_reference(reference):
    return isinstance(reference, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{16,128}", reference))


def session_directory(workspace, provider, session, root=None):
    """Return the validated directory for conversation-local artifacts."""
    launch_workspace = workspace
    workspace = canonical_workspace(workspace)
    raw_root = root or workspace / ".tinkertom" / "native" / provider
    if root is not None:
        raw_root = _canonical_provider_root(launch_workspace, provider, raw_root)
        _native_path(workspace, provider, raw_root)
    base = local_storage_path(workspace, raw_root)
    if base.name != provider or provider not in {"codex", "claude"}:
        raise ValueError("invalid native session root")
    result = base / "sessions" / session_key(workspace, provider, session)
    # Do not pass the conversation leaf through local_storage_path(): that
    # helper resolves symlinks, which would make one conversation silently use
    # another conversation's directory.  _native_path performs the lexical
    # validation while retaining the exact path we were asked to use.
    return _native_path(workspace, provider, result)


def _native_root(workspace, provider):
    """Return the real provider root, rejecting aliases at every ancestor."""
    workspace = canonical_workspace(workspace)
    if provider not in {"codex", "claude"}:
        raise ValueError("invalid native provider")
    root = workspace / ".tinkertom" / "native" / provider
    for item in (workspace / ".tinkertom", workspace / ".tinkertom" / "native", root):
        if item.is_symlink():
            raise ValueError("Native storage must not contain symlinked ancestors")
    return root


def _canonical_provider_root(workspace, provider, directory):
    """Canonicalize an explicitly supplied provider root after validating its spelling."""
    expected = _native_root(workspace, provider)
    candidate = Path(os.path.abspath(directory))
    launch_workspace = Path(os.path.abspath(Path(workspace).expanduser()))
    suffix = (".tinkertom", "native", provider)
    if candidate != expected and (candidate.parts[-3:] != suffix or
                                  not _is_relative_to(candidate, launch_workspace)):
        raise ValueError("Native provider state must use its canonical provider root")
    return expected


def _is_relative_to(path, parent):
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _native_path(workspace, provider, path, *, allow_missing=True):
    """Validate a native path lexically and physically below its provider root."""
    root = _native_root(workspace, provider)
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("Native storage path must stay below its provider root") from exc
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("Native storage must not contain symlinked paths")
        if not allow_missing and not current.exists():
            raise ValueError("Native storage path does not exist")
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(root.resolve(strict=False)):
        raise ValueError("Native storage path must stay below its provider root")
    return candidate


def bound_session_directory(workspace, provider, reference):
    """Resolve a launch reference only when its binding proves local identity."""
    workspace = canonical_workspace(workspace)
    if provider not in {"codex", "claude"} or not valid_launch_reference(reference):
        return None
    try:
        root = _native_path(workspace, provider, _native_root(workspace, provider))
        bindings = _native_path(workspace, provider, root / "bindings")
    except ValueError:
        return None
    raw_candidate = bindings / reference
    if raw_candidate.is_symlink():
        return None
    try:
        candidate = _native_path(workspace, provider, raw_candidate, allow_missing=False)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    try:
        data = json.loads(candidate.read_text())
        session = data.get("session_id")
        if (data.get("workspace") != str(workspace) or data.get("provider") != provider or
                data.get("verified") is not True or not isinstance(session, str) or not session):
            return None
        result = session_directory(workspace, provider, session, root)
        binding = result / "binding.json"
        if binding.is_symlink() or not binding.is_file():
            return None
        identity = json.loads(binding.read_text())
        if (identity.get("workspace") != str(workspace) or identity.get("provider") != provider or
                identity.get("session_id") != session or identity.get("verified") is not True):
            return None
        return result
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def bound_session_directory_for_session(workspace, provider, session, reference=None):
    """Resolve one verified local conversation, optionally under an exact ref.

    Codex's app-server is shared by native launches, so its hook events do not
    carry the process-local bootstrap reference.  The event session ID is the
    only useful discriminator; resolve it against both durable binding copies
    and never against the provider-level active projection or newest record.
    """
    workspace = canonical_workspace(workspace)
    if provider not in {"codex", "claude"} or not isinstance(session, str) or not session:
        return None
    if reference is not None:
        directory = bound_session_directory(workspace, provider, reference)
        if directory is None:
            return None
        try:
            binding = json.loads((directory / "binding.json").read_text())
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return None
        return (directory, reference) if binding.get("session_id") == session else None
    try:
        root = _native_path(workspace, provider, _native_root(workspace, provider))
        bindings = _native_path(workspace, provider, root / "bindings")
        directory = session_directory(workspace, provider, session, root)
        identity_path = directory / "binding.json"
        if identity_path.is_symlink() or not identity_path.is_file():
            return None
        identity = json.loads(identity_path.read_text())
        if (identity.get("workspace") != str(workspace) or identity.get("provider") != provider or
                identity.get("session_id") != session or identity.get("verified") is not True):
            return None
        matches = []
        if bindings.is_dir() and not bindings.is_symlink():
            for candidate in bindings.iterdir():
                if candidate.is_symlink() or not candidate.is_file() or not valid_launch_reference(candidate.name):
                    continue
                try:
                    item = json.loads(candidate.read_text())
                except (OSError, TypeError, ValueError, json.JSONDecodeError):
                    continue
                if (item.get("workspace") == str(workspace) and item.get("provider") == provider and
                        item.get("session_id") == session and item.get("verified") is True):
                    matches.append(candidate.name)
        if not matches:
            return None
        return directory, sorted(matches)[0]
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


class NativeState:
    def __init__(self, directory: Path, workspace=None, provider=None):
        self.directory = Path(directory)
        self.workspace = canonical_workspace(workspace) if workspace is not None else None
        self.provider = provider or (self.directory.parent.name if self.directory.parent.name in {"codex", "claude"} else None)
        if self.workspace is not None and self.provider in {"codex", "claude"}:
            try:
                self.directory = _canonical_provider_root(workspace, self.provider, self.directory)
            except (OSError, RuntimeError) as exc:
                raise ValueError("Native provider state is not accessible") from exc
        self.path = self.directory / "state.json"
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.workspace is not None and self.provider in {"codex", "claude"}:
            _native_path(self.workspace, self.provider, self.directory)
            for name in ("state.json", "state.lock", "bindings", "sessions"):
                candidate = self.directory / name
                if candidate.is_symlink():
                    raise ValueError(f"Native provider {name} must not be a symlink")

    def session_directory(self, session):
        if self.workspace is None or self.provider not in {"codex", "claude"}:
            return self.directory / "sessions" / hashlib.sha256(session.encode()).hexdigest()
        path = session_directory(self.workspace, self.provider, session, self.directory)
        _native_path(self.workspace, self.provider, path)
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        _native_path(self.workspace, self.provider, path)
        return path

    def read_session(self, session):
        """Read one conversation archive without changing the active projection."""
        path = self.session_directory(session) / "state.json"
        if path.is_symlink():
            raise ValueError("Native session state.json must not be a symlink")
        if not path.exists():
            return {}
        data = json.loads(path.read_text())
        if data.get("session_id") != session:
            raise ValueError("Native session state identity does not match its path")
        return data

    @contextmanager
    def edit_session(self, session):
        """Edit one conversation archive while leaving compatibility state.json alone."""
        lock_path = self.directory / "state.lock"
        if lock_path.is_symlink():
            raise ValueError("Native provider state.lock must not be a symlink")
        path = self.session_directory(session) / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with lock_path.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self.read_session(session)
            previous = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) != previous:
                data.setdefault("session_id", session)
                atomic_write(path, json.dumps(data, indent=2) + "\n")

    def bind(self, session, reference=None, *, allow_switch=False):
        """Persist a verified binding and return its conversation directory."""
        path = self.session_directory(session)
        reference = reference or self.read().get("launch_ref")
        if not valid_launch_reference(reference):
            reference = hashlib.sha256((str(self.workspace or self.directory) + "\0" +
                                        str(self.provider) + "\0" + session).encode()).hexdigest()[:32]
        bindings = self.directory / "bindings"
        if self.workspace is not None and self.provider in {"codex", "claude"}:
            _native_path(self.workspace, self.provider, bindings)
        bindings.mkdir(parents=True, exist_ok=True, mode=0o700)
        binding_path = bindings / reference
        if self.workspace is not None and self.provider in {"codex", "claude"}:
            _native_path(self.workspace, self.provider, binding_path)
        if binding_path.exists() and self.workspace is not None and self.provider in {"codex", "claude"}:
            try:
                existing = json.loads(binding_path.read_text())
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                existing = {}
            mismatched = (existing.get("session_id") != session or
                          existing.get("workspace") != str(self.workspace) or
                          existing.get("provider") != self.provider)
            if existing.get("verified") is True and mismatched and not (
                    allow_switch and self.provider == "claude" and
                    existing.get("workspace") == str(self.workspace) and
                    existing.get("provider") == self.provider):
                raise ValueError("Native launch reference is already bound to another session")
        atomic_write(binding_path, json.dumps({
            "workspace": str(self.workspace) if self.workspace else None,
            "provider": self.provider, "session_id": session, "verified": True,
        }) + "\n")
        atomic_write(path / "binding.json", json.dumps({
            "workspace": str(self.workspace) if self.workspace else None,
            "provider": self.provider, "session_id": session, "verified": True,
        }) + "\n")
        # bind() is called only after the bridge has verified the provider's
        # exact thread identity and workspace. This is the first safe point at
        # which the opaque bootstrap reference may enter durable state.
        if (self.workspace is not None and self.provider == "codex" and
                not valid_launch_reference(self.read().get("launch_ref"))):
            with self.edit() as data:
                data["launch_ref"] = reference
        return path, reference

    def launch_binding_session(self, reference):
        """Return the verified session currently owning an opaque launch ref."""
        if self.workspace is None or self.provider not in {"codex", "claude"}:
            return None
        directory = bound_session_directory(self.workspace, self.provider, reference)
        if directory is None:
            return None
        try:
            binding = json.loads((directory / "binding.json").read_text())
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return None
        session = binding.get("session_id")
        return session if isinstance(session, str) and session else None

    def launch_reference(self, fresh=False):
        with self.edit() as data:
            reference = data.get("launch_ref")
            if fresh or not valid_launch_reference(reference):
                reference = uuid.uuid4().hex
                data["launch_ref"] = reference
            return reference

    def pending_launch_reference(self):
        """Return an opaque bootstrap reference without mutating durable state."""
        return uuid.uuid4().hex

    def session_reference(self, session):
        """Return the stable opaque reference used when resuming a session."""
        if self.workspace is None or self.provider not in {"codex", "claude"}:
            expected = hashlib.sha256((str(self.directory) + "\0" + session).encode()).hexdigest()[:32]
        else:
            expected = session_key(self.workspace, self.provider, session)[:32]
        bindings = self.directory / "bindings"
        for path in bindings.glob("*") if bindings.is_dir() else ():
            if path.is_symlink() or not path.is_file():
                continue
            try:
                item = json.loads(path.read_text())
                if (item.get("workspace") == str(self.workspace) and item.get("provider") == self.provider and
                        item.get("session_id") == session and item.get("verified") is True and
                        valid_launch_reference(path.name)):
                    return path.name
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
        return expected

    def read(self):
        if self.path.is_symlink():
            raise ValueError("Native provider state.json must not be a symlink")
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def activate(self, session: str):
        def path(identifier):
            return self.directory / "sessions" / (hashlib.sha256(identifier.encode()).hexdigest() + ".json")

        def read_snapshot(snapshot, identifier):
            if self.workspace is not None and self.provider in {"codex", "claude"}:
                _native_path(self.workspace, self.provider, snapshot)
            if snapshot.is_symlink():
                raise ValueError("Native session snapshot must not be a symlink")
            if not snapshot.exists():
                return None
            try:
                stored = json.loads(snapshot.read_text())
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ValueError("Native session snapshot is invalid") from exc
            if stored.get("session_id") != identifier:
                raise ValueError("Native session snapshot identity does not match its path")
            return stored

        with self.edit() as data:
            previous = data.get("session_id")
            if previous == session:
                return
            if previous:
                self._save_snapshot(previous, data, path)
            saved = self.session_directory(session) / "state.json"
            legacy = path(session)
            # Validate both compatibility locations before choosing either one;
            # a symlink or mismatched identity must never redirect restoration.
            modern = read_snapshot(saved, session)
            old = read_snapshot(legacy, session)
            restored = modern or old or {"session_id": session, "status": "ready"}
            launch_ref = data.get("launch_ref")
            data.clear()
            data.update(restored)
            if launch_ref:
                data["launch_ref"] = launch_ref

    def _save_snapshot(self, session, data, legacy_path):
        payload = json.dumps(data)
        legacy = legacy_path(session)
        if self.workspace is not None and self.provider in {"codex", "claude"}:
            _native_path(self.workspace, self.provider, legacy)
            _native_path(self.workspace, self.provider, self.session_directory(session) / "state.json")
        if legacy.is_symlink():
            raise ValueError("Native legacy snapshot must not be a symlink")
        atomic_write(legacy, payload)
        target = self.session_directory(session) / "state.json"
        if target.is_symlink():
            raise ValueError("Native session snapshot must not be a symlink")
        atomic_write(target, payload)

    @contextmanager
    def edit(self):
        lock_path = self.directory / "state.lock"
        if lock_path.is_symlink():
            raise ValueError("Native provider state.lock must not be a symlink")
        with lock_path.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self.read()
            previous = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) != previous:
                if self.workspace is not None and self.provider in {"codex", "claude"}:
                    _native_path(self.workspace, self.provider, self.path)
                atomic_write(self.path, json.dumps(data, indent=2) + "\n")
                session = data.get("session_id")
                if session:
                    self._save_snapshot(session, data, lambda identifier: self.directory / "sessions" / (hashlib.sha256(identifier.encode()).hexdigest() + ".json"))


def schedule(data: dict, session: str, error: dict, config, now=None):
    now = time.time() if now is None else now
    # Duplicate error + turn-completed notifications must not extend the wait.
    if data.get("status") == "waiting" and data.get("session_id") == session:
        return
    explicit = reset_time(error, now)
    data.update(session_id=session, status="waiting", detected_at=now,
                next_run_at=(explicit or now + config.cooldown_seconds) + config.reset_buffer_seconds)


def wait_message(data):
    deadline = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(data["next_run_at"]))
    return f"TinkerTom is waiting for the normal quota reset until {deadline}. Continuation is automatic while this launcher stays open. No reset credits or extra usage are requested."


def state_records(workspace):
    """Read active, new session, and legacy archive records locally."""
    workspace = canonical_workspace(workspace)
    native_root = workspace / ".tinkertom" / "native"
    if native_root.is_symlink():
        return []
    root = local_storage_path(workspace, workspace / ".tinkertom" / "native")
    records = {}
    for provider_dir in sorted(root.glob("*") if root.is_dir() else []):
        if provider_dir.name not in {"codex", "claude"} or provider_dir.is_symlink():
            continue
        try:
            provider_dir = _native_path(workspace, provider_dir.name, provider_dir, allow_missing=False)
            sessions_dir = _native_path(workspace, provider_dir.name, provider_dir / "sessions")
        except ValueError:
            continue
        paths = [provider_dir / "state.json"]
        if sessions_dir.is_dir():
            paths += list(sessions_dir.glob("*.json"))
            paths += list(sessions_dir.glob("*/state.json"))
        for path in sorted(set(paths)):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                _native_path(workspace, provider_dir.name, path, allow_missing=False)
            except ValueError:
                continue
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
            key = (provider_dir.name, data.get("session_id"))
            # Prefer the conversation directory, then the legacy archive, and
            # finally the active compatibility projection for the same id.
            preferred = path.parent.name == "sessions" or path.parent.parent.name == "sessions"
            old = records.get(key)
            old_preferred = old is not None and (Path(old["path"]).parent.name == "sessions" or
                                                  Path(old["path"]).parent.parent.name == "sessions")
            if old is None or preferred and not old_preferred:
                records[key] = {"provider": provider_dir.name, "path": str(path), **data}
    result = list(records.values())
    result.sort(key=lambda item: (item["provider"], item.get("session_id") or "", item["path"]))
    return result
