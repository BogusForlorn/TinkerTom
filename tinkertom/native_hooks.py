"""Claude native lifecycle hooks; deadlines live outside the model process."""
import json
import os
from pathlib import Path
import sys
import time

from .codex_proxy import CLAUDE_POLICY, coordinator_policy, INSTRUCTIONS
from .config import Config
from .hooks import rewrite_event
from .handover import handover_context
from .native_state import NativeState, schedule, valid_launch_reference, wait_message
from .storage import atomic_write
from .native import _claude_transcript_identity, _claude_transcript_path


def _workspace_for(state, explicit=None):
    if explicit:
        return Path(explicit).expanduser().resolve()
    directory = state.directory
    if (directory.parent.name == "native" and directory.parent.parent.name == ".tinkertom"):
        return directory.parent.parent.parent.resolve()
    return None


def _transcript_identity(path, workspace, session):
    return _claude_transcript_identity(path, workspace, session)


def _claude_transcript_path_for_fork(event, workspace, session):
    """Validate the reported destination path before Claude creates it."""
    path = event.get("transcript_path")
    if not isinstance(path, str) or not path:
        return None
    # A local project path is not enough: the destination filename is Claude's
    # session identity, and accepting another UUID would bind the wrong child.
    filename = Path(path).name
    if filename != f"{session}.jsonl":
        return None
    return _claude_transcript_path(workspace, path, allow_missing=True)


def _session_identity(event, state, workspace, provider):
    """Return (verified, reason) without trusting cwd alone for a resume."""
    kind = event.get("hook_event_name")
    source = event.get("source")
    cwd = event.get("cwd")
    cwd_ok = cwd is not None
    if cwd is not None:
        if not isinstance(cwd, str):
            return False, "Claude supplied an invalid session cwd"
        try:
            if Path(cwd).expanduser().resolve() != workspace:
                return False, "This Claude session belongs to a different workspace"
        except OSError:
            return False, "Claude session cwd could not be verified"
    session = event.get("session_id")
    transcript_path = event.get("transcript_path")
    # Claude's actual JSONL schema uses camelCase ``sessionId``.  Do not let a
    # foreign or hand-written transcript using the old snake_case spelling
    # become provenance for a native resume.
    transcript_ok = _claude_transcript_identity(transcript_path, workspace, session)
    old = state.read()
    stable = (old.get("session_id") == event.get("session_id") and
              old.get("identity", {}).get("workspace") == str(workspace) and
              old.get("identity", {}).get("provider") == provider and
              old.get("identity", {}).get("verified") is True)
    expected = os.environ.get("TINKERTOM_NATIVE_EXPECTED_SESSION")
    expected_mode = os.environ.get("TINKERTOM_NATIVE_EXPECTED_MODE")
    fork_destination_ok = False
    if expected_mode == "resume":
        launch_verified = os.environ.get("TINKERTOM_NATIVE_EXPECTED_VERIFIED") == "1"
        if expected != session or not (transcript_ok or stable or launch_verified):
            return False, "This Claude resume is not the verified local session selected at launch"
    if expected_mode == "picker" and not (transcript_ok or stable):
        return False, "Claude's session picker did not provide verifiable local transcript provenance"
    if expected_mode == "fork":
        # Only SessionStart carries the fork provenance. Claude's following
        # hooks describe the already-bound child and omit source entirely.
        if kind != "SessionStart":
            identity = old.get("identity") or {}
            if not (stable and identity.get("launch_mode") == "fork" and
                    identity.get("destination_session") == session and
                    identity.get("requested_source") == expected):
                return False, "This Claude fork event is not from the verified active destination session"
            return True, ""
        # Claude reports a fork as a resume-like SessionStart, but it must
        # still identify the requested parent and produce a distinct local
        # destination transcript.
        if source not in {"resume", "fork"}:
            return False, "Claude fork did not report the requested resume source"
        if expected and session == expected:
            return False, "Claude fork returned its parent session instead of a new local identity"
        expected_source = os.environ.get("TINKERTOM_NATIVE_EXPECTED_SOURCE")
        if (not isinstance(expected, str) or not isinstance(expected_source, str) or
                expected_source != expected or
                not _claude_transcript_identity(None, workspace, expected_source)):
            return False, "Claude fork did not preserve the verified resume source"
        destination = _claude_transcript_path_for_fork(event, workspace, session)
        fork_destination_ok = (destination is not None and
                               not Path(destination).exists())
        if not cwd_ok and not (transcript_ok or fork_destination_ok):
            return False, "Claude fork session workspace identity is unavailable"
        if not transcript_ok and not fork_destination_ok:
            return False, "Claude fork destination is not a verified local transcript"
    if expected_mode == "new" and expected != session:
        return False, "Claude returned a session different from the requested local session ID"
    if source in {"resume", "fork"} and not (transcript_ok or stable or fork_destination_ok):
        return False, "This resumed Claude session could not be verified as local"
    if cwd is not None or transcript_ok:
        return True, ""
    # Existing pre-guard sessions have no provenance fields. Keep their exact
    # lifecycle compatible, while a new explicit startup without cwd remains
    # diagnosable rather than being treated as a resume.
    if source is None:
        return True, ""
    return False, "Claude session workspace identity is unavailable"


