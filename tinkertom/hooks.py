"""Per-invocation Claude hook. Does not alter the user's global settings."""
import json
import os
from pathlib import Path
import re
import shlex
import sys

from .storage import atomic_write
from .publication import publication_denial
from .storage import canonical_workspace
from .native_state import bound_session_directory_for_session


def settings_file(directory: Path) -> Path:
    invocation = shlex.join([sys.executable, "-m", "tinkertom.hooks"])
    path = directory / "claude-hooks.json"
    atomic_write(path, json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": invocation, "timeout": 5}
    ]}]}}))
    return path


def rewrite_event(event: dict) -> dict | None:
    if not os.environ.get("TINKERTOM_MANAGED") or event.get("tool_name") != "Bash":
        return None
    tool_input = event.get("tool_input") or {}
    command = tool_input.get("command", "")
    if not isinstance(command, str) or not command:
        return None
    denial = publication_denial(command)
    if denial:
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                "permissionDecision": "deny", "permissionDecisionReason": denial}}
    if os.environ.get("TINKERTOM_COMMAND_COMPRESSION", "1") != "1":
        return None
    # Native hooks run in more than one provider process at once.  The ambient
    # launch reference is only a routing hint; bind this individual event to
    # its exact conversation before allowing a wrapper to execute.  Generic
    # and legacy/headless hooks have no native workspace and retain their
    # normal Bash behavior.
    native_workspace = os.environ.get("TINKERTOM_NATIVE_WORKSPACE")
    native_provider = os.environ.get("TINKERTOM_PROVIDER")
    native_ref = os.environ.get("TINKERTOM_SESSION_REF")
    if native_workspace and native_provider in {"codex", "claude"}:
        try:
            workspace = canonical_workspace(native_workspace)
            event_cwd = event.get("cwd") or event.get("workspace")
            if event_cwd is not None:
                event_path = Path(event_cwd).expanduser().resolve()
                if not event_path.is_relative_to(workspace):
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": "Native Bash event belongs to a different workspace"}}
            session = (event.get("session_id") or event.get("sessionId") or
                       event.get("thread_id") or event.get("threadId") or
                       event.get("conversation_id"))
            resolved = bound_session_directory_for_session(workspace, native_provider, session, native_ref)
            if native_provider == "claude" and not native_ref:
                resolved = None
            if not isinstance(session, str) or not session or resolved is None:
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": "Native Bash event has no verified conversation binding"}}
            bound, resolved_ref = resolved
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "Native Bash event could not be verified"}}
    # Only wrap simple commands. Compound shells, redirects, substitutions and
    # shell state changes must keep their original semantics in Claude's shell.
    if re.search(r"[\n|&;<>`$]", command):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if not argv or argv[0] not in {"git", "rg", "grep", "ls", "cat", "head", "tail", "find", "pytest", "python", "python3", "npm", "pnpm", "cargo", "go", "ruff", "docker", "kubectl", "make"}:
        return None
    wrapper = [sys.executable, "-m", "tinkertom", "compact"]
    if os.environ.get("TINKERTOM_RTK", "1") == "1":
        wrapper.append("--rtk")
    if os.environ.get("TINKERTOM_HEADROOM", "1") != "1":
        wrapper.append("--no-headroom")
    if native_workspace and native_provider in {"codex", "claude"}:
        wrapper += ["--native-cwd"]
        wrapper = ["env", f"TINKERTOM_NATIVE_SESSION_ID={session}",
                   f"TINKERTOM_SESSION_REF={resolved_ref}", *wrapper]
    wrapper += ["--shell", command]
    output = {"hookEventName": "PreToolUse", "updatedInput": {
        **tool_input, "command": shlex.join(wrapper)
    }}
    if os.environ.get("TINKERTOM_PROVIDER") == "codex":
        output["permissionDecision"] = "allow"
    return {"hookSpecificOutput": output}


if __name__ == "__main__":
    try:
        result = rewrite_event(json.load(sys.stdin))
        if result:
            print(json.dumps(result))
    except (ValueError, TypeError):
        pass  # An optional optimizer must not break execution on a bad hook payload.
