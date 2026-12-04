# Ecosystem radar

The ecosystem radar is an advisory, provider-neutral aid for finding configured web-source leads and public GitHub projects that may fit a registered project. It can suggest, justify, or challenge a candidate; it does not decide or integrate anything. Human triage remains required. There is no automatic installation, exploitation, or integration.

## Register a project and portable state

`--name` is the project display name, not the user's personal name. For example, from `/home/borgor/pentest-mcp-agent`:

```sh
cd /home/borgor/pentest-mcp-agent
tinkertom radar register --name Pentest-MCP-Agent \
  --purpose "authorized security testing with MCP" \
  --interest MCP \
  --interest "evidence-backed web pentesting" \
  --interest "prompt-injection defenses" \
  --interest "multi-agent orchestration" \
  --interest "Go security tools" \
  --platform linux --platform macos \
  --constraint Python \
  --exclude "automatic integration" \
  --exclude "unbounded exploitation"
tinkertom radar run
```

`register` is safe and repeatable. It scans the project directory to generate the manifest and CycloneDX SBOM context used by the radar. Each project gets a stable 64-hex-character identity in `<project>/.tinkertom/.project-id`; do not copy or edit that file. Project-local state is kept in `.tinkertom`, while the radar database and configuration live under `TINKERTOM_RADAR_HOME` when set. Otherwise Linux/Kali uses `$XDG_STATE_HOME/tinkertom/radar` when `XDG_STATE_HOME` is set, or `~/.local/state/tinkertom/radar`; macOS uses `~/Library/Application Support/TinkerTom/radar`. These paths preserve the platform-specific state layout and are private.

The separate, explicit delivery command is local-only:

```sh
tinkertom radar send --github-id 123456
```

This is an explicit local advisory handoff to the current project session. Afterwards, ask that session's Codex/Claude TinkerTom coordinator to inspect usefulness and propose a plan. It never installs, modifies, executes, publishes, or integrates a project automatically.

## Sources and collection

Create `$TINKERTOM_RADAR_HOME/sources.json` (or the platform state directory above). Version 1 has this schema:

```json
{
  "version": 1,
  "sources": [
    {
      "name": "python-news",
      "url": "https://example.org/feed.xml",
      "kind": "rss",
      "interval_seconds": 3600,
      "max_items": 25,
      "enabled": true
    }
  ]
}
```

Configured general web sources may be RSS, Atom, JSON Feed, or bounded HTML link extraction. This is where blogs and other resources are added; the radar is not limited to GitHub and does not recursively crawl the web. Fetching, parsing, and bounded scraping are deterministic ordinary code, not work performed by Luna or any model. GitHub links receive public repository verification; GitHub search discovery, trend observations, and bounded re-verification use the public API. `GITHUB_TOKEN` or `GH_TOKEN` may improve API limits and are never sent to reviewer models or written into radar state.

Each enabled source is fetched at most once when due. The source configuration accepts only the implemented fields `name`, `url`, `kind`, `interval_seconds`, `max_items`, and `enabled`; source limits and URL validation remain bounded by the implementation.

## Scheduler and matching

The scheduler uses one persistent lease and bounded budgets for source polling, public GitHub discovery, candidate re-verification/evidence collection, deterministic assessment, and bounded deep opposite-provider reviews. A live lease causes a skipped cycle. The dashboard's optional interval scheduler uses the same bounded cycle and lease.

Language fit is derived from detected manifest families and language-specific dependency ecosystems, then compared with bounded candidate metadata. Cross-language candidates such as Go ARTEX remain eligible: they receive a `language_integration` advisory with service, CLI, or architecture guidance rather than automatic rejection. Unknown language data does not create a mismatch.

Matching is deterministic and lightweight: normalized project annotations, supported capability/dependency tokens, and normalized public candidate metadata produce a repeatable score, reasons, conflicts, and recommendation. Higher-scoring candidates can receive a deep opposite-provider review. Prompt-injection safety is advisory and independent from the recommendation. A clean bounded scan means no indicators were found, not that a source is safe; incomplete coverage is reported as such.

