# Ecosystem radar

The ecosystem radar is an advisory, provider-neutral aid for finding configured web-source leads and public GitHub projects that may fit a registered project. It can suggest, justify, or challenge a candidate; it does not decide or integrate anything. Human triage remains required. There is absolutely no automatic install or integration.

## Portable setup and state

Run these commands from each project directory:

```sh
tinkertom radar register --name my-project --purpose "developer tooling" \
  --interest python --interest rust --platform linux --constraint ">=3.11"
tinkertom radar run
tinkertom radar status
tinkertom radar dashboard
```

`register` is repeatable for multiple project directories. Each project gets a stable 64-hex-character identity in `<project>/.tinkertom/.project-id`; do not copy or edit that file. Project-local state is kept in `.tinkertom`, while the radar database and configuration live under `TINKERTOM_RADAR_HOME` when set. Otherwise Linux/Kali uses `$XDG_STATE_HOME/tinkertom/radar` when `XDG_STATE_HOME` is set, or `~/.local/state/tinkertom/radar`; macOS uses `~/Library/Application Support/TinkerTom/radar`. State directories are private.

The capability manifest is a bounded, versioned semantic snapshot of supported local project files and annotations. A changed manifest produces a new history entry containing a CycloneDX 1.6 SBOM; unchanged manifest/SBOM pairs are not duplicated.

The separate, explicit delivery command is local-only:

```sh
tinkertom radar send --github-id 123456
```

It selects the current registered project and writes an advisory only under that project’s `.tinkertom/advisories`. Delivery never starts a worker. Reading or acknowledging an advisory is explicit, and any integration still requires your separate approval and live repository inspection. `send` does not install, modify, execute, publish, or integrate a project.

## Sources and collection

Create `$TINKERTOM_RADAR_HOME/sources.json` (or the platform state directory above). Version 1 has this exact top-level schema; no additional keys are accepted:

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

`version` is `1`; `sources` contains at most 32 objects. Each source object accepts only the implemented keys `name`, `url`, `kind`, `interval_seconds`, `max_items`, and `enabled`; `name` and `url` are required, while the other fields have the documented defaults. `name` is unique, 1–32 lowercase characters, starts with `[a-z]`, and its remaining characters match `[a-z0-9_-]`. `url` must be an HTTPS URL without credentials, fragments, or a non-443 port. `kind` is `auto`, `rss`, `atom`, `json_feed`, or `html` (default `auto`); `interval_seconds` defaults to 3600 and is 60–604800; `max_items` defaults to 25 and is 1–100; `enabled` defaults to `true`.

Each enabled source is fetched at most once when due. The deterministic parser handles RSS, Atom, JSON Feed, or HTML anchors and stores bounded link/title metadata. It does not perform a general crawl, use model scraping, or ask Luna to perform HTTP scraping: network fetching and parsing are ordinary deterministic code. GitHub links receive public repository verification; GitHub search discovery, trend observations, and bounded re-verification use the public API. `GITHUB_TOKEN` or `GH_TOKEN` may be supplied to improve GitHub API limits; neither is sent to reviewer models or written into radar state.

## Scheduler

Create `$TINKERTOM_RADAR_HOME/scheduler.json` to override the defaults. Version 1 requires this complete key set (missing or extra keys are invalid):

```json
{
  "version": 1,
  "max_projects": 8,
  "max_source_leads": 25,
  "max_github_candidates": 20,
  "max_evidence": 10,
  "max_reverification": 10,
  "max_assessments": 50,
  "max_deep_reviews": 3,
  "min_review_score": 0.0,
  "lease_duration_seconds": 300
}
```

Defaults are the values shown. `max_projects` is 1–64; source leads are 0–250; GitHub candidates, evidence, and re-verification are each 0–120; assessments are 0–500; deep reviews are 0–32; `min_review_score` is 0.0–1.0; and the lease is 30–86400 seconds. A cycle acquires one persistent lease, then stages work as: source polling → public GitHub discovery → candidate re-verification/evidence collection → deterministic assessment → bounded deep opposite-provider reviews. Each stage consumes its configured global budget, records a small structural result, and releases the lease; a live lease causes a skipped cycle. The dashboard’s optional interval scheduler uses the same bounded cycle and lease.

## Matching and review

Matching is deterministic and lightweight: normalized project annotations, supported capability/dependency tokens, and normalized public candidate metadata produce a repeatable score, reasons, conflicts, and recommendation. Higher-scoring candidates can receive a deep opposite-provider review. Reviews expose terminal verdicts and any disagreement with the deterministic recommendation in CLI/MCP results and the dashboard.

Codex and Claude are both supported. Normal deep review follows opposite-provider configured routing; with Claude coordinator the Codex security route is already the reviewer in `authorized_security`. Only a Codex-parent `authorized_security` review whose primary configured Claude reviewer returns a recognized explicit first-person policy refusal may take one sessionless, non-MCP-exposed configured Codex/Daybreak security fallback at low reasoning. It must not trigger for blocked, cancelled, generic errors, malformed output, or ordinary reviews.

Prompt-injection safety is advisory and independent from recommendation. A bounded deterministic scan checks repository metadata and collected evidence for structural indicators such as control characters, instruction takeover, exfiltration, tool-execution, and concealment patterns. Raw repository/feed prose, URLs, and snippets never reach reviewer models; reviewers receive structural fields, hashes, bounded safety findings, and evidence identity. A clean report means no bounded indicators were found, not that the source is safe. Incomplete coverage is reported as such, and absence of findings is never proof of safety.

## Advisory flow and dashboard

The flow is explicit: inspect the status/verdict, run `radar send --github-id ID` if you choose to deliver it, then use the coordinator-only `ecosystem_advisories` inbox actions `list`, `read`, and `acknowledge` (or inspect the resulting file under `.tinkertom/advisories`). Delivery writes only that advisory directory and never triggers a worker. The advisory is untrusted data; integration requires separate user approval and live inspection. No automatic installation or integration exists anywhere in this flow.

`radar status` prints the read-only snapshot. `radar dashboard` binds to loopback at `http://127.0.0.1:8765` by default; `--port 0` chooses an ephemeral port, and `--interval 0` disables its in-process periodic scheduler. The page visibly displays each candidate’s GitHub numeric ID, deterministic assessment, safety state, review verdict, provider/model metadata, and disagreement state. It accepts read-only GET/HEAD routes only.

For access from your tailnet, the current Tailscale Serve syntax is:

```sh
tailscale serve --bg localhost:8765
tailscale serve status
tailscale serve --bg localhost:8765 off
```

See the official [Tailscale Serve CLI reference](https://tailscale.com/docs/reference/tailscale-cli/serve). Tailscale hostnames may proxy the loopback dashboard, but this is local/Tailscale read-only tooling, not an adversarially hardened public web application or an internet-facing security boundary. Keep access control and network exposure appropriate for your environment.
