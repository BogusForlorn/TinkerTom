"""Local MCP stdio server; optional agent calls use installed provider CLIs."""
import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import sys

from .compact import compact
from .navigation import read_file, symbols
from .publication import publication_denial
from .handover import active_marker, handover_call
from .storage import canonical_workspace, local_storage_path, sanitize_context, workspace_path
from .native_state import bound_session_directory


def _helper_artifact_root(workspace):
    """Return the caller-scoped helper root, rejecting orphan native refs."""
    workspace = canonical_workspace(workspace)
    reference = os.environ.get("TINKERTOM_SESSION_REF")
    if os.environ.get("TINKERTOM_MANAGED") == "1" and reference:
        bound = bound_session_directory(workspace, os.environ.get("TINKERTOM_PROVIDER"), reference)
        if bound is None:
            raise ValueError("Native MCP session reference is not associated with a verified conversation")
        return local_storage_path(workspace, bound / "agents")
    return local_storage_path(workspace, workspace / ".tinkertom" / "agents")


def _closed(value, allowed, name):
    if value not in allowed:
        raise ValueError(f"Invalid MCP bootstrap {name}")
    return value


def bootstrap_context(workspace, config_path=None, provider=None, profile=None, helper=False, managed=False,
                     session_ref=None):
    """Load explicit provider context before any MCP request is handled."""
    workspace = canonical_workspace(workspace)
    # MCP servers are often launched from a provider process with stale
    # project routing. Clear the whole stale context before applying explicit
    # bootstrap fields below.
    sanitize_context(workspace)
    if provider is not None:
        _closed(provider, {"codex", "claude"}, "provider")
    if profile is not None:
        _closed(profile, {"general", "authorized_security"}, "profile")
    if config_path is None:
        if provider is not None or profile is not None or helper or managed:
            raise ValueError("MCP bootstrap config is required with explicit context")
        return None
    path = Path(config_path)
    if not path.is_absolute():
        path = workspace / path
    try:
        path = local_storage_path(workspace, path)
    except ValueError as exc:
        raise ValueError("MCP bootstrap config must stay under the workspace .tinkertom directory") from exc
    if not path.is_file():
        raise ValueError("MCP bootstrap config does not exist")
    try:
        from .config import Config
        config = Config(**json.loads(path.read_text())).validate()
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("MCP bootstrap config is invalid") from exc
    provider = provider if provider is not None else config.provider
    profile = profile if profile is not None else config.rubber_duck_profile
    config = Config(**{**config.to_dict(), "provider": provider, "rubber_duck_profile": profile}).validate()
    os.environ["TINKERTOM_CONFIG_PATH"] = str(path)
    os.environ["TINKERTOM_PROVIDER"] = provider
    os.environ["TINKERTOM_PROFILE"] = profile
    os.environ["TINKERTOM_RTK"] = str(int(config.rtk))
    os.environ["TINKERTOM_HEADROOM"] = str(int(config.headroom))
    if session_ref is not None:
        if not isinstance(session_ref, str) or not session_ref or "/" in session_ref or "\\" in session_ref:
            raise ValueError("Invalid MCP session reference")
        # A launch reference is intentionally unresolved until the provider
        # verifies its exact conversation identity. The safe legacy directory
        # remains in effect until then; it is never used to bind a foreign
        # session.
        bound = bound_session_directory(workspace, provider, session_ref)
        os.environ["TINKERTOM_SESSION_REF"] = session_ref
        if bound is not None:
            os.environ["TINKERTOM_TASK_DIR"] = str(bound)
        else:
            # Handshake/prewarm is allowed before identity verification, but
            # commands must not fall through to a prior process directory.
            os.environ.pop("TINKERTOM_TASK_DIR", None)
    else:
        os.environ.pop("TINKERTOM_SESSION_REF", None)
    if helper:
        os.environ["TINKERTOM_HELPER"] = "1"
    else:
        os.environ.pop("TINKERTOM_HELPER", None)
    if managed:
        os.environ["TINKERTOM_MANAGED"] = "1"
    else:
        os.environ.pop("TINKERTOM_MANAGED", None)
    return config


