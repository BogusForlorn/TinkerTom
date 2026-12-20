"""Launch the providers' actual terminal interfaces with local integrations."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import tomllib

from .codex_proxy import CLIENT_MAX_MESSAGE_BYTES, CodexBridge
from .codex_proxy import CLAUDE_POLICY, coordinator_context, coordinator_policy
from .config import load_config
from .native_state import CONTINUE, NativeState
from .optimization import provider_environment, SUITE_ROOT
from .storage import Store, atomic_write, canonical_workspace, local_storage_path


_CLAUDE_UUID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _claude_project_key(workspace):
    """Return Claude's local project directory key for a canonical workspace."""
    return re.sub(r"[^A-Za-z0-9-]", "-", str(Path(workspace).resolve()))


def _claude_config_anchor():
    """Return the configured Claude root without resolving symlink aliases."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(os.path.abspath(os.path.expanduser(configured)))


def _claude_config_dir():
    return _claude_config_anchor().resolve()


def _claude_transcript_identity(path, workspace, selector):
    """Verify one exact, local Claude JSONL transcript and its provenance."""
    if not isinstance(selector, str) or not _CLAUDE_UUID.fullmatch(selector):
        return False
    transcript = _claude_transcript_path(workspace, path or selector)
    if transcript is None:
        return False
    seen_cwd = seen_session = False
    try:
        for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines()[:128]:
            item = json.loads(line)
            if not isinstance(item, dict):
                continue
            found = item.get("sessionId")
            if found is not None:
                if found != selector:
                    return False
                seen_session = True
            cwd = item.get("cwd")
            if isinstance(cwd, str):
                if Path(cwd).expanduser().resolve() != Path(workspace).resolve():
                    return False
                seen_cwd = True
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    return seen_cwd and seen_session


def _claude_selector_args(extra):
    """Return the explicit Claude session selector and its launch mode."""
    before = list(extra[:extra.index("--")] if "--" in extra else extra)
    selectors = []
    resume_seen = False
    fork_seen = False
    new_seen = False
    index = 0
    while index < len(before):
        arg = before[index]
        if arg in {"--resume", "-r"}:
            resume_seen = True
            if index + 1 < len(before) and not before[index + 1].startswith("-"):
                selectors.append(("resume", before[index + 1], index + 1, None))
                index += 1
        elif arg.startswith("--resume="):
            selectors.append(("resume", arg.split("=", 1)[1], index, "--resume="))
        elif arg.startswith("-r="):
            selectors.append(("resume", arg.split("=", 1)[1], index, "-r="))
        elif arg in {"--continue", "-c"}:
            resume_seen = True
        elif arg == "--fork-session":
            fork_seen = True
        elif arg in {"--session-id"}:
            if index + 1 >= len(before) or before[index + 1].startswith("-"):
                raise ValueError("Claude --session-id requires a UUID")
            selectors.append(("new", before[index + 1], index + 1, None))
            new_seen = True
            index += 1
        elif arg.startswith("--session-id="):
            selectors.append(("new", arg.split("=", 1)[1], index, "--session-id="))
            new_seen = True
        index += 1
    values = {value for _, value, _, _ in selectors}
    if len(values) > 1:
        raise ValueError("Claude launch contains conflicting session selectors")
    if selectors and new_seen and (resume_seen or fork_seen or len(selectors) != 1):
        raise ValueError("Claude launch contains conflicting session selectors")
    if fork_seen and new_seen:
        raise ValueError("Claude launch contains conflicting session selectors")
    selector = selectors[0][1] if selectors else None
    if fork_seen:
        mode = "fork"
    elif new_seen:
        mode = "new"
    elif selector is not None:
        mode = "resume"
    elif resume_seen:
        mode = "picker"
    else:
        mode = "fresh"
    return mode, selector


def _normalize_claude_launch(workspace, extra):
    """Verify a Claude selector and normalize it to Claude's supported spelling.

    The selector is prevalidated before a local transcript path is replaced by
    its UUID.  Short equals-form ``-r=...`` is emitted as ``--resume=...``
    because the installed Claude CLI does not support that spelling.
    Flag order, fork intent, and every argument after ``--`` are preserved.
    """
    mode, selector = _claude_selector_args(extra)
    if mode not in {"resume", "fork"} or selector is None:
        return list(extra), mode, selector
    identity = Path(selector).name[:-6] if selector.endswith(".jsonl") else selector
    if not _claude_transcript_identity(
            selector if selector.endswith(".jsonl") or "/" in selector or selector.startswith(".") else None,
            workspace, identity):
        raise ValueError("Claude session selector is not a verified local transcript for this workspace")
    normalized = list(extra)
    limit = normalized.index("--") if "--" in normalized else len(normalized)
    for index in range(limit):
        arg = normalized[index]
        if arg in {"--resume", "-r"} and index + 1 < limit and normalized[index + 1] == selector:
            normalized[index + 1] = identity
            break
        for prefix in ("--resume=", "-r="):
            if arg.startswith(prefix) and arg[len(prefix):] == selector:
                normalized[index] = "--resume=" + identity
                break
    return normalized, mode, identity


def _claude_transcript_path(workspace, selector, allow_missing=False):
    """Resolve only the exact project-local Claude transcript candidate."""
    if not selector or not isinstance(selector, str):
        return None
    workspace = Path(workspace).resolve()
    filename_selector = Path(selector).name[:-6] if selector.endswith(".jsonl") else selector
    if not _CLAUDE_UUID.fullmatch(filename_selector):
        return None
    config = _claude_config_dir()
    project = _claude_project_key(workspace)
    expected = config / "projects" / project
    if selector.endswith(".jsonl") or "/" in selector or selector.startswith("."):
        path = Path(selector).expanduser()
        if not path.is_absolute():
            path = workspace / path
        else:
            # Claude may report an absolute transcript using an ancestor alias
            # of CLAUDE_CONFIG_DIR (for example /var vs /private/var). The
            # configured root is trusted as the one spelling to normalize;
            # every component below it remains subject to strict checks.
            anchor = _claude_config_anchor()
            try:
                relative = path.relative_to(anchor)
            except ValueError:
                try:
                    relative = path.relative_to(config)
                except ValueError:
                    pass
                else:
                    path = config / relative
            else:
                path = config / relative
    else:
        path = expected / (selector + ".jsonl")
    try:
        # Inspect the lexical path before resolving it. This rejects a symlink
        # component even when the resolved destination happens to be local.
        current = path
        reached_root = False
        while current != current.parent:
            if current.is_symlink():
                return None
            if current == config:
                reached_root = True
                break
            current = current.parent
        if not reached_root:
            return None
        expected = expected.resolve(strict=True)
        if path.is_symlink():
            return None
        if not path.is_file():
            if not allow_missing or path.exists():
                return None
            if path.parent != expected or path.name != filename_selector + ".jsonl":
                return None
            return path
        path = path.resolve(strict=True)
        if path.parent != expected or path.name != filename_selector + ".jsonl":
            return None
        return path
    except (OSError, RuntimeError):
        return None


def _claude_transcript_verified(workspace, selector):
    """Check exact filename, camelCase sessionId, cwd and real local path."""
    return _claude_transcript_identity(None, workspace, selector)


def _validate_claude_launch(workspace, extra):
    _, mode, selector = _normalize_claude_launch(workspace, extra)
    if mode in {"resume", "fork"}:
        if not selector:
            raise ValueError("Claude resume/fork requires an exact local session UUID or transcript path")
        return mode, selector
    if mode == "new" and (not selector or not _CLAUDE_UUID.fullmatch(selector)):
        raise ValueError("Claude --session-id requires a valid exact UUID")
    if mode == "new":
        config = _claude_config_dir()
        project = _claude_project_key(workspace)
        candidate = config / "projects" / project / (selector + ".jsonl")
        if candidate.is_symlink() or candidate.is_file():
            if not _claude_transcript_verified(workspace, selector):
                raise ValueError("Claude --session-id matches an unverifiable or foreign local transcript")
    return mode, selector


def mcp_config(workspace, config_path=None, provider=None, profile=None, helper=False, managed=False,
               tool_search=None, session_ref=None):
    workspace = Path(workspace).resolve()
    args = ["-m", "tinkertom", "-C", str(workspace), "mcp"]
    if config_path is not None:
        args += ["--__tinkertom-config", str(Path(config_path).resolve())]
    if provider is not None:
        args += ["--__tinkertom-provider", provider]
    if profile is not None:
        args += ["--__tinkertom-profile", profile]
    if helper:
        args.append("--__tinkertom-helper")
    if managed:
        args.append("--__tinkertom-managed")
    if session_ref:
        args += ["--__tinkertom-session-ref", session_ref]
    result = {"command": sys.executable, "args": args}
    if provider == "claude":
        result["env"] = {"ENABLE_TOOL_SEARCH": tool_search or "auto"}
    return result


def claude_tool_search_mode(extra, environment=None, workspace=None):
    """Resolve Claude's dynamic tool-search mode without changing process env."""
    environment = os.environ if environment is None else environment
    mode = environment.get("ENABLE_TOOL_SEARCH")
    for index, arg in enumerate(extra):
        if arg == "--settings" or arg.startswith("--settings="):
            if arg == "--settings":
                if index + 1 >= len(extra) or extra[index + 1].startswith("-"):
                    raise ValueError("Claude --settings requires JSON or a file path")
                value = extra[index + 1]
            else:
                value = arg.split("=", 1)[1]
                if not value:
                    raise ValueError("Claude --settings requires JSON or a file path")
            if value.lstrip().startswith("{"):
                supplied = json.loads(value)
            else:
                path = Path(value)
                if workspace is not None and not path.is_absolute():
                    path = Path(workspace) / path
                supplied = json.loads(path.read_text())
            setting = supplied.get("env") if isinstance(supplied, dict) else None
            if isinstance(setting, dict) and setting.get("ENABLE_TOOL_SEARCH"):
                mode = setting["ENABLE_TOOL_SEARCH"]
    return mode or "auto"


