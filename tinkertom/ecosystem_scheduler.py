"""Persistent, bounded, synchronous radar scheduling."""
from __future__ import annotations

import asyncio
import json
import math
import inspect
import sqlite3
import os
import secrets
import threading
import socket
import ssl
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from urllib.error import HTTPError, URLError
from .ecosystem import (RadarStore, EvidenceQuotaExceeded, _bounded_utc, deterministic_match, semantic_manifest_digest,
                        collect_manifest, review_currency_key, REVIEW_PROMPT_SCHEMA)
from .ecosystem_safety import RULESET_VERSION
from .ecosystem_github import MAX_QUERIES, GitHubClient, discover_public_repositories, reverify_public_repositories, collect_candidate_evidence
from .ecosystem_sources import WebSourceClient, load_source_configs, poll_configured_sources

MAX_CONFIG_BYTES = 64 * 1024
_CONFIG_KEYS = {"version", "max_projects", "max_source_leads", "max_github_candidates", "max_github_queries", "max_evidence",
                "max_reverification", "max_assessments", "max_deep_reviews", "min_review_score", "lease_duration_seconds"}

@dataclass(frozen=True)
class SchedulerConfig:
    version: int = 1
    max_projects: int = 8
    max_source_leads: int = 25
    max_github_candidates: int = 20
    max_github_queries: int = 8
    max_evidence: int = 10
    max_reverification: int = 10
    max_assessments: int = 50
    max_deep_reviews: int = 3
    min_review_score: float = 0.0
    lease_duration_seconds: int = 300

    def __post_init__(self):
        if self.version != 1: raise ValueError("unsupported scheduler config version")
        bounds = {"max_projects": (1, 64), "max_source_leads": (0, 250), "max_github_candidates": (0, 120), "max_github_queries": (0, 120),
                  "max_evidence": (0, 120), "max_reverification": (0, 120), "max_assessments": (0, 500),
                  "max_deep_reviews": (0, 32), "lease_duration_seconds": (30, 86400)}
        for name, (low, high) in bounds.items():
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high: raise ValueError("invalid scheduler bounds")
        if isinstance(self.min_review_score, bool) or not isinstance(self.min_review_score, (int, float)) or not math.isfinite(self.min_review_score) or not 0.0 <= self.min_review_score <= 1.0:
            raise ValueError("invalid minimum review score")

def load_scheduler_config(path=None, *, radar_home=None):
    if path is None:
        path = Path(radar_home) / "scheduler.json" if radar_home is not None else None
        if path is None:
            from .ecosystem import radar_home as _home
            path = _home() / "scheduler.json"
    path = Path(path)
    if not path.exists(): return SchedulerConfig()
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CONFIG_BYTES: raise ValueError("invalid scheduler configuration")
    try: raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc: raise ValueError("invalid scheduler configuration") from exc
    if not isinstance(raw, dict) or set(raw) != _CONFIG_KEYS: raise ValueError("scheduler configuration keys are invalid")
    try: return SchedulerConfig(**raw)
    except (TypeError, ValueError) as exc: raise ValueError("invalid scheduler configuration") from exc

def _clock_value(clock):
    value = clock() if callable(clock) else clock
    return _bounded_utc(datetime.now(timezone.utc) if value is None else value)

def _error(step, exc):
    code, category = "step_failed", "runtime"
    # Check narrower subclasses before their broad bases (notably UnicodeError
    # is a ValueError and the urllib/SSL errors are OSError subclasses).
    if isinstance(exc, EvidenceQuotaExceeded): code, category = "quota_exceeded", "quota"
    elif isinstance(exc, (HTTPError, URLError, ssl.SSLError, socket.timeout, ConnectionError, TimeoutError)): code, category = "network_failed", "network"
    elif isinstance(exc, sqlite3.Error): code, category = "database_failed", "database"
    elif isinstance(exc, UnicodeError): code, category = "io_failed", "io"
    elif isinstance(exc, (ValueError, TypeError)): code, category = "validation_failed", "validation"
    elif isinstance(exc, OSError): code, category = "io_failed", "io"
    return {"step": step, "code": code, "category": category}