def _guard_path(state, launch_ref=None):
    """Return the guard owned by this launch, never a different child."""
    if valid_launch_reference(launch_ref):
        directory = state.directory / "session-guards"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        return directory / launch_ref
    return state.directory / "session-guard.json"


def _guard(state, session, verified, reason="", launch_ref=None):
    # Current supervised launches always carry a valid child capability. Do
    # not let an unbound/legacy hook write a global rejection that a later
    # child could mistake for its own.
    if not valid_launch_reference(launch_ref):
        return
    atomic_write(_guard_path(state, launch_ref), json.dumps({
        "session_id": session, "launch_ref": launch_ref,
        "verified": verified, "reason": reason,
    }))


def _launch_reference(event, state, session, verified):
    """Validate the child-specific reference before a SessionStart can bind."""
    reference = os.environ.get("TINKERTOM_SESSION_REF")
    if not reference:
        return None, True, ""
    if not valid_launch_reference(reference):
        return reference, False, "This native process has an invalid launch reference"
    owner = state.launch_binding_session(reference)
    if owner is None or (owner == session and
                         state.read().get("session_id") in {None, session}):
        return reference, True, ""
    # Claude may intentionally switch its local conversation in-process. The
    # old owner must still be the active state and the provider must have
    # verified the new SessionStart before the opaque ref is moved.
    intentional = (event.get("source") in {"resume", "clear"} and
                   state.read().get("session_id") == owner and verified)
    if intentional:
        return reference, True, ""
    return reference, False, "This native launch reference belongs to another local session"