def claude_compaction_environment(auto_compact_tokens):
    """Return Claude's official compaction environment values for a token limit."""
    return {
        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "75",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str((auto_compact_tokens * 100 + 74) // 75),
    }


def toml_value(value):
    """Serialize JSON-like data as an inline TOML value for ``codex -c``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(str(k))} = {toml_value(v)}" for k, v in value.items()) + "}"
    raise TypeError(f"unsupported TOML value: {type(value).__name__}")


def user_codex_hooks():
    """The user's configured PreToolUse groups; ``-c`` replaces the key, so keep them."""
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    try:
        groups = tomllib.loads(path.read_text()).get("hooks", {}).get("PreToolUse", [])
    except (OSError, ValueError):
        return []
    return [g for g in groups if isinstance(g, dict)] if isinstance(groups, list) else []


def codex_settings(workspace, config_path=None, provider=None, profile=None, helper=False, managed=False,
                   auto_approve=False, auto_compact_tokens=None, session_ref=None):
    server = mcp_config(workspace, config_path, provider, profile, helper, managed, session_ref=session_ref)
    settings = ["-c", "mcp_servers.tinkertom.command=" + json.dumps(server["command"]),
            "-c", "mcp_servers.tinkertom.args=" + json.dumps(server["args"]),
            "-c", "mcp_servers.tinkertom.tool_timeout_sec=604800"]
    hook = shlex.join([sys.executable, "-m", "tinkertom.hooks"])
    group = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": hook, "timeout": 5,
                                              "statusMessage": "Checking TinkerTom command policy"}]}
    settings += ["-c", "hooks.PreToolUse=" + toml_value(user_codex_hooks() + [group])]
    if auto_approve:
        settings += ["-c", 'mcp_servers.tinkertom.default_tools_approval_mode="approve"']
    if auto_compact_tokens is not None:
        settings += ["-c", f"model_auto_compact_token_limit={auto_compact_tokens}",
                     "-c", 'model_auto_compact_token_limit_scope="total"']
    return settings


