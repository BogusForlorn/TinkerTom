# Native provider UI

```sh
cd /your/project
tinkertom codex
TinkerTom claude
```

Both spellings reach the same Python entry point. With no provider, Codex is selected. Plain native launches use the `general` rubber-duck profile; use `tinkertom codex pentest` or `tinkertom claude pentest` for the `authorized_security` profile. The exact leading mode token is consumed, while every later provider argument is preserved. To pass a literal leading provider argument or prompt named `pentest`, use the provider separator: `tinkertom codex -- pentest`. Enter prompts directly in the actual provider interface. Native slash commands, menus, history, model selection, MCP connections and repository instructions remain provider features. The wrapper doesn't implement a replacement chat or intercept keyboard input.

Native role matrix: normal Claude uses the project/CLI model; `claude pentest` defaults to `claude-opus-4-6` as coordinator, with Sonnet coding workers and `gpt-daybreak-blue-latest` Claude-parent authorized-security rubber-duck reviews. Explicit Claude `--model`/`--model=...` wins, then project `model`, then `claude_pentest_model`. Native Claude uses dynamic MCP discovery (`ENABLE_TOOL_SEARCH=auto` by default), so large tool schemas stay out of the context window and normal compaction remains effective; fixed tool schemas cannot be compacted. Successful compaction clears stale wait state; queued prompts remain durable and are replayed through exact resume. This is not quota bypass: a genuine next rate limit schedules another normal wait. It denies built-in `Edit`, `Write`, `NotebookEdit`, and `Bash` even in YOLO mode. Implementation goes through `code_worker`; `run`/shell are for diagnostics, tests and git inspection, not source rewriting. Pentest does not change provider permissions.
Native compaction is provider-native. TinkerTom passes Codex's `model_auto_compact_token_limit` and `model_auto_compact_token_limit_scope="total"` at the configured 130,000-token default (110,000..150,000). Claude receives official `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=75` and `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, calculated to approximate the same target. `ENABLE_TOOL_SEARCH` remains `auto`/deferred; TinkerTom does not estimate or preload transcripts. The constrained `handover` MCP lifecycle primitive is explicit-only; provider `/handover` skills drive it, and those skills are installed in both managed provider skill paths. Installer symlink or unowned conflicts are rejected.

## Local tools

Each invocation adds an MCP server named `tinkertom`:

| Tool | Purpose |
| --- | --- |
| `run` | Execute a command once; RTK, repeated-line reduction, local Headroom, then bounded output. Preserve exit status and save logs. |
| `read` | Read a focused line range or Python definition. |
| `symbols` | Find Python definitions before reading their bodies. |
| `wait_status` | Read the local wait deadline and queue count without a provider request. |
| `rubber_duck` | Opposite-provider CLI critique using the configured model selected by the project review profile. |
| `code_worker` | Bounded implementation using GPT-5.6 Luna or Sonnet; coordinator reviews the changes. |
| `handover` | Constrained MCP lifecycle primitive driven by the provider `/handover` skill for an explicit-only verified handoff, then stop for the target provider. |
| `beads` | Persistent local tasks, dependencies and memory. |

See [model roles, Beads and helper controls](agents.md). These tools are enabled by default and can be disabled in project configuration.

Claude and Codex receive a `PreToolUse` Bash hook that blocks Git mutations and publication commands. Claude's optional compression setting controls only rewriting; the safety guard remains installed. Codex may request a one-time trust review for the local hook. Compound shells, wrappers and `sh -c` strings are recursively checked, and built-in file tools remain untouched. The classifier is good-faith only: the hook can fail open (for example on a hook error, malformed payload or a command it cannot parse), scripts or other tools can bypass it, and an explicit URL push may not update local remote-tracking refs. After each worker attempt TinkerTom compares a Git snapshot (HEAD, index, refs, stash list; ordinary working-tree edits are ignored) and blocks on any change, but this only detects the change and does not undo it. Publication remains user-terminal only. This is command-output compression, not full-transcript compression or an API proxy. Exact output is available through `raw`; raw output can be large.
Review roles are distinct: the coordinator reviews worker diffs; TinkerTom `rubber_duck` is the dedicated opposite-provider, read-only MCP reviewer; Codex `/review` and Claude `/security-review` are provider built-ins, not interchangeable general reviewers.

The MCP server can also be configured manually in clients that support stdio:

```json
{
  "command": "/root/TinkerTom/.venv/bin/python",
  "args": ["-m", "tinkertom", "-C", "/absolute/project", "mcp"]
}
```