TOOLS = [
    {"name": "run", "description": "Run a shell command once with RTK, local Headroom, deduplication and bounded output. Saves logs and preserves exit status. Compression is lossy; raw=true returns exact output (potentially large).",
     "inputSchema": {"type": "object", "properties": {
         "command": {"type": "string"}, "max_bytes": {"type": "integer", "minimum": 256, "maximum": 64000, "default": 8000},
         "timeout": {"type": "number", "minimum": 1, "maximum": 900, "default": 900}, "raw": {"type": "boolean", "default": False}},
         "required": ["command"], "additionalProperties": False}},
    {"name": "long_test", "description": "Run a long-running shell test or build with the same RTK, local Headroom, deduplication, bounded output, saved logs and exit-status preservation as run; use for suites expected to exceed run's 900-second ceiling.",
     "inputSchema": {"type": "object", "properties": {
         "command": {"type": "string"}, "max_bytes": {"type": "integer", "minimum": 256, "maximum": 64000, "default": 8000},
         "timeout": {"type": "number", "minimum": 1, "maximum": 14400, "default": 3600}, "raw": {"type": "boolean", "default": False}},
         "required": ["command"], "additionalProperties": False}},
    {"name": "read", "description": "Read a selected file range (default 100 lines) or one Python symbol. Prefer narrow reads to whole files.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer", "minimum": 1},
         "end": {"type": "integer", "minimum": 1}, "symbol": {"type": "string"}}, "required": ["path"], "additionalProperties": False}},
    {"name": "symbols", "description": "List Python definitions and line spans before selecting a focused read.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"], "additionalProperties": False}},
    {"name": "wait_status", "description": "Read the local wrapper's saved cooldown. Does not contact providers, query /usage, claim resets or change billing.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "rubber_duck", "description": "Challenge a proposal with the configured opposite-provider CLI model selected by the project review profile. Supply a concise rationale and relevant evidence, not hidden chain-of-thought. Read-only critique; identical supplied evidence is cached. The call waits through normal quota resets and is cancellable.",
     "inputSchema": {"type": "object", "properties": {"proposal": {"type": "string", "maxLength": 32000},
         "context": {"type": "string", "maxLength": 24000}, "files": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
         "force": {"type": "boolean", "default": False}}, "required": ["proposal"], "additionalProperties": False}},
    {"name": "code_worker", "description": "Delegate a bounded implementation to the current provider's smaller CLI model: GPT-5.6 Luna or Sonnet. Edits the working tree; writable workers are serialized. Give explicit files, requirements and tests. The coordinating model must review changes and verify acceptance. Waits through quota resets; does not recursively delegate.",
     "inputSchema": {"type": "object", "properties": {"task": {"type": "string", "maxLength": 32000},
         "context": {"type": "string", "maxLength": 24000}, "files": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20}},
         "required": ["task", "files"], "additionalProperties": False}},
    {"name": "beads", "description": "Persistent project tasks, dependencies and memory using the local bd CLI. Initializes embedded storage on first use, without installing provider/git hooks. Create/claim tasks, link blockers, record progress, and close only after coordinator verification. No automatic remote push.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["init", "ready", "list", "create", "show", "claim", "update", "close", "depend", "remember", "recall"]},
         "id": {"type": "string"}, "title": {"type": "string"}, "description": {"type": "string"},
         "status": {"type": "string", "enum": ["open", "in_progress", "blocked", "deferred"]},
         "notes": {"type": "string"}, "depends_on": {"type": "string"},
         "key": {"type": "string", "description": "Memory key: remember stores/updates it; recall fetches it. Recall without a key lists memories."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 100}},
         "required": ["action"], "additionalProperties": False}},
    {"name": "handover", "description": "Begin, finalize or abort a provider-scoped coordinator handover.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["begin", "finalize", "abort"]},
         "ttl_seconds": {"type": "integer", "minimum": 1, "maximum": 86400},
         "checkpoint": {"type": "string"}, "bead_id": {"type": "string"}, "notes": {"type": "string", "maxLength": 16000}},
         "required": ["action"], "additionalProperties": False}},
    {"name": "ecosystem_radar", "description": "Advisory ecosystem discovery and review only; explicit delivery is separate and no automatic integration occurs.",
     "inputSchema": {"type":"object", "properties": {
         "action": {"type":"string", "enum":["status","register","scan","discover","assess","review","list"]},
         "annotations": {"type":"object", "additionalProperties": True},
         "github_id": {"type":"integer", "minimum":1}, "limit":{"type":"integer","minimum":1,"maximum":30}, "force":{"type":"boolean"}},
         "required":["action"], "additionalProperties":False}},
    {"name": "ecosystem_advisories", "description": "Coordinator-only inbox for explicit untrusted ecosystem advisories.",
     "inputSchema": {"type":"object", "properties": {
         "action": {"type":"string", "enum":["list","read","acknowledge"]},
         "advisory_id": {"type":"string", "pattern":"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"}},
         "required":["action"], "additionalProperties":False}},
]