def claude_settings(directory, workspace, config, extra, config_path=None, provider=None, profile=None,
                    helper=False, managed=False, tool_search=None, session_ref=None):
    """Combine explicit --settings hooks without editing provider files."""
    settings, forwarded = {}, []
    tool_search = tool_search or claude_tool_search_mode(extra, workspace=workspace)
    iterator = iter(extra)
    for arg in iterator:
        if arg == "--settings" or arg.startswith("--settings="):
            value = next(iterator, None) if arg == "--settings" else arg.split("=", 1)[1]
            if value is None:
                raise ValueError("Claude --settings requires JSON or a file path")
            if not value.lstrip().startswith("{"):
                path = Path(value)
                value = (path if path.is_absolute() else workspace / path).read_text()
            supplied = json.loads(value)
            if not isinstance(supplied, dict):
                raise ValueError("Claude --settings must contain an object")
            for kind, groups in supplied.pop("hooks", {}).items():
                settings.setdefault("hooks", {}).setdefault(kind, []).extend(groups)
            settings.update(supplied)
        else:
            forwarded.append(arg)
    if not isinstance(settings.get("env"), dict):
        settings["env"] = {}
    settings["env"]["ENABLE_TOOL_SEARCH"] = tool_search
    if session_ref:
        settings["env"]["TINKERTOM_SESSION_REF"] = session_ref
    settings["env"]["TINKERTOM_COMMAND_COMPRESSION"] = "1" if config.claude_hook else "0"
    settings["env"].update(claude_compaction_environment(config.auto_compact_tokens))
    invocation = shlex.join([sys.executable, "-m", "tinkertom.native_hooks",
                             "--native-dir", str(directory.resolve()),
                             "--workspace", str(workspace.resolve()),
                             "--provider", provider or "claude"])
    events = ["SessionStart", "UserPromptSubmit", "StopFailure", "Stop", "PostCompact"]
    events.append("PreToolUse")
    for kind in events:
        group = {"hooks": [{"type": "command", "command": invocation, "timeout": 5}]}
        if kind == "PreToolUse":
            # The hook must see every tool while identity is being checked. It
            # only rewrites supported Bash commands after the session is known
            # to belong to this project.
            group["matcher"] = ".*"
        settings.setdefault("hooks", {}).setdefault(kind, []).append(group)
    path = directory / "claude-hooks.json"
    atomic_write(path, json.dumps(settings))
    mcp = directory / "mcp.json"
    atomic_write(mcp, json.dumps({"mcpServers": {"tinkertom": {"type": "stdio", **mcp_config(
        workspace, config_path, provider, profile, helper, managed, tool_search, session_ref)}}}))
    return ["--settings", str(path), "--mcp-config", str(mcp)], forwarded