An MCP connection alone provides the tools. **Automatic waking requires the TinkerTom launcher to keep running**; a quota-limited model cannot reliably call a skill or tool to wake itself.

## What happens at a quota limit

**Codex:** the native TUI connects over a private local Unix socket to TinkerTom's bridge, which runs one shared installed Codex app-server. The bridge supports additional client connections used by `/resume` and isolates their request IDs. It forwards provider messages and watches structured failure notifications for the active thread. It saves the normal reset deadline. At that deadline, after the failed turn has ended, it submits one continuation to that same thread. No terminal key is injected, so the wrapper cannot accidentally press a quota-credit button. Ordinary provider slash-command requests pass through.

**Claude:** per-invocation lifecycle hooks record the exact session and a `StopFailure` event with `error: rate_limit`. The launcher keeps the native UI open while waiting. At the deadline it terminates the failed UI process, restores the terminal, and starts `claude --resume EXACT_SESSION_ID` with a short continuation and queued follow-ups. This reopens the UI; it does not preserve an unsent editor draft. Submit a follow-up to queue it before the reset if you need to keep it. The adapter requires a Claude version supporting `StopFailure` hooks.

For both adapters:

- Use an unambiguous reset timestamp or retry delay with the configured buffer (30 seconds by default). Otherwise wait five hours **from detecting the failure**, which may be later than the provider's actual reset.
- Respect a later exhausted weekly window when the provider supplies it. Do not delay until a weekly reset merely because a non-exhausted weekly window exists.
- Make no model requests during the cooldown. Submitted follow-ups are saved locally for the retry. The native UI may show a local “queued” error/blocked-prompt notice until the retry.
- Do not issue `/usage`, claim a manual reset, buy credits, enable extra usage, or switch accounts, providers or billing routes. Ordinary usage can still count toward the provider's shared weekly allowance; existing account billing settings remain in force.
- Keep working in the existing native conversation after the retry. Native task completion is the provider's normal agent behavior. It does **not** run the headless supervisor's JSON completion-report and acceptance-command loop; use `start --verify ...` when you need that separate contract.

## Closing, restarting and detaching

Normal native exit stops this launcher; closing the terminal is not detaching. Explicitly interrupting a waiting Codex thread pauses its continuation. Switching to another thread stops waking the old one while it is inactive; `/resume` restores its saved deadline and queued input. Opening and cancelling the session picker leaves the active thread unchanged. Pending deadlines are stored in `.tinkertom/native/PROVIDER/state.json`, with per-session archives under `sessions/`; `tinkertom native-status` displays the active state. A launcher restart with no extra provider arguments reopens its saved waiting session. A machine crash still requires restarting the launcher, and an interrupted retry can be delivered again. Check files before repeating side effects.

Conversation-local routing uses `.tinkertom/native/PROVIDER/sessions/<sha256(workspace,provider,exact-session)>/`. The provider-level `state.json` remains an active compatibility projection and the old `sessions/<sha256(session-id)>.json` archive remains readable; foreign paths and unverified launch references never bind or fall through to another conversation. Codex Bash events resolve their exact thread ID against the two durable local binding copies because the shared app-server cannot provide one process-global ref; Claude keeps exact per-process ref validation. Codex binds only after an exact thread response with a workspace-local cwd. Claude binds after guarded `SessionStart` identity validation. Beads, the coding-worker lease, and project options stay project-global; command logs and helper request/state/log records use the verified session directory. MCP `run` retains the explicit workspace as its execution cwd, while only the native Bash wrapper preserves a nested provider event cwd. Focused tests cover two conversations, switching, stale/foreign references, legacy reads, and project-lock isolation. Linux fixture and offline app-server transport checks do not make live provider calls.

For a terminal you can detach and return to, use tmux:

```sh
tmux new -s tinkertom
tinkertom codex
# Ctrl-B, then D
tmux attach -t tinkertom
```

TinkerTom's `--detach` is reserved for `start`, which runs a headless task. That interface has its own task IDs, `attach`, `send`, acceptance checks and service recovery. Those commands don't attach to native UI sessions.

If an ongoing native Claude session was started outside tmux, there is currently no built-in way to detach that running terminal. From another terminal in the same project, run `tinkertom native-status` and note the Claude `session_id`. Finish or interrupt the current operation and exit the old Claude UI, then resume it inside tmux:

```sh
cd /your/project
tmux new -s tinkertom-claude
tinkertom claude --resume SESSION_ID
# Detach: Ctrl-B, then D
# Return later: tmux attach -t tinkertom-claude
```

