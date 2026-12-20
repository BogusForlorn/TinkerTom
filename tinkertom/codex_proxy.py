"""Native Codex TUI bridge: multiple clients <-> shared local app-server.

Only structured provider control events schedule retries. No terminal parsing,
keystroke injection, usage polling, quota-credit consumption or billing calls.
"""
import asyncio
import json
from pathlib import Path
import time
import uuid

from .native_state import CONTINUE, schedule, wait_message, valid_launch_reference
from .providers import reset_time
from .handover import handover_context

# Codex 0.160 app-server emits a single ~73 MB `plugin/list` response. The real
# `codex --remote` client was measured to accept 70,000,000-byte messages and
# reject anything above 134,217,728 bytes, so that is the upstream ceiling.
APP_SERVER_MAX_MESSAGE_BYTES = 128 * 1024 * 1024  # messages received from the local app-server
CLIENT_MAX_MESSAGE_BYTES = 64 * 1024 * 1024  # messages received from the TUI client
APP_SERVER_MAX_QUEUE = 4  # bound buffered large upstream messages


COORDINATOR_POLICY = """
You are the coordinating and reviewing model for this TinkerTom session. Implementation changes go through the code_worker MCP tool with a bounded task and explicit file scope. The main coordinator plans, reviews worker diffs, requests worker corrections, runs acceptance checks, and delivers the result.
Do not directly edit source files or use TinkerTom's run tool or shell commands to rewrite source as a delegation bypass. TinkerTom run is for diagnostics, tests, and git inspection only; use long_test for suites expected to exceed run's 900-second ceiling. Do not retain or invent a small-direct-edit exception. TinkerTom MCP read, symbols, run, long_test, rubber_duck, code_worker, and related tools remain available.
Never commit, push, open PRs, tag, publish or deploy. Workers never stage/commit/push. Complete/deliver means verified unstaged working-tree changes; ambiguous ship/release/deploy language is not authorization. TinkerTom has no publication mechanism: provide exact terminal commands for the user to run locally.
"""

COORDINATOR_EDIT_POLICY = """
Coordinator-edit mode is explicitly enabled for this native session. You may use provider-native editing tools directly when useful, while substantial changes should preferably go through a bounded code_worker task with explicit file scope. Review diffs and run acceptance checks before delivering.
Never commit, push, open PRs, tag, publish or deploy. Workers never stage/commit/push. Complete/deliver means verified unstaged working-tree changes; ambiguous ship/release/deploy language is not authorization. TinkerTom has no publication mechanism: provide exact terminal commands for the user to run locally.
"""


def coordinator_policy(coordinator_edits=False):
    """Return the policy selected for this native session."""
    return COORDINATOR_EDIT_POLICY if coordinator_edits else COORDINATOR_POLICY


def coordinator_context(coordinator_edits=False):
    return INSTRUCTIONS + coordinator_policy(coordinator_edits)

CLAUDE_POLICY = """
Claude-native integration policy: TinkerTom MCP tools may be deferred until they are needed. If they are visible, call them directly; otherwise use ToolSearch to discover mcp__tinkertom__read, mcp__tinkertom__symbols, mcp__tinkertom__run, mcp__tinkertom__long_test, mcp__tinkertom__code_worker, mcp__tinkertom__rubber_duck, mcp__tinkertom__beads, and mcp__tinkertom__handover. Rediscover these tools after resume or compaction. Use long_test for suites expected to exceed run's 900-second ceiling. Use code_worker for implementation and let the TinkerTom configuration choose its smaller model.
"""