def stop_child(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def native_profile_args(extra):
    """Select the native review profile from an optional leading mode token."""
    extra = list(extra)
    if extra and extra[0] == "pentest":
        return "authorized_security", extra[1:]
    return "general", extra


def coordinator_edit_args(extra):
    """Consume TinkerTom's native opt-in without forwarding it to a provider."""
    extra = list(extra)
    separator = extra.index("--") if "--" in extra else len(extra)
    enabled = "--tt-coordinator-edits" in extra[:separator]
    extra = [arg for index, arg in enumerate(extra)
             if arg != "--tt-coordinator-edits" or index >= separator]
    return enabled, extra


def claude_model_override(extra):
    """Whether provider arguments explicitly select Claude's model."""
    for arg in extra:
        if arg == "--":
            break
        if arg == "--model" or arg.startswith("--model="):
            return True
        if arg == "-m" or (arg.startswith("-m") and not arg.startswith("--")):
            return True
    return False


def codex_start_permissions(config, extra):
    """Return only defaults not explicitly selected by provider arguments."""
    policy_override = False
    model_override = False
    effort_override = False
    for index, arg in enumerate(extra):
        if arg == "--":
            break
        option = arg.split("=", 1)[0]
        if option in {"--sandbox", "--ask-for-approval", "--approve-for-me", "--full-auto",
                      "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--permissions"}:
            policy_override = True
        if option in {"--model"} or (arg.startswith("-m") and not arg.startswith("--")):
            model_override = True
        if option in {"--reasoning-effort", "--effort"} or arg.startswith(("--reasoning-effort=", "--effort=")):
            effort_override = True
        if option == "--profile" or (arg.startswith("-p") and not arg.startswith("--")):
            # Profiles can select both model and permission settings.
            policy_override = model_override = True
        if arg.startswith(("-s", "-a")) and not arg.startswith("--"):
            policy_override = True
        value = None
        if arg in {"-c", "--config"} and index + 1 < len(extra):
            value = extra[index + 1]
        elif arg.startswith("--config="):
            value = arg.split("=", 1)[1]
        elif arg.startswith("-c") and arg != "-c":
            value = arg[2:]
        if value:
            key = value.split("=", 1)[0].strip().strip('"')
            if key in {"approval_policy", "sandbox_mode", "permissions"} or key.startswith(("permissions.", "sandbox_workspace_write.")):
                policy_override = True
            if key in {"model_reasoning_effort", "reasoning_effort"} or key.startswith("model.reasoning_effort"):
                effort_override = True
            if key in {"model", "model_provider"} or key.startswith("model."):
                model_override = True
    policy = {}
    if not policy_override:
        policy.update(approvalPolicy="never",
                      sandbox="danger-full-access" if config.permissions == "yolo" else "workspace-write")
    if not model_override:
        # Authorized-security native Codex historically used the Daybreak
        # coordinator. Keep that coordinator default separate from the
        # configured security rubber-duck model and from the general Sol
        # default. A project model remains an explicit override.
        if config.model:
            policy["model"] = config.model
        elif config.codex_native_model:
            # A project TOML value is explicit, including in security mode.
            policy["model"] = config.codex_native_model
        elif config.rubber_duck_profile == "authorized_security":
            policy["model"] = "gpt-daybreak-blue-latest"
        else:
            policy["model"] = "gpt-6.2-sol"
        # ThreadStartParams carries model reasoning under `config`; putting it
        # at the top level is rejected by current Codex app-server versions.
        # Only the implicit, general Sol launch gets xhigh.
        if (not effort_override and not config.model and
                config.rubber_duck_profile == "general" and
                config.codex_native_model is None):
            policy["config"] = {"model_reasoning_effort": "xhigh"}
    return policy or None


async def codex_ui(executable, extra, workspace, config, env, state, lease_fd):
    from websockets.asyncio.server import unix_serve
    policy = codex_start_permissions(config, extra)
    saved_session = state.read().get("session_id")
    resuming_saved = bool(saved_session and (not extra or extra[0] in {"resume", "--resume"}))
    # A fresh Codex reference is only a bootstrap capability. Do not persist
    # state.json or a session snapshot until the bridge verifies activation.
    initial_ref = (state.session_reference(saved_session) if resuming_saved
                   else state.pending_launch_reference())
    base_server = mcp_config(workspace, state.directory / "config.json", "codex",
                             config.rubber_duck_profile, managed=True, session_ref=initial_ref)
    settings = codex_settings(workspace, state.directory / "config.json", "codex",
                               config.rubber_duck_profile, managed=True,
                               auto_approve=bool(policy and policy.get("approvalPolicy") == "never"),
                               auto_compact_tokens=config.auto_compact_tokens,
                               session_ref=initial_ref)
    if policy and "approvalPolicy" in policy:
        settings += ["-c", 'approval_policy="never"', "-c", 'sandbox_mode="' + policy["sandbox"] + '"']
    saved = state.read()
    if not extra and saved.get("status") in {"waiting", "resuming"} and saved.get("session_id"):
        extra = ["resume", saved["session_id"]]
    flags = []
    if policy and "model" in policy:
        flags += ["--model", policy["model"]]
    # Short private socket path avoids AF_UNIX limits in deeply nested projects.
    with tempfile.TemporaryDirectory(prefix="tt-") as runtime:
        socket_path = str(Path(runtime) / "codex.sock")
        upstream = str(Path(runtime) / "backend.sock")
        bridge = CodexBridge(upstream, workspace, env, state, config, lease_fd,
                             start_permissions=policy, mcp_args=base_server["args"])
        with (state.directory / "app-server.log").open("ab") as log:
            backend = await asyncio.create_subprocess_exec(executable, *settings, "app-server", "--listen", "unix://" + upstream,
                cwd=workspace, env=env, stdout=log, stderr=log, start_new_session=True, pass_fds=(lease_fd,))
            try:
                deadline = time.monotonic() + 15
                while not Path(upstream).exists():
                    if backend.returncode is not None or time.monotonic() >= deadline:
                        raise ValueError(f"Codex app-server did not start. See {state.directory / 'app-server.log'}")
                    await asyncio.sleep(0.1)
                async with unix_serve(bridge.handle, socket_path, origins=[None], max_size=CLIENT_MAX_MESSAGE_BYTES, close_timeout=2):
                    command = [executable, "--remote", "unix://" + socket_path, *flags, *extra]
                    proc = subprocess.Popen(command, cwd=workspace, env=env, pass_fds=(lease_fd,))
                    try:
                        while proc.poll() is None:
                            await asyncio.sleep(0.1)
                        return proc.returncode
                    finally:
                        stop_child(proc)
            finally:
                if backend.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(backend.pid, signal.SIGTERM)
                    try:
                        await asyncio.wait_for(backend.wait(), 5)
                    except asyncio.TimeoutError:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(backend.pid, signal.SIGKILL)
                        await backend.wait()


def claude_ui(executable, extra, workspace, config, env, state, lease_fd):
    tool_search = claude_tool_search_mode(extra, env, workspace)
    env = dict(env)
    env["ENABLE_TOOL_SEARCH"] = tool_search
    session_ref = state.pending_launch_reference()
    settings, forwarded = claude_settings(state.directory, workspace, config, extra,
                                          state.directory / "config.json", "claude",
                                          config.rubber_duck_profile, managed=True,
                                          tool_search=tool_search, session_ref=session_ref)
    flags = ["--dangerously-skip-permissions"] if config.permissions == "yolo" else []
    explicit_model = claude_model_override(forwarded)
    selected_model = config.model
    if not explicit_model and not selected_model and config.rubber_duck_profile == "authorized_security":
        selected_model = config.claude_pentest_model
    if not explicit_model and selected_model:
        flags += ["--model", selected_model]
    if config.rubber_duck_profile in {"general", "authorized_security"}:
        policy = coordinator_policy(config.coordinator_edits)
        flags += ["--append-system-prompt", policy + CLAUDE_POLICY,
                  "--system-prompt-snapshot", "off",
                  "--disallowedTools", "Bash" if config.coordinator_edits else "Edit,Write,NotebookEdit,Bash"]
    saved = state.read()
    if not forwarded and saved.get("status") in {"waiting", "resuming"} and saved.get("session_id"):
        forwarded = ["--resume", saved["session_id"]]
    while True:
        # Every child, including a cooldown retry, gets a one-use bootstrap
        # capability. It is carried identically by MCP and native hooks; it is
        # not persisted until that child emits a verified SessionStart.
        child_env = dict(env)
        child_env["TINKERTOM_SESSION_REF"] = session_ref
        # This is deliberately separate from state.json: an older child may
        # still be running while a new child is being launched. The supervisor
        # must have an explicit current-child identity before it consumes any
        # hook result.
        atomic_write(state.directory / "latest-launch.json", json.dumps({
            "launch_ref": session_ref, "pid": os.getpid(),
        }))
        # Claude's --mcp-config is variadic. Keep an optional positional user prompt
        # before our trailing MCP flag so it isn't consumed as another config file.
        command = [executable, *flags, *forwarded, *settings]
        terminal = termios.tcgetattr(sys.stdin.fileno())
        proc = subprocess.Popen(command, cwd=workspace, env=child_env, pass_fds=(lease_fd,))
        try:
            while proc.poll() is None:
                data = state.read()
                latest_path = state.directory / "latest-launch.json"
                try:
                    latest = json.loads(latest_path.read_text())
                except (OSError, ValueError, TypeError):
                    latest = {}
                guard_path = state.directory / "session-guards" / session_ref
                if guard_path.is_file():
                    try:
                        guard = json.loads(guard_path.read_text())
                    except (OSError, ValueError):
                        guard = {}
                    if (latest.get("launch_ref") == session_ref and
                            guard.get("launch_ref") == session_ref and
                            guard.get("verified") is False):
                        # A later mismatched launch must not consume the
                        # previous launch's saved cooldown/session.
                        stop_child(proc)
                        reason = guard.get("reason") or "Native session identity is unverified"
                        print(f"TinkerTom rejected Claude child {session_ref}: {reason}",
                              file=sys.stderr)
                        return 78
                if data.get("status") == "waiting" and data["next_run_at"] <= time.time():
                    # The failed native turn has ended (StopFailure). Restart via
                    # an exact session ID; never send Enter into a quota dialog.
                    stop_child(proc)
                    with state.edit() as current:
                        if current.get("status") != "waiting":
                            return 0
                        prompt = CONTINUE + "\n\n" + "\n\n".join(current.get("pending_prompts", []))
                        current.update(status="resuming")
                        # Keep the positional continuation before Claude's
                        # variadic --mcp-config, just like the initial launch.
                        session_ref = state.pending_launch_reference()
                        settings, _ = claude_settings(
                            state.directory, workspace, config, extra,
                            state.directory / "config.json", "claude",
                            config.rubber_duck_profile, managed=True,
                            tool_search=tool_search, session_ref=session_ref)
                        forwarded = ["--resume", current["session_id"], prompt]
                    break
                time.sleep(0.25)
            else:
                return proc.returncode
        finally:
            stop_child(proc)
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, terminal)