The saved conversation and main-session cooldown survive this move; an in-flight helper MCP call does not. If the session was idle rather than waiting on quota, submit a continuation prompt after resuming to restart work.

## Configuration and verification

Provider arguments pass through, for example `tinkertom codex --model MODEL`, `tinkertom codex resume SESSION_ID`, or `tinkertom claude --resume SESSION_ID`. Claude explicit resumes and forks must name a verified transcript from the current project; a picker/continue selection is accepted only when Claude supplies the same local transcript provenance. Foreign, malformed or ambiguous selections fail before launch with a diagnostic; use a fresh Claude session or an exact verified local UUID. TinkerTom reserves `--tt-standard` for normal provider permissions and `--tt-executable PATH` for selecting a CLI binary. The selected native profile is written to the session config snapshot used by MCP rubber-duck calls; headless `start`/`chat` tasks continue to use their project TOML profile. It uses the current directory; put `-C DIR` before the provider to override it. Custom remote Codex endpoints are not supported because the bridge needs its local backend.

Native Codex defaults to `gpt-6.2-sol` with `xhigh` reasoning for general launches and `gpt-daybreak-blue-latest` for authorized-security launches, with approval `never` and `workspace-write`; an explicit project `codex_native_model`, provider model, reasoning, permission, sandbox or config flag wins. The native Codex model is a separate `codex_native_model` setting, so Claude launches are unaffected. Explicit `permissions = "yolo"` maps to `never` plus `danger-full-access`; a config-less native launch no longer implies YOLO. For Claude running as root in YOLO mode, TinkerTom sets `IS_SANDBOX=1` in the child environment and passes `--dangerously-skip-permissions`. Automatic retries preserve both settings. The same launch environment is used by headless Claude tasks. The variable tells Claude to treat the environment as sandboxed; it does not create filesystem or network isolation, and isn't exported globally or added to Codex launches. Native standard mode retains the provider's normal permission UI; MCP `run` executes as the local OS user rather than inside the provider's shell sandbox.

Normal autonomous native Codex launches pre-approve TinkerTom's own MCP tools, including fresh, resumed, and saved-wait launches. Explicit provider permission/profile or sandbox flags retain prompts; skills are instruction bundles with no per-call approval. This setting does not pre-approve unrelated MCP servers, and provider/org policies or MCP elicitation may still prompt. TinkerTom MCP commands/helpers execute with the local OS user's privileges and are not bounded by Codex `workspace-write`; Codex built-in shell/files remain `workspace-write`.

For native Codex, TinkerTom applies those defaults to the private app-server and new-thread creation requests. Explicit CLI permission/profile selections take precedence over the new-thread default; resume requests and subsequent permission changes pass through unchanged. It does not inject a permission override flag into the remote TUI. Codex 0.154.0 rejects such UI overrides when resuming a remote task, including through `/resume`. Here “remote” refers to the UI's connection to the local TinkerTom bridge; it doesn't require a second machine. Use the project `permissions` setting or provider flags to select another policy. Provider policy checks still apply.

Global Codex/Claude configuration files aren't edited. Explicit Claude `--settings` are merged with TinkerTom's hook configuration. Disabling customizations, hooks, or MCP tools in the native client disables the associated integration.

Validated locally against **Codex CLI 0.153.4**, including selecting a previous conversation with native `/resume`, the `/model` menu and `/mcp` showing all seven tools connected after resuming, without a model prompt. Its app-server transport is experimental; CLI changes can require adapter updates. **Claude Code 2.1.266** is installed; helper CLI arguments were checked locally. Its reset/retry lifecycle is tested with a terminal fixture. Both adapters have simulated reset/retry and per-session restoration tests. Live helper model calls and a real five-hour authenticated quota cycle haven't been tested.

An isolated **Codex CLI 0.154.0** installation reproduced the remote-resume permission error with the old UI flag. With the fix, fresh sessions, an exact saved-session resume and startup recovery of a saved cooldown all retained YOLO mode and all seven MCP tools. The cooldown deadline remained unchanged. The in-UI `/resume` picker opened, but automated selection of the synthetic fixture did not complete, so that interaction still needs validation on 0.154.0. These checks created a fixture conversation without calling a model, then archived it; they did not update the system Codex installation or validate a real five-hour provider reset.

References: [Codex app-server](https://developers.openai.com/codex/app-server/), [Claude lifecycle hooks](https://code.claude.com/docs/en/hooks), [Claude CLI options](https://code.claude.com/docs/en/cli-reference), [MCP stdio](https://modelcontextprotocol.io/specification/2025-03-26/basic/transports).