def _lease_heartbeat(store, owner, duration, clock):
    stop = threading.Event()
    interval = max(1.0, min(60.0, duration / 3.0))
    def beat():
        while not stop.wait(interval):
            try:
                # acquire_scheduler_lease is the store's compare-and-renew API.
                store.acquire_scheduler_lease(owner, now=_clock_value(clock), duration_seconds=duration)
            except Exception:
                pass
    thread = threading.Thread(target=beat, name="tinkertom-lease-heartbeat", daemon=True)
    thread.start()
    return stop, thread

def _await_in_isolated_thread(awaitable):
    """Resolve an awaitable without trying to nest a loop in this thread."""
    result = []
    failure = []
    def worker():
        try: result.append(asyncio.run(awaitable))
        except BaseException as exc: failure.append(exc)
    thread = threading.Thread(target=worker, name="tinkertom-review", daemon=True)
    thread.start(); thread.join()
    if failure: raise failure[0]
    return result[0] if result else None

def _run_reviewer(reviewer, store, project_id, github_id):
    if reviewer is not None:
        result = reviewer(store, project_id, github_id)
        if inspect.isawaitable(result):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return asyncio.run(result)
            return _await_in_isolated_thread(result)
        return result
    from .ecosystem_review import deep_review
    result = deep_review(store, project_id, github_id)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(result)
    return _await_in_isolated_thread(result)