def _validate_native_workspace_args(provider, workspace, extra):
    """Reject provider options which can move a supervised UI elsewhere."""
    result = list(extra)
    separator = result.index("--") if "--" in result else len(result)
    index = 0
    while index < separator:
        arg = result[index]
        if provider == "claude" and (arg == "--worktree" or arg == "-w" or
                                      arg.startswith("--worktree=")):
            raise ValueError("Claude worktree launches are not supported by a project-local native supervisor")
        value_index = None
        if provider == "codex" and arg in {"--cd", "-C"}:
            value_index = index + 1
        elif provider == "codex" and arg.startswith("--cd="):
            value_index = index
        elif provider == "codex" and arg.startswith("-C") and len(arg) > 2:
            value_index = index
        if value_index is not None:
            if value_index == index:
                if arg.startswith("--cd="):
                    raw = arg.split("=", 1)[1]
                else:  # attached Codex short form: -C/path
                    raw = arg[2:]
            else:
                raw = result[value_index] if value_index < len(result) else ""
            if not raw or raw.startswith("-"):
                raise ValueError(f"{arg} requires a workspace path")
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = workspace / candidate
            try:
                resolved = canonical_workspace(candidate)
            except ValueError as exc:
                raise ValueError("Codex --cd/-C must stay in the native workspace") from exc
            if resolved != workspace:
                raise ValueError("Codex --cd/-C cannot select a foreign workspace")
            if value_index == index:
                if arg.startswith("--cd="):
                    result[index] = "--cd=" + str(workspace)
                else:
                    result[index] = "-C" + str(workspace)
            else:
                result[value_index] = str(workspace)
                index = value_index
            separator = result.index("--") if "--" in result else len(result)
        index += 1
    return result