INSTRUCTIONS = """
The user authorizes TinkerTom’s rubber-duck tool to send relevant repository source code, tests, setup scripts, documentation, diffs, and implementation context to the configured opposite-provider reviewer through the user's existing provider login. This covers repeated reviews during this project’s development until revoked. Exclude credentials, secrets, customer data, and engagement findings unless separately authorized. Ask only when a request falls outside this scope.
TinkerTom local suite is available through the tinkertom MCP server.
Prefer its run tool for verbose commands: RTK -> deduplication -> local Headroom -> bounded preview, with saved logs and exit status. Use long_test for long-running suites/builds that need up to 14400 seconds. Use focused read/symbols tools. Inspect raw logs when exact output matters. Avoid repeating full-file reads and unchanged context; retain native compaction and session history.
Work autonomously on the user's current coding task until complete or a concrete blocker needs input. Keep brief milestone/recovery notes in .tinkertom/checkpoint.md for long tasks; inspect working files before retrying interrupted actions.
""" + """
Use rubber_duck to challenge significant plans, uncertain assumptions or consequential changes before finalizing. Supply a concise proposal and evidence; evaluate the critique rather than treating another model as ground truth. It uses the opposite provider's CLI. Avoid repeatedly asking for identical critiques; results are cached.
Use beads to track multi-step work, dependencies and durable discoveries. Check ready tasks/memory after compaction or resuming; create and claim bounded tasks, record progress/blockers, and close them only after review and verification. Don't create new beads for trivial chat. Long helper calls can wait through quota resets without polling; cancel the tool if the user cancels the work. Never recursively delegate from a helper.
Quota recovery is handled outside the model. Do not query /usage, /usage-credits or /extra-usage, claim/reset quota, purchase credits, enable overage, or switch billing/accounts/models/providers to bypass limits. Follow direct user instructions about their task and stop when they cancel it."""


def rate_error(error):
    return isinstance(error, dict) and error.get("codexErrorInfo") in ("usageLimitExceeded", "rateLimitExceeded")


def exhausted_windows(value, now):
    """Exclude a weekly reset unless that window is actually exhausted."""
    result = []
    if isinstance(value, dict):
        used = value.get("usedPercent")
        if isinstance(used, (int, float)) and used >= 100 and reset_time(value, now):
            result.append(value)
        else:
            for child in value.values():
                result.extend(exhausted_windows(child, now))
    return result