def handle(event, state, config, workspace=None, provider="claude"):
    kind, session = event.get("hook_event_name"), event.get("session_id")
    workspace = _workspace_for(state, workspace)
    verified, identity_reason = (False, "Native session workspace is unavailable")
    launch_ref = os.environ.get("TINKERTOM_SESSION_REF")
    if workspace is not None and isinstance(session, str) and session:
        if kind in {"SessionStart", "UserPromptSubmit", "PreToolUse"}:
            verified, identity_reason = _session_identity(event, state, workspace, provider)
        else:
            # Background lifecycle events are scoped by the stored session ID;
            # they do not carry Claude's SessionStart provenance fields.
            verified, identity_reason = True, ""
        try:
            guard = json.loads(_guard_path(state, launch_ref).read_text())
            if guard.get("session_id") == session and guard.get("verified") is False:
                verified, identity_reason = False, guard.get("reason") or "Native session identity is unverified"
        except (OSError, ValueError, TypeError):
            pass
    if kind == "SessionStart" and verified and isinstance(session, str) and session:
        launch_ref, reference_ok, reference_reason = _launch_reference(event, state, session, verified)
        if not reference_ok:
            verified, identity_reason = False, reference_reason
    if kind == "PreToolUse":
        if not verified:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": identity_reason or "Native session identity is unverified"}}
        return rewrite_event(event)
    # Subagent hooks may rewrite Bash, but must not mutate supervisor state.
    if event.get("agent_id"):
        return None
    if not isinstance(session, str) or not session:
        return None
    if kind == "SessionStart":
        if not verified:
            _guard(state, session, False, identity_reason, launch_ref)
            return {"hookSpecificOutput": {"hookEventName": "SessionStart",
                    "additionalContext": "TinkerTom could not verify this Claude session belongs to the current local workspace. "
                                         + (identity_reason or "Do not continue until the session is restarted in the project.")}}
        _guard(state, session, True, launch_ref=launch_ref)
        if hasattr(state, "bind"):
            try:
                allow_switch = (event.get("source") in {"resume", "clear"} and
                                launch_ref is not None)
                state.bind(session, launch_ref, allow_switch=allow_switch)
            except (OSError, TypeError, ValueError):
                reason = "This native launch reference could not be bound safely"
                _guard(state, session, False, reason, launch_ref)
                return {"hookSpecificOutput": {"hookEventName": "SessionStart",
                        "additionalContext": "TinkerTom could not bind this Claude session safely. " + reason}}
        state.activate(session)
    elif not verified:
        if kind == "UserPromptSubmit":
            return {"decision": "block", "reason": identity_reason or "Native session identity is unverified"}
        return None
    with state.edit() as data:
        if kind == "SessionStart":
            if any(event.get(key) is not None for key in ("cwd", "transcript_path", "source")):
                data["identity"] = {"workspace": str(workspace), "provider": provider, "verified": True}
                if os.environ.get("TINKERTOM_NATIVE_EXPECTED_MODE") == "fork":
                    data["identity"].update({
                        "launch_mode": "fork",
                        "requested_source": os.environ.get("TINKERTOM_NATIVE_EXPECTED_SOURCE"),
                        "destination_session": session,
                        "source": event.get("source"),
                    })
            directory = state.directory
            workspace = (directory.parents[2]
                         if len(directory.parents) >= 3
                         and directory.parent.name == "native"
                         and directory.parent.parent.name == ".tinkertom"
                         else None)
            context = handover_context(workspace, "claude") if workspace is not None else ""
            return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": INSTRUCTIONS + coordinator_policy(config.coordinator_edits) + CLAUDE_POLICY + context}}
        if data.get("session_id") != session:
            return None  # Never let subagents or stale hooks schedule the main UI.
        if kind == "PostCompact" and data.get("status") == "waiting":
            pending = data.get("pending_prompts") or []
            if not pending:
                data.update(status="ready", pending_prompts=[])
                for key in ("detected_at", "next_run_at", "recovery_reason"):
                    data.pop(key, None)
            elif data.get("recovery_reason") != "post_compact":
                data.update(next_run_at=time.time(), recovery_reason="post_compact")
        elif kind == "StopFailure" and event.get("error") != "rate_limit":
            if data.get("status") in {"waiting", "resuming"} and not data.get("pending_prompts"):
                data.update(status="ready", pending_prompts=[])
                for key in ("detected_at", "next_run_at", "recovery_reason"):
                    data.pop(key, None)
        if kind == "StopFailure" and event.get("error") == "rate_limit":
            schedule(data, session, event, config)
        elif kind == "UserPromptSubmit" and data.get("status") == "waiting":
            pending = data.setdefault("pending_prompts", [])
            prompt = event.get("prompt", "")
            if sum(map(len, pending)) + len(prompt) > 128000:
                return {"decision": "block", "reason": "TinkerTom queue is full; save additional instructions in a file."}
            pending.append(prompt)
            return {"decision": "block", "reason": "Follow-up queued locally. " + wait_message(data)}
        elif kind == "Stop":
            data.update(status="ready", pending_prompts=[])
    return None


def main():
    args = iter(sys.argv[1:])
    options = {}
    for arg in args:
        if arg.startswith("--"):
            key = arg[2:]
            options[key] = next(args, None)
    directory = options.get("native-dir")
    if not directory:
        directory = os.environ.get("TINKERTOM_NATIVE_DIR")
    if not directory:
        return
    native = Path(directory).expanduser().resolve()
    workspace = options.get("workspace") or os.environ.get("TINKERTOM_NATIVE_WORKSPACE")
    if not workspace:
        return
    workspace = Path(workspace).expanduser().resolve()
    expected = workspace / ".tinkertom" / "native" / (options.get("provider") or os.environ.get("TINKERTOM_PROVIDER", "claude"))
    if native != expected or Path(directory).is_symlink():
        return
    config_path = native / "config.json"
    if config_path.is_symlink() or not config_path.is_file():
        return
    config = Config(**json.loads(config_path.read_text())).validate()
    provider = options.get("provider") or os.environ.get("TINKERTOM_PROVIDER", "claude")
    result = handle(json.load(sys.stdin), NativeState(native, workspace, provider), config, workspace, provider)
    if result:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