## Parent identity and dashboard

Codex and Claude are both supported, but one long-running dashboard process has one chosen parent identity at a time. That identity selects the configured opposite-provider deep reviewer. Deterministic source fetching and scraping are not performed by Luna or any model.

Authorized-security routing is precise: a Codex parent uses the configured Claude/Opus primary reviewer; only a recognized explicit first-person security-policy refusal may use the isolated configured Codex/Daybreak Blue low-reasoning fallback. A Claude parent uses the configured Codex/Daybreak Blue reviewer. There is no fallback for quota or limits, blocked or cancelled work, generic errors, or malformed output. Models never perform HTTP fetching or scraping.

### One cycle

From `/home/borgor/pentest-mcp-agent`, run exactly one of these commands:

```sh
cd /home/borgor/pentest-mcp-agent
TINKERTOM_CONFIG_PATH=$PWD/.tinkertom/native/codex/config.json TINKERTOM_PROVIDER=codex TINKERTOM_PROFILE=authorized_security GH_TOKEN="$(gh auth token)" /home/borgor/TinkerTom/.tools/bin/tinkertom radar run
```

```sh
cd /home/borgor/pentest-mcp-agent
TINKERTOM_CONFIG_PATH=$PWD/.tinkertom/native/claude/config.json TINKERTOM_PROVIDER=claude TINKERTOM_PROFILE=authorized_security GH_TOKEN="$(gh auth token)" /home/borgor/TinkerTom/.tools/bin/tinkertom radar run
```

Use `/home/borgor/TinkerTom/.tools/bin/tinkertom radar status` only when raw JSON is desired.

From `/home/borgor/pentest-mcp-agent`, run one of these parent configurations in the foreground:

```sh
cd /home/borgor/pentest-mcp-agent
TINKERTOM_CONFIG_PATH=$PWD/.tinkertom/native/codex/config.json \
TINKERTOM_PROVIDER=codex \
TINKERTOM_PROFILE=authorized_security \
GH_TOKEN="$(gh auth token)" \
/home/borgor/TinkerTom/.tools/bin/tinkertom radar dashboard --port 8766 --interval 3600
```

```sh
cd /home/borgor/pentest-mcp-agent
TINKERTOM_CONFIG_PATH=$PWD/.tinkertom/native/claude/config.json \
TINKERTOM_PROVIDER=claude \
TINKERTOM_PROFILE=authorized_security \
GH_TOKEN="$(gh auth token)" \
/home/borgor/TinkerTom/.tools/bin/tinkertom radar dashboard --port 8766 --interval 3600
```

`GH_TOKEN="$(gh auth token)"` is an inline environment assignment; do not echo the token. The foreground terminal must remain open. For persistence, put the same command and environment in your existing supervisor (systemd user, launchd, or tmux); this document does not prescribe an unverified service unit.

`radar status` emits raw machine-readable JSON and can be large. `radar dashboard` is the human view: repository rows are collapsed by default, and each summary contains a project-specific `Interest` percentage. That percentage is deterministic relevance only; it does not measure quality, popularity, or safety. The summary also shows match, review, and safety state; expansion reveals the full existing assessment, review, and evidence detail. Operational panels are collapsed as well. Everything remains advisory and read-only; recommendations and any integration still require explicit human approval and live inspection.

For this host, expose the dashboard on a separate Tailscale port:

```sh
tailscale serve --bg --https=8443 localhost:8766
tailscale serve status
```

Open [https://borgorshop-kalibaremetal.tail58ebaf.ts.net:8443/](https://borgorshop-kalibaremetal.tail58ebaf.ts.net:8443/). Do not reset or replace the existing HTTPS 443 → `localhost:8765` route. Do not claim that the command above has been executed or deployed; it is a manual host-specific instruction. Keep access control and network exposure appropriate for your environment.