def call(name: str, args: dict, workspace: Path) -> tuple[str, bool]:
    workspace = canonical_workspace(workspace)
    if not isinstance(args, dict):
        raise ValueError("tool arguments must be an object")
    provider = os.environ.get("TINKERTOM_PROVIDER")
    marker = active_marker(workspace, provider)
    if marker and (name in {"ecosystem_radar"} and args.get("action") not in {"status", "list"} or name == "ecosystem_advisories" and args.get("action") == "acknowledge" or name == "code_worker" or (name == "beads" and args.get("action") not in {"ready", "list", "show", "recall"})):
        raise ValueError("Current provider has an active handover; mutation is temporarily unavailable")
    if name not in {tool["name"] for tool in available_tools(workspace)}:
        raise ValueError(f"Tool is unavailable in this role/configuration: {name}")
    if name == "handover":
        return handover_call(workspace, args)
    if name in {"rubber_duck", "code_worker"}:
        from .agents import agent_call
        return agent_call(name, args, workspace)
    if name == "beads":
        from .beads import beads_call
        return beads_call(workspace, args)
    if name == "ecosystem_radar":
        from .ecosystem_service import ecosystem_call
        return ecosystem_call(workspace, args)
    if name == "ecosystem_advisories":
        from .ecosystem_delivery import advisory_inbox
        if not isinstance(args, dict) or args.get("action") not in {"list", "read", "acknowledge"}:
            raise ValueError("action is required and must be one of list, read, acknowledge")
        allowed = {"action"} | ({"advisory_id"} if args.get("action") in {"read", "acknowledge"} else set())
        if set(args) - allowed: raise ValueError("unexpected advisory argument")
        if args["action"] in {"read", "acknowledge"} and "advisory_id" not in args: raise ValueError("advisory_id is required")
        from .ecosystem import RadarStore, radar_home
        result = advisory_inbox(RadarStore(radar_home()), workspace, args["action"], args.get("advisory_id"))
        return json.dumps(result, sort_keys=True), False
    if name in {"run", "long_test"}:
        timeout_max, timeout_default = (900, 900) if name == "run" else (14400, 3600)
        limit, timeout = args.get("max_bytes", 8000), args.get("timeout", timeout_default)
        if type(limit) is not int or not 256 <= limit <= 64000:
            raise ValueError("max_bytes must be 256..64000")
        if type(timeout) not in (int, float) or isinstance(timeout, bool) or not 1 <= timeout <= timeout_max:
            raise ValueError(f"{name} timeout must be 1..{timeout_max} seconds")
        if not isinstance(args.get("command"), str) or not args["command"].strip():
            raise ValueError("command must be nonempty")
        if type(args.get("raw", False)) is not bool:
            raise ValueError("raw must be a boolean")
        if os.environ.get("TINKERTOM_MANAGED") == "1":
            denial = publication_denial(args["command"])
            if denial:
                raise ValueError(denial)
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = compact([], workspace, limit, timeout, shell=args["command"], raw=args.get("raw", False),
                           use_rtk=os.environ.get("TINKERTOM_RTK", "1") == "1",
                           headroom=os.environ.get("TINKERTOM_HEADROOM", "1") == "1")
        return f"exit_code: {code}\n{out.getvalue()}{err.getvalue()}", code != 0
    if name in {"read", "symbols"}:
        path = Path(args["path"])
        path = path if path.is_absolute() else workspace / path
        path = workspace_path(workspace, path)
        if name == "symbols":
            return symbols(path), False
        start = args.get("start", 1)
        end = args.get("end", start + 99)
        if type(start) is not int or type(end) is not int or start < 1 or end < start or end - start > 999:
            raise ValueError("Use a range of 1..1000 lines")
        return read_file(path, start, end, args.get("symbol")), False
    if name == "wait_status":
        from .agents import helper_artifact_root
        from .native_state import state_records
        records = []
        for data in state_records(workspace):
            records.append({"provider": data.get("provider"), "path": data.get("path"), **{key: data.get(key) for key in ("session_id", "status", "next_run_at", "reason")},
                            "queued_items": len(data.get("pending_input", [])) + len(data.get("pending_prompts", []))})
        helper_root = helper_artifact_root(workspace, create=False)
        paths = []
        if helper_root.is_dir() and not helper_root.is_symlink():
            for path in helper_root.glob("*/state.json"):
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    paths.append((path.stat().st_mtime, path))
                except OSError:
                    continue
        for _mtime, path in sorted(paths, reverse=True)[:20]:
            try:
                data = json.loads(path.read_text())
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            records.append({"helper": path.parent.name, **{key: data.get(key) for key in ("provider", "profile", "model", "status", "next_run_at")}})
        return json.dumps(records), False
    raise ValueError(f"Unknown tool: {name}")