def run_radar_cycle(store: RadarStore, *, config=None, radar_home=None, clock=None, github_client=None,
                    source_fetcher=None, reviewer=None, owner=None, web_client=None):
    """Run one bounded cycle. Every returned field is a small structural summary."""
    config = config if isinstance(config, SchedulerConfig) else SchedulerConfig(**config) if isinstance(config, dict) else load_scheduler_config(radar_home=radar_home)
    now = _clock_value(clock); owner = owner or ("pid:" + str(os.getpid()) + ":" + secrets.token_hex(4)); started = now
    if not store.acquire_scheduler_lease(owner, now=now, duration_seconds=config.lease_duration_seconds):
        finished = _clock_value(clock); summary = {"status": "skipped_live_lease", "started_at": started, "finished_at": finished, "projects": [], "errors": []}
        summary.update({"errors_total": 0, "errors_truncated": 0})
        store.record_scheduler_run(started, finished, "skipped_live_lease", summary)
        return summary
    summary = {"status": "success", "started_at": started, "finished_at": started, "projects": [], "source": None,
               "discovered": 0, "reverified": 0, "evidence": 0, "evidence_attempted": 0,
               "evidence_collected": 0, "evidence_partial": 0, "evidence_failed": 0,
               "evidence_reasons": {}, "assessments": 0, "reviews": 0, "errors": []}
    gh = github_client; web = web_client
    error_count = 0
    heartbeat_stop, heartbeat_thread = _lease_heartbeat(store, owner, config.lease_duration_seconds, clock)
    def record_evidence(result):
        if not isinstance(result, dict): return
        status = result.get("status")
        digest = result.get("evidence_digest")
        if digest: summary["evidence_collected"] += 1
        else: summary["evidence_failed"] += 1
        if status == "partial": summary["evidence_partial"] += 1
        codes = result.get("reason_codes", [])
        if not isinstance(codes, list): codes = []
        valid_codes = [code for code in codes if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_:-]{0,63}", code)]
        if not digest and not valid_codes: valid_codes = ["no_digest"]
        for code in valid_codes:
            summary["evidence_reasons"][code] = min(999, summary["evidence_reasons"].get(code, 0) + 1)
    def add_error(step, exc):
        nonlocal error_count
        error_count += 1
        if len(summary["errors"]) < 32: summary["errors"].append(_error(step, exc))
    try:
        # Assessment and review consume persisted data and do not require
        # GitHub. Source polling does: GitHub leads are verified by the poller.
        if (config.max_source_leads or config.max_github_candidates or config.max_reverification or config.max_evidence) and gh is None:
            gh = GitHubClient()
        if config.max_source_leads and web is None: web = WebSourceClient()
        projects = []
        valid_projects = []
        for project in store.list_projects():
            host_path = project.get("host_path") if isinstance(project, dict) else None
            if not isinstance(host_path, str) or not host_path.strip():
                continue
            root = Path(host_path)
            if root.is_dir() and not root.is_symlink():
                valid_projects.append(project)
        for project in valid_projects[:config.max_projects]:
            projects.append(project)
        manifests = {}
        for project in projects:
            pid = project["id"]
            try:
                manifest = collect_manifest(project["host_path"], project.get("annotations", {}), now=now)
                store.save_manifest(pid, manifest); manifests[pid] = manifest
                summary["projects"].append(pid)
            except Exception as exc: add_error("manifest", exc)
        try:
            configs = load_source_configs(radar_home=radar_home) if config.max_source_leads else []
            bounded_configs = []; source_budget = config.max_source_leads
            for cfg in configs:
                if source_budget <= 0: break
                bounded = replace(cfg, max_items=min(cfg.max_items, source_budget)); bounded_configs.append(bounded); source_budget -= bounded.max_items
            if config.max_source_leads and bounded_configs:
                # Callback contract: (store, configs, web_client, github_client, now=UTC string).
                source = source_fetcher(store, bounded_configs, web, gh, now=now) if source_fetcher is not None else poll_configured_sources(store, bounded_configs, web, gh, now=now)
                summary["source"] = {"status": source.get("status", "error") if isinstance(source, dict) else "error", "lead_count": min(int(source.get("lead_count", source.get("count", 0))) if isinstance(source, dict) else 0, config.max_source_leads)}
                if summary["source"]["status"] not in {"success", "partial", "error", "not_due"}: summary["source"]["status"] = "error"
                # Partial polling is still a step failure.  Keep the public
                # summary bounded and deliberately do not copy nested source
                # errors into it.
                if summary["source"]["status"] in {"partial", "error"}:
                    add_error("sources", RuntimeError("source polling failed"))
        except Exception as exc: add_error("sources", exc)
        discovered_ids = []
        discovered_seen = set()
        github_queries_used = 0
        for pid, manifest in manifests.items():
            remaining = config.max_github_candidates - len(discovered_ids)
            query_remaining = config.max_github_queries - github_queries_used
            if remaining <= 0 or query_remaining <= 0: break
            try:
                result = discover_public_repositories(store, manifest, gh, limit=min(remaining, 30), evidence_limit=0, query_limit=min(query_remaining, MAX_QUERIES))
                attempted = result.get("queries", []) if isinstance(result, dict) else []
                github_queries_used += len(attempted) if isinstance(attempted, list) else 0
                for github_id in result.get("ids", [])[:remaining]:
                    if github_id not in discovered_seen:
                        discovered_seen.add(github_id)
                        discovered_ids.append(github_id)
                if result.get("status") == "error": add_error("discovery", RuntimeError("GitHub discovery failed"))
                elif result.get("status") == "partial": add_error("discovery", RuntimeError("GitHub discovery partially failed"))
            except Exception as exc: add_error("discovery", exc)
        summary["discovered"] = len(discovered_ids)
        summary["github_queries"] = github_queries_used
        # Carry only a bounded identity snapshot into later stages. Discovery's
        # budget is global; persisted candidates remain assessable even when
        # discovery is disabled, but the carried snapshot is still bounded.
        candidate_ids = list(discovered_ids)
        candidate_seen = set(candidate_ids)
        for candidate in store.list_candidates():
            if len(candidate_ids) >= 120:
                break
            if candidate.get("public") == 1:
                github_id = candidate["github_id"]
                if github_id not in candidate_seen:
                    candidate_seen.add(github_id)
                    candidate_ids.append(github_id)
        candidate_ids = candidate_ids[:120]
        candidates = [store.get_candidate(gid) for gid in candidate_ids]
        candidates = [c for c in candidates if c and c.get("public") == 1]
        eligible = [c for c in candidates if c.get("canonical_url", "").startswith("https://github.com/")]
        try:
            ids = [c["github_id"] for c in eligible][:config.max_reverification]
            verify = reverify_public_repositories(store, gh, ids, limit=config.max_reverification) if ids else {"checked": 0}
            summary["reverified"] = min(int(verify.get("checked", 0)), config.max_reverification)
            if (isinstance(verify, dict) and
                    (verify.get("status") in {"partial", "error"} or verify.get("errors"))):
                add_error("reverification", RuntimeError("repository reverification failed"))
        except Exception as exc: add_error("reverification", exc)
        # Re-read only the bounded identity snapshot after verification.
        candidates = [store.get_candidate(gid) for gid in candidate_ids]
        candidates = [c for c in candidates if c and c.get("public") == 1]
        for candidate in candidates:
            if summary["evidence"] >= config.max_evidence: break
            stable_metadata = candidate.get("stable_metadata") or {}
            if (not candidate.get("evidence_digest") and
                    stable_metadata.get("size_kb") != 0):
                # max_evidence is an attempt budget, including failed calls.
                summary["evidence"] += 1
                summary["evidence_attempted"] += 1
                try:
                    evidence = collect_candidate_evidence(store, gh, candidate)
                    record_evidence(evidence)
                    if isinstance(evidence, dict) and evidence.get("status") == "error": add_error("evidence", RuntimeError("candidate evidence collection failed"))
                except Exception as exc:
                    summary["evidence_failed"] += 1
                    summary["evidence_reasons"]["exception"] = min(999, summary["evidence_reasons"].get("exception", 0) + 1)
                    add_error("evidence", exc)
        candidates = [store.get_candidate(gid) for gid in candidate_ids]
        candidates = [c for c in candidates if c and c.get("public") == 1]
        assessments = 0; scored = []
        for pid, manifest in manifests.items():
            for candidate in candidates:
                if assessments >= config.max_assessments: break
                if candidate.get("public") != 1 or not candidate.get("evidence_digest"): continue
                try:
                    data = deterministic_match(manifest, candidate.get("stable_metadata", {}), {})
                    store.save_assessment(candidate["github_id"], semantic_manifest_digest(manifest), candidate.get("evidence_digest") or "", data)
                    assessments += 1; scored.append((data.get("relevance_score", 0.0), pid, candidate["github_id"], data))
                except Exception as exc: add_error("assessment", exc)
            if assessments >= config.max_assessments: break
        summary["assessments"] = assessments
        reviews = store.list_reviews()
        for score, pid, gid, assessment in sorted(scored, reverse=True):
            if summary["reviews"] >= config.max_deep_reviews or score <= 0 or score < config.min_review_score: break
            try:
                current_manifest = semantic_manifest_digest(manifests[pid]); current_candidate = store.get_candidate(gid) or {}; current_evidence = current_candidate.get("evidence_digest") or ""
                if not current_evidence: continue
                safety = store.get_safety_report(gid, current_evidence, RULESET_VERSION) or {}
                safety_identity = {"ruleset_version": RULESET_VERSION, "report_digest": safety.get("report_digest", "") if isinstance(safety, dict) else ""}
                currency = review_currency_key(assessment, current_manifest, current_evidence, safety_identity, REVIEW_PROMPT_SCHEMA)
                if not any(r.get("project_id") == pid and r.get("github_id") == gid and r.get("manifest_digest") == current_manifest and r.get("evidence_digest") == current_evidence and r.get("assessment_key") == currency and r.get("status") in {"reviewed", "running"} for r in reviews):
                    _run_reviewer(reviewer, store, pid, gid); summary["reviews"] += 1
            except Exception as exc: add_error("review", exc)
    except Exception as exc:
        add_error("cycle", exc)
    finally:
        heartbeat_stop.set(); heartbeat_thread.join(timeout=2)
        summary["status"] = "partial" if summary["errors"] else "success"; summary["finished_at"] = _clock_value(clock)
        summary["errors_total"] = error_count
        summary["errors_truncated"] = max(0, error_count - len(summary["errors"]))
        try: store.record_scheduler_run(started, summary["finished_at"], summary["status"], summary)
        finally: store.release_scheduler_lease(owner)
    return summary