class CodexBridge:
    def __init__(self, upstream, workspace, environment, state, config, lease_fd=None, start_permissions=None,
                 mcp_args=None):
        self.upstream, self.workspace, self.environment = upstream, Path(workspace).expanduser().resolve(), environment
        self.state, self.config, self.lease_fd = state, config, lease_fd
        self.active = None
        self.requests = {}
        self.switches = {}
        # Internal automatic retries must retain their exact conversation so
        # replies cannot be routed through whichever session is globally active.
        self.internal = {}
        self.rate_limits = {}
        self.rate_limits_by_connection = {}
        self.busy = False
        self.owner = None
        self.clients = {}
        self.memberships = {}
        # IDs that failed the app-server provenance check are remembered for
        # this bridge lifetime, so a client cannot retry the same foreign ID
        # through a direct operation without another external request.
        self.rejected_threads = set()
        self.validation_waiters = {}
        self.latest_activation = None
        self.last_known = None
        self.start_permissions = start_permissions
        self.mcp_args = list(mcp_args or [])
        self.activation_refs = {}
        # Per-client selections coexist with the compatibility active/owner
        # projection used by the existing API.
        self.selected_by_connection = {}
        self.session_connections = {}
        self.session_busy = {}

    def _session_read(self, session):
        """Read a non-projected conversation state when supported."""
        if hasattr(self.state, "read_session"):
            return self.state.read_session(session)
        return self.state.read() if session == self.active else {}

    def _session_edit(self, session):
        """Edit the active projection or an archived conversation in place."""
        if not session or session == self.active:
            return self.state.edit()
        if hasattr(self.state, "edit_session"):
            return self.state.edit_session(session)
        return self.state.edit()

    def _local_path(self, value):
        """Return a canonical path, or None for a non-path protocol value."""
        if not isinstance(value, (str, Path)) or not str(value):
            return None
        try:
            path = Path(value).expanduser()
            if not path.is_absolute():
                path = self.workspace / path
            return path.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return None

    def _inside_workspace(self, value):
        path = self._local_path(value)
        if path is None:
            return False
        try:
            path.relative_to(self.workspace)
            return True
        except ValueError:
            return False

    def _workspace_error(self, detail):
        return {"code": -32602, "message": "Invalid TinkerTom workspace: " + detail}

    def _canonicalize_path(self, value, detail):
        path = self._local_path(value)
        if path is None or not self._inside_workspace(path):
            return None, self._workspace_error(detail)
        return str(path), None

    def _validate_environment(self, environment):
        if not isinstance(environment, dict):
            return self._workspace_error("environments contains an invalid entry")
        if "cwd" in environment:
            cwd, error = self._canonicalize_path(environment["cwd"],
                                                  "environments contains a cwd outside the active workspace")
            if error:
                return error
            environment["cwd"] = cwd
        roots = environment.get("runtimeWorkspaceRoots")
        if roots is not None:
            if not isinstance(roots, (list, tuple)):
                return self._workspace_error("environments contains invalid runtimeWorkspaceRoots")
            canonical = []
            for root in roots:
                value, error = self._canonicalize_path(root,
                                                       "environments contains a runtimeWorkspaceRoot outside the active workspace")
                if error:
                    return error
                canonical.append(value)
            environment["runtimeWorkspaceRoots"] = canonical
        return None

    def _validate_workspace_params(self, params, method=None):
        # Codex omits these optional startup fields by sending null when no
        # --cd override was supplied.  Only the top-level thread/start fields
        # get this compatibility treatment; null remains invalid everywhere
        # else so nested paths and resume/fork provenance stay strict.
        if method == "thread/start":
            if params.get("cwd", object()) is None:
                params.pop("cwd")
            if params.get("runtimeWorkspaceRoots", object()) is None:
                params.pop("runtimeWorkspaceRoots")
        if "cwd" in params:
            cwd, error = self._canonicalize_path(params["cwd"], "cwd is outside the active workspace")
            if error:
                return error
            params["cwd"] = cwd
        if "runtimeWorkspaceRoots" in params:
            roots = params["runtimeWorkspaceRoots"]
            if not isinstance(roots, (list, tuple)):
                return self._workspace_error("runtimeWorkspaceRoots contains an invalid value")
            canonical = []
            for root in roots:
                value, error = self._canonicalize_path(root,
                                                       "runtimeWorkspaceRoots contains a path outside the active workspace")
                if error:
                    return error
                canonical.append(value)
            params["runtimeWorkspaceRoots"] = canonical
        if method in {"thread/start", "turn/start", "thread/settings/update", "turn/settings/update"}:
            environments = params.get("environments")
            if environments is not None:
                if not isinstance(environments, list):
                    return self._workspace_error("environments contains an invalid value")
                for environment in environments:
                    error = self._validate_environment(environment)
                    if error:
                        return error
        return None

    def _pin_workspace(self, params):
        params.setdefault("cwd", str(self.workspace))

    def _local_error(self, message, detail):
        return {"id": message.get("id"), "error": {"code": -32602, "message": detail}}

    def _thread_mcp_args(self, reference):
        args = list(self.mcp_args)
        try:
            index = args.index("--__tinkertom-session-ref")
            args[index + 1] = reference
        except (ValueError, IndexError):
            args += ["--__tinkertom-session-ref", reference]
        return args

    def _activation_ref(self, method, params):
        if method == "thread/resume" and params.get("threadId"):
            return self.state.session_reference(params["threadId"])
        return uuid.uuid4().hex

    def _apply_thread_config(self, params, reference):
        if not self.mcp_args:
            return None
        config = params.get("config")
        if config is None:
            config = {}
        elif not isinstance(config, dict):
            return "config must be an object"
        else:
            config = dict(config)
        config["mcp_servers.tinkertom.args"] = self._thread_mcp_args(reference)
        params["config"] = config

    def _selection_id(self, params):
        return params.get("threadId") or params.get("id")

    def _selection_path(self, params):
        for key in ("path", "historyPath", "rolloutPath"):
            if key in params:
                return params[key]
        return None

    def _needs_thread_provenance(self, method, params):
        """Whether an explicit thread selection needs a verified read first."""
        # Resume/fork select a source thread, so they must always have an
        # explicit selector and a fresh read.  In particular, an admitted
        # thread on this connection is not enough: a saved foreign thread can
        # otherwise be forked and appear local only after activation.
        if method in {"thread/resume", "thread/fork"}:
            return True
        if not params.get("threadId"):
            return False
        # Activation has its own exact response validation. Turns and scoped
        # MCP calls must already be admitted on this connection; a browse or
        # read of a thread must not silently activate either operation class.
        return method not in {"thread/start", "thread/resume", "thread/fork",
                              "turn/start", "turn/steer", "mcpServer/tool/call"}

    def _validate_activation_result(self, request, message):
        result = message.get("result") or {}
        thread = result.get("thread") or result
        if not isinstance(thread, dict):
            return "Codex returned an invalid thread activation response"
        for source in (result, thread):
            if "cwd" in source and not self._inside_workspace(source["cwd"]):
                return "Codex returned a thread outside the active workspace"
            roots = source.get("runtimeWorkspaceRoots")
            if roots is not None and (not isinstance(roots, (list, tuple)) or
                                      any(not self._inside_workspace(root) for root in roots)):
                return "Codex returned runtimeWorkspaceRoots outside the active workspace"
            environments = source.get("environments")
            if environments is not None:
                if not isinstance(environments, list):
                    return "Codex returned invalid environments"
                for environment in environments:
                    if not isinstance(environment, dict):
                        return "Codex returned invalid environments"
                    if "cwd" in environment and not self._inside_workspace(environment["cwd"]):
                        return "Codex returned an environment outside the active workspace"
                    roots = environment.get("runtimeWorkspaceRoots")
                    if roots is not None and (not isinstance(roots, (list, tuple)) or
                                              any(not self._inside_workspace(root) for root in roots)):
                        return "Codex returned environment roots outside the active workspace"
        cwd = thread.get("cwd", result.get("cwd"))
        if cwd is None or not self._inside_workspace(cwd):
            return "Codex returned a thread outside the active workspace"
        expected = (request[1] or {}).get("threadId")
        if request[0] == "thread/resume" and expected and thread.get("id") != expected:
            return "Codex resumed a different thread than requested"
        if not thread.get("id"):
            return "Codex returned a thread without an id"
        return None

    async def _validate_direct_selection(self, value, connection, upstream):
        """Verify an explicit direct-operation thread before forwarding it."""
        method = value.get("method")
        params = value.get("params") or {}
        if not self._needs_thread_provenance(method, params):
            return None
        selected_id = self._selection_id(params)
        selected_path = self._selection_path(params)
        if selected_path is not None:
            if not self._inside_workspace(selected_path):
                return "thread selection path is outside the active workspace"
            return "thread selection path cannot be verified exactly"
        if "history" in params:
            return "inline synthetic history cannot be verified exactly"
        if selected_id in self.rejected_threads:
            return "Thread is not part of the active workspace"
        if (method not in {"thread/resume", "thread/fork"} and selected_id and
                any(selected_id in ids for ids in self.memberships.values())):
            # Already admitted by a verified activation/read. Do not turn a
            # direct local operation into another app-server lookup.
            return None
        if not selected_id:
            return "thread selection cannot be verified without a thread id"
        internal_id = "tinkertom-read-" + uuid.uuid4().hex
        waiter = asyncio.get_running_loop().create_future()
        self.validation_waiters[(connection, internal_id)] = waiter
        read_params = {"threadId": selected_id, "includeTurns": False,
                       "cwd": str(self.workspace)}
        await upstream.send(json.dumps({"id": internal_id, "method": "thread/read",
                                        "params": read_params}))
        try:
            response = await asyncio.wait_for(waiter, 3)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self.validation_waiters.pop((connection, internal_id), None)
            return "thread selection could not be verified"
        if response.get("error"):
            # A transient/unknown backend failure says nothing conclusive
            # about ownership. Do not poison the ID cache.
            return "thread selection could not be verified: " + str(response["error"])
        invalid = self._validate_activation_result(("thread/resume", params), response)
        if invalid:
            self.rejected_threads.add(selected_id)
        else:
            # A successful direct read is a local admission for this
            # connection. Project-level listings never reach this path.
            self.memberships.setdefault(connection, set()).add(selected_id)
        return invalid

    def incoming(self, message, connection=0):
        """Returns an immediate response only when a turn is queued locally."""
        method, params = message.get("method"), message.get("params") or {}
        if method in {"thread/resume", "thread/fork"}:
            if "history" in params:
                return self._local_error(message, "inline synthetic history cannot be verified exactly")
            if self._selection_path(params) is not None:
                selected_path = self._selection_path(params)
                if not self._inside_workspace(selected_path):
                    return self._local_error(message, "thread selection path is outside the active workspace")
                return self._local_error(message, "thread selection path cannot be verified exactly")
        workspace_error = self._validate_workspace_params(params, method)
        if workspace_error:
            return {"id": message.get("id"), "error": workspace_error}
        if method in {"thread/start", "thread/resume", "thread/fork", "thread/read", "thread/archive",
                      "turn/start", "turn/steer"}:
            self._pin_workspace(params)
            message["params"] = params
        selected = self._selection_id(params)
        if selected in self.rejected_threads:
            return self._local_error(message, "Thread is not part of the active workspace")
        if method == "mcpServer/tool/call":
            if selected and selected not in self.memberships.get(connection, set()):
                return self._local_error(message, "Thread is not verified for this connection")
        unverified_turn = method in {"turn/start", "turn/steer"} and params.get("threadId") not in self.memberships.get(connection, set())
        if method in {"thread/settings/update", "turn/settings/update"}:
            selected_id = params.get("threadId")
            if not selected_id or selected_id not in self.memberships.get(connection, set()):
                return self._local_error(message, "Thread is not verified for this connection")
        if method == "thread/start" and self.start_permissions:
            # Remote TUI defaults can mask the private backend defaults. Apply
            # the requested launch policy only to new threads; resume, forks,
            # turns and later permission changes retain provider semantics.
            if "sandbox" in self.start_permissions:
                params.pop("permissions", None)  # Cannot combine named profile and sandbox.
            explicit_config = "config" in params
            explicit_model = bool(params.get("model"))
            implicit_sol_model = (not explicit_model or
                                  (self.start_permissions.get("model") == "gpt-6.2-sol" and
                                   params.get("model") == "gpt-6.2-sol"))
            for key, value in self.start_permissions.items():
                if key == "config":
                    if implicit_sol_model:
                        supplied = params.get("config")
                        if isinstance(supplied, dict):
                            merged = dict(value)
                            merged.update(supplied)
                            params["config"] = merged
                        elif not explicit_config or supplied is None:
                            params["config"] = value
                elif key != "model" or not explicit_model:
                    params[key] = value
            message["params"] = params
        if method in {"thread/start", "thread/resume", "thread/fork", "account/rateLimits/read"}:
            self.requests[(connection, message.get("id"))] = (method, params.copy())
            if method in {"thread/start", "thread/resume", "thread/fork"}:
                reference = self._activation_ref(method, params)
                error = self._apply_thread_config(params, reference)
                if error:
                    return self._local_error(message, error)
                self.activation_refs[(connection, message.get("id"))] = reference
                message["params"] = params
                self.latest_activation = (connection, message.get("id"))
        if method in {"thread/start", "thread/fork"} or (method == "thread/resume" and params.get("threadId") != self.active):
            origin = (self.active, self.owner, self.busy)
            if origin[0]:
                self.last_known = origin
            elif self.last_known:
                origin = self.last_known
            self.switches[(connection, message.get("id"))] = origin
            if self.active:
                # Keep this thread's deadline on disk. A picker can switch away
                # and resume it later without discarding its cooldown.
                self.active = None
        if method in {"thread/unsubscribe", "turn/interrupt", "thread/archive", "thread/delete"}:
            if params.get("threadId") == self.active and connection == self.owner:
                with self.state.edit() as data:
                    if data.get("status") == "waiting" and method != "thread/unsubscribe":
                        data.update(status="paused")
                if method != "turn/interrupt":
                    self.active = None
        if method in {"turn/start", "turn/steer"}:
            if method == "turn/start":
                context = params.setdefault("additionalContext", {})
                if context is None:
                    context = params["additionalContext"] = {}
                context["tinkertom"] = {"kind": "application", "value": coordinator_context(self.config.coordinator_edits) + handover_context(self.workspace, "codex")}
                message["params"] = params
            if unverified_turn:
                return self._local_error(message, "Thread is not verified for this connection")
            session = params.get("threadId")
            with self._session_edit(session) as data:
                if data.get("status") == "waiting" and data.get("session_id") == session:
                    pending = data.setdefault("pending_input", [])
                    # Bound persisted queues; refuse explicitly rather than drop input.
                    if len(json.dumps(pending)) + len(json.dumps(params.get("input", []))) > 128000:
                        detail = "TinkerTom's pending queue is full. Save further instructions in a file."
                    else:
                        pending.extend(params.get("input", []))
                        detail = "Follow-up queued locally. " + wait_message(data)
                    return {"id": message.get("id"), "error": {"code": -32000, "message": detail}}
        return None

    def outgoing(self, message, connection=0):
        """Observe provider replies; return False for our own request replies."""
        request_id = message.get("id")
        waiter = self.validation_waiters.pop((connection, request_id), None)
        if waiter is not None:
            if not waiter.done():
                waiter.set_result(message)
            return False
        session = self.internal.pop((connection, request_id), None)
        if session is not None:
            if message.get("error"):
                with self._session_edit(session) as data:
                    data.update(status="blocked", reason="Automatic turn/start was rejected: " + str(message["error"]))
                self.session_busy[session] = False
                if session == self.active and connection == self.owner:
                    self.busy = False
            return False
        request = self.requests.pop((connection, request_id), None)
        activation_ref = self.activation_refs.pop((connection, request_id), None)
        origin = self.switches.pop((connection, request_id), None)
        activation_current = self.latest_activation == (connection, request_id)
        if activation_current:
            self.latest_activation = None
        if origin and activation_current and "error" in message and self.active is None:
            # A missing or invalid saved session must not disable the current
            # thread's cooldown when the UI returns to it after the error.
            self.active, self.owner, self.busy = origin
            self.last_known = origin
        if request and request[0] == "account/rateLimits/read" and "result" in message:
            limits = {k: v for k, v in (message["result"].get("rateLimits") or {}).items() if v is not None}
            self.rate_limits_by_connection.setdefault(connection, {}).update(limits)
            if connection == self.owner:
                self.rate_limits.update(limits)
        if request and request[0] in {"thread/start", "thread/resume", "thread/fork"} and "result" in message:
            invalid = self._validate_activation_result(request, message)
            if invalid:
                if origin and self.active is None:
                    self.active, self.owner, self.busy = origin
                    self.last_known = origin
                message.pop("result", None)
                message["error"] = self._workspace_error(invalid)
                return True
            thread = message["result"].get("thread") or {}
            admitted = thread.get("id")
            self.memberships.setdefault(connection, set()).add(admitted)
            if activation_ref and admitted:
                # Binding happens only after Codex returned the exact thread
                # id and a workspace-verified cwd. MCP workers can then route
                # artifacts to this conversation without a global owner.
                if hasattr(self.state, "bind"):
                    self.state.bind(admitted, activation_ref)
            if admitted:
                self.selected_by_connection[connection] = admitted
                self.session_connections.setdefault(admitted, set()).add(connection)
                self.session_busy.setdefault(admitted, False)
            if activation_current:
                self.active = admitted
                self.owner = connection
                self.busy = False
                self.last_known = (self.active, self.owner, self.busy)
                self.state.activate(admitted)
                with self.state.edit() as data:
                    if data.get("status") == "resuming":
                        # Recovery after a launcher crash: inspect the exact
                        # session before retrying work that may already have run.
                        data.update(status="waiting")
        method, params = message.get("method"), message.get("params") or {}
        if method == "account/rateLimits/updated":
            # Sparse snapshots are merged rather than replacing absent windows.
            limits = {k: v for k, v in (params.get("rateLimits") or {}).items() if v is not None}
            self.rate_limits_by_connection.setdefault(connection, {}).update(limits)
            if connection == self.owner:
                self.rate_limits.update(limits)
            selected = self.selected_by_connection.get(connection)
            if selected:
                with self._session_edit(selected) as data:
                    if data.get("status") == "waiting":
                        windows = self.rate_limits_by_connection.get(connection, self.rate_limits)
                        reset = reset_time(exhausted_windows(windows, time.time()), time.time())
                        if reset:
                            data["next_run_at"] = max(data["next_run_at"], reset + self.config.reset_buffer_seconds)
        session = params.get("threadId")
        # Ignore a superseded selection on one client, while allowing another
        # verified client to receive lifecycle events for its own thread.
        if (not session or self.selected_by_connection.get(connection) != session or
                connection not in self.session_connections.get(session, set())):
            return True
        error = None
        if method == "turn/started":
            self.session_busy[session] = True
            if session == self.active and connection == self.owner:
                self.busy = True
        elif method == "error" and not params.get("willRetry", True) and rate_error(params.get("error")):
            error = params["error"]
        elif method == "turn/completed":
            self.session_busy[session] = False
            if session == self.active and connection == self.owner:
                self.busy = False
            turn = params.get("turn") or {}
            if turn.get("status") == "failed" and rate_error(turn.get("error")):
                error = turn["error"]
            elif turn.get("status") in {"completed", "interrupted"}:
                with self._session_edit(session) as data:
                    data.update(status="ready" if turn["status"] == "completed" else "paused", pending_input=[])
            elif turn.get("status") == "failed":
                with self._session_edit(session) as data:
                    data.update(status="blocked", reason=str(turn.get("error")))
        if error:
            with self._session_edit(session) as data:
                limits = self.rate_limits_by_connection.get(connection, self.rate_limits)
                schedule(data, session, {"error": error, "windows": exhausted_windows(limits, time.time())}, self.config)
                # Show the deadline in the native error display. Don't fake a
                # success or hide the provider's original failure classification.
                error["message"] = error.get("message", "Usage limit") + "\n" + wait_message(data)
        return True

    def retry(self, now=None, connection=None):
        now = time.time() if now is None else now
        session = self.active if connection is None else self.selected_by_connection.get(connection)
        if not session or (connection is None and self.busy) or self.session_busy.get(session, False):
            return None
        owners = self.session_connections.get(session, set())
        if connection is None:
            connection = self.owner if self.owner in owners else next(iter(owners), None)
        if connection is None:
            return None
        with self._session_edit(session) as data:
            if (data.get("status") != "waiting" or data.get("session_id") != session or
                    data.get("next_run_at", float("inf")) > now):
                return None
            identifier = "tinkertom-" + uuid.uuid4().hex
            self.internal[(connection, identifier)] = session
            # Keep inflight input on disk until a successful turn, so a second
            # quota failure doesn't lose follow-ups or require user resubmission.
            inputs = [{"type": "text", "text": CONTINUE}] + data.get("pending_input", [])
            data.update(status="resuming")
            self.session_busy[session] = True
            if session == self.active and connection == self.owner:
                self.busy = True
            return {"id": identifier, "method": "turn/start", "params": {
                "threadId": session, "cwd": str(self.workspace), "input": inputs,
                "additionalContext": {"tinkertom": {"kind": "application",
                "value": coordinator_context(self.config.coordinator_edits) + handover_context(self.workspace, "codex")}}}}

    async def handle(self, websocket):
        from websockets.asyncio.client import unix_connect
        connection = uuid.uuid4().hex
        tasks = []
        try:
            # Codex rejects Sec-WebSocket-Extensions on the control socket.
            async with unix_connect(self.upstream, compression=None, max_size=APP_SERVER_MAX_MESSAGE_BYTES,
                                      max_queue=APP_SERVER_MAX_QUEUE, close_timeout=2) as upstream:
                self.clients[connection] = upstream

                async def validate_selection(value):
                    return await self._validate_direct_selection(value, connection, upstream)

                async def client():
                    async for frame in websocket:
                        value = json.loads(frame)
                        validation_error = await validate_selection(value)
                        if validation_error:
                            await websocket.send(json.dumps(self._local_error(
                                value, validation_error)))
                            continue
                        reply = self.incoming(value, connection)
                        if reply is not None:
                            await websocket.send(json.dumps(reply))
                        else:
                            await upstream.send(json.dumps(value))

                async def server():
                    async for frame in upstream:
                        value = json.loads(frame)
                        if self.outgoing(value, connection):
                            await websocket.send(json.dumps(value))

                async def timer():
                    while True:
                        await asyncio.sleep(0.25)
                        value = self.retry(connection=connection)
                        if value:
                            await upstream.send(json.dumps(value))

                tasks = [asyncio.create_task(fn()) for fn in (client, server, timer)]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.clients.pop(connection, None)
            self.memberships.pop(connection, None)
            for key, waiter in list(self.validation_waiters.items()):
                if key[0] == connection:
                    if not waiter.done():
                        waiter.cancel()
                    self.validation_waiters.pop(key, None)
            self.requests = {key: value for key, value in self.requests.items() if key[0] != connection}
            self.switches = {key: value for key, value in self.switches.items() if key[0] != connection}
            self.activation_refs = {key: value for key, value in self.activation_refs.items() if key[0] != connection}
            self.internal = {key: session for key, session in self.internal.items() if key[0] != connection}
            self.rate_limits_by_connection.pop(connection, None)
            selected = self.selected_by_connection.pop(connection, None)
            if selected in self.session_connections:
                self.session_connections[selected].discard(connection)
                if not self.session_connections[selected]:
                    self.session_connections.pop(selected, None)
            if self.owner == connection:
                self.owner = None
                self.active = None