def available_tools(workspace):
    from .agents import active_config
    config = active_config(workspace)
    disabled = set()
    if os.environ.get("TINKERTOM_HELPER"):
        disabled.add("handover")
    if not config.beads:
        disabled.add("beads")
    if not config.rubber_duck or os.environ.get("TINKERTOM_HELPER"):
        disabled.add("rubber_duck")
    if not config.delegate_coding or os.environ.get("TINKERTOM_HELPER"):
        disabled.add("code_worker")
    if os.environ.get("TINKERTOM_HELPER"):
        disabled.add("ecosystem_radar")
        disabled.add("ecosystem_advisories")
    return [tool for tool in TOOLS if tool["name"] not in disabled]


def response(request: dict, workspace: Path) -> dict | None:
    if "id" not in request:
        return None
    result = {"jsonrpc": "2.0", "id": request["id"]}
    method, params = request.get("method"), request.get("params") or {}
    if method == "initialize":
        version = params.get("protocolVersion")
        result["result"] = {"protocolVersion": version if version in {"2024-11-05", "2025-03-26", "2025-06-18"} else "2025-03-26",
                            "capabilities": {"tools": {}}, "serverInfo": {"name": "tinkertom", "version": "0.1.0"}}
    elif method == "ping":
        result["result"] = {}
    elif method == "tools/list":
        result["result"] = {"tools": available_tools(workspace)}
    elif method == "tools/call":
        try:
            text, error = call(params["name"], params.get("arguments") or {}, workspace)
        except (ValueError, TypeError, KeyError, OSError) as exc:
            text, error = str(exc), True
        result["result"] = {"content": [{"type": "text", "text": text}], "isError": error}
    else:
        result["error"] = {"code": -32601, "message": f"Unknown method: {method}"}
    return result


async def serve_async(workspace):
    """Keep stdin responsive to MCP cancellation while long CLI tools run."""
    workspace = canonical_workspace(workspace)
    reader = asyncio.StreamReader(limit=1024 * 1024)
    protocol = asyncio.StreamReaderProtocol(reader)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin.buffer)
    tasks = {}
    def emit(value):
        print(json.dumps(value), flush=True)
    async def tool(request):
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "tinkertom.mcp_worker", str(workspace),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            stdout, _ = await proc.communicate(json.dumps(request).encode())
            if stdout:
                emit(json.loads(stdout))
            else:
                emit({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32603, "message": f"Tool worker exited {proc.returncode}; inspect .tinkertom logs"}})
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
    try:
        while line := await reader.readline():
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("Expected an object")
                if request.get("method") == "notifications/cancelled":
                    task = tasks.get((request.get("params") or {}).get("requestId"))
                    if task:
                        task.cancel()
                    continue
                if request.get("method") == "tools/call" and "id" in request:
                    identifier = request["id"]
                    if identifier in tasks:
                        emit({"jsonrpc": "2.0", "id": identifier, "error": {"code": -32600, "message": "Duplicate active request ID"}})
                        continue
                    task = asyncio.create_task(tool(request))
                    tasks[identifier] = task
                    def finished(task, identifier=identifier):
                        tasks.pop(identifier, None)
                        if not task.cancelled() and task.exception():
                            emit({"jsonrpc": "2.0", "id": identifier, "error": {"code": -32603, "message": str(task.exception())}})
                    task.add_done_callback(finished)
                    continue
                result = response(request, workspace)
                if result is not None:
                    emit(result)
            except (ValueError, TypeError):
                emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON-RPC input"}})
    finally:
        pending = list(tasks.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        transport.close()


def serve(workspace: Path, config_path=None, provider=None, profile=None, helper=False, managed=False,
          session_ref=None) -> int:
    workspace = canonical_workspace(workspace)
    bootstrap_context(workspace, config_path, provider, profile, helper, managed, session_ref)
    asyncio.run(serve_async(workspace))
    return 0