def run_native(workspace: Path, provider: str, extra: list[str]) -> int:
    if os.environ.get("TINKERTOM_MANAGED"):
        raise ValueError("A managed agent cannot recursively open a native supervisor")
    workspace = canonical_workspace(workspace)
    profile, extra = native_profile_args(extra)
    extra = _validate_native_workspace_args(provider, workspace, extra)
    claude_launch_mode = claude_launch_session = None
    if provider == "claude":
        extra, claude_launch_mode, claude_launch_session = _normalize_claude_launch(workspace, extra)
    changes = {"provider": provider, "rubber_duck_profile": profile}
    coordinator_edits, extra = coordinator_edit_args(extra)
    if coordinator_edits:
        changes["coordinator_edits"] = True
    path = workspace / "tinkertom.toml"
    # Keep Claude's historical config-less YOLO default. Codex now has its own
    # never/workspace-write default and must not change Claude launch behavior.
    if provider == "claude" and (not path.exists() or "permissions" not in tomllib.loads(path.read_text())):
        changes["permissions"] = "yolo"
    if "--tt-standard" in extra:
        extra.remove("--tt-standard")
        changes["permissions"] = "standard"
    if "--tt-executable" in extra:
        index = extra.index("--tt-executable")
        if index + 1 == len(extra):
            raise ValueError("--tt-executable requires a binary path")
        changes["executable"] = extra[index + 1]
        del extra[index:index + 2]
    config = load_config(workspace, changes)
    env = provider_environment(provider, config.permissions)
    executable = shutil.which(config.executable or provider, path=env["PATH"])
    if not executable:
        raise ValueError(f"{provider} CLI is not installed/on PATH. Install and sign into {provider}, then run tinkertom {provider} again.")
    if any(flag in extra for flag in ("--help", "-h", "--version", "-v" if provider == "claude" else "-V")):
        return subprocess.call([executable, *extra], cwd=workspace, env=env)
    if "--detach" in extra or "--enqueue" in extra:
        raise ValueError("Native UI mode stays attached to its terminal. Use tmux to detach it, or tinkertom start --provider " + provider + " 'task' --detach for the headless supervisor.")
    if any(arg == "--remote" or arg.startswith("--remote=") for arg in extra):
        raise ValueError("TinkerTom uses a private local --remote connection for reset supervision; external remote endpoints aren't supported.")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Native UI needs a terminal. Use tinkertom start for headless tasks.")
    store = Store(workspace)
    with store.lease() as lease_fd:
        state_directory = store.root / "native" / provider
        try:
            if state_directory.is_symlink() or local_storage_path(workspace, state_directory) != state_directory:
                raise ValueError("Native provider state must be a real local project path")
        except OSError as exc:
            raise ValueError("Native provider state is not accessible") from exc
        for name in ("state.json", "config.json", "state.lock"):
            candidate = state_directory / name
            if candidate.is_symlink():
                raise ValueError(f"Native provider {name} must not be a symlink")
            if candidate.exists() and candidate.resolve() != candidate:
                raise ValueError(f"Native provider {name} must be a real local path")
        state = NativeState(state_directory, workspace, provider)
        with state.edit() as saved:
            if saved.get("status") == "resuming":
                # A prior launcher died after sending its retry. The short
                # recovery prompt inspects native history before doing more work.
                saved["status"] = "waiting"
        atomic_write(state.directory / "config.json", json.dumps(config.to_dict()))
        # A native UI is a fresh supervised environment. Never let a task or
        # provider session from another project choose its state/config.
        for key in ("TINKERTOM_CONFIG_PATH", "TINKERTOM_NATIVE_DIR", "TINKERTOM_TASK_DIR",
                    "TINKERTOM_PROVIDER", "TINKERTOM_PROFILE", "TINKERTOM_HELPER",
                    "TINKERTOM_MANAGED", "TINKERTOM_ATTEMPT", "TINKERTOM_RTK",
                    "TINKERTOM_HEADROOM", "TINKERTOM_COMMAND_COMPRESSION", "TINKERTOM_SESSION_REF",
                    "TINKERTOM_SESSION_UNRESOLVED", "TINKERTOM_NATIVE_SESSION_ID"):
            env.pop(key, None)
        env.update(TINKERTOM_MANAGED="1", TINKERTOM_NATIVE_DIR=str(state.directory),
                   TINKERTOM_CONFIG_PATH=str(state.directory / "config.json"),
                   TINKERTOM_TASK_DIR=str(state.directory / "legacy-artifacts"), TINKERTOM_PROVIDER=provider,
                   TINKERTOM_PROFILE=profile, TINKERTOM_NATIVE_WORKSPACE=str(workspace),
                   TINKERTOM_RTK=str(int(config.rtk)), TINKERTOM_HEADROOM=str(int(config.headroom)))
        if provider == "claude":
            env["TINKERTOM_NATIVE_EXPECTED_MODE"] = claude_launch_mode or "fresh"
            if claude_launch_session:
                env["TINKERTOM_NATIVE_EXPECTED_SESSION"] = claude_launch_session
                if claude_launch_mode in {"resume", "fork"}:
                    env["TINKERTOM_NATIVE_EXPECTED_VERIFIED"] = "1"
            if claude_launch_mode == "fork":
                env["TINKERTOM_NATIVE_EXPECTED_SOURCE"] = claude_launch_session
            env["MCP_TOOL_TIMEOUT"] = "604800000"
            env["ENABLE_TOOL_SEARCH"] = claude_tool_search_mode(extra, env, workspace)
            env.update(claude_compaction_environment(config.auto_compact_tokens))
        else:
            for key in ("ENABLE_TOOL_SEARCH", *claude_compaction_environment(config.auto_compact_tokens)):
                env.pop(key, None)
        env["PYTHONPATH"] = str(SUITE_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        terminal = termios.tcgetattr(sys.stdin.fileno())
        old = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        signal.signal(signal.SIGINT, lambda *_: None)  # Native CLI handles Ctrl-C.
        def terminate(*_):
            raise KeyboardInterrupt
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, terminate)
        try:
            if provider == "codex":
                return asyncio.run(codex_ui(executable, extra, workspace, config, env, state, lease_fd))
            return claude_ui(executable, extra, workspace, config, env, state, lease_fd)
        except KeyboardInterrupt:
            return 130
        finally:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, terminal)
            for sig, handler in old.items():
                signal.signal(sig, handler)
