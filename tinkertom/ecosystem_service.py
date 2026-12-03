"""Small, provider-neutral MCP facade for the advisory ecosystem radar."""
from __future__ import annotations

import asyncio
import json
import math
import re
from pathlib import Path
from urllib.parse import urlsplit

from .ecosystem import (RadarStore, collect_manifest, deterministic_match,
                        normalize_annotations, radar_home, semantic_manifest_digest)
from .ecosystem_github import GitHubClient, discover_public_repositories

_ACTIONS = {"status", "register", "scan", "discover", "assess", "review", "list"}
_REVIEW_STATUSES = {"pending", "running", "reviewed", "blocked", "cancelled", "abandoned", "error"}
_REVIEW_VERDICTS = {"recommended", "trial", "watch", "not_recommended", "inconclusive"}
_REVIEW_CONFIDENCE = {"low", "medium", "high"}
_KEYS = {
    "status": set(), "register": {"annotations"}, "scan": set(),
    "discover": {"limit"}, "assess": {"github_id"},
    "review": {"github_id", "force"}, "list": set(),
}
_HEALTH_KEYS = {"status", "error", "authentication", "rate_limit"}

def _bounded(value, limit=100):
    if isinstance(value, str): return value[:320]
    if isinstance(value, list): return [_bounded(x) for x in value[:limit]]
    if isinstance(value, dict): return {str(k)[:80]: _bounded(v) for k, v in list(value.items())[:limit]}
    return value

def _workspace(value):
    p = Path(value).expanduser()
    if p.is_symlink() or not p.is_dir(): raise ValueError("workspace must be a non-symlink directory")
    return p.resolve()

def _project(store, workspace):
    path = str(workspace)
    return next((p for p in store.list_projects() if p.get("host_path") == path), None)

def _require(store, workspace, manifest=True):
    project = _project(store, workspace)
    if not project: raise ValueError("current workspace is not registered")
    saved = store.get_manifest(project["id"]) if manifest else None
    if manifest and saved is None: raise ValueError("current workspace has no saved manifest")
    return project, saved

def _finite_number(value, *, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if minimum is not None and value < minimum: return None
    if maximum is not None and value > maximum: return None
    return value

def _identifier(value, limit=96):
    if not isinstance(value, str) or not value or len(value) > limit or not re.fullmatch(r"[A-Za-z0-9_.:/-]+", value):
        return None
    return value

def _iso_like(value):
    if not isinstance(value, str) or not 20 <= len(value) <= 32:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value):
        return None
    return value

def _canonical_github_url(value, owner, name):
    if not isinstance(value, str) or any(ord(ch) < 32 or ch.isspace() for ch in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or parsed.hostname != "github.com" or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.port not in (None, 443)):
            return None
    except (TypeError, ValueError):
        return None
    if parsed.path != f"/{owner}/{name}" and parsed.path != f"/{owner}/{name}/":
        return None
    return f"https://github.com/{owner}/{name}"

def _candidate_view(store, c):
    try: trend = store.observation_trend(c["github_id"])
    except (KeyError, TypeError, ValueError, OverflowError): trend = {}
    trend = trend if isinstance(trend, dict) else {}
    safe_trend = {"sample_count": _finite_number(trend.get("sample_count"), minimum=0, maximum=10000),
                  "latest_stars": _finite_number(trend.get("latest_stars"), minimum=0, maximum=10**12),
                  "latest_forks": _finite_number(trend.get("latest_forks"), minimum=0, maximum=10**12),
                  "stars_per_day": _finite_number(trend.get("stars_per_day"), minimum=-10**9, maximum=10**9),
                  "forks_per_day": _finite_number(trend.get("forks_per_day"), minimum=-10**9, maximum=10**9),
                  "deltas_per_day": {}}
    deltas = trend.get("deltas_per_day")
    if isinstance(deltas, dict):
        for key in ("stars", "forks"):
            value = _finite_number(deltas.get(key), minimum=-10**9, maximum=10**9)
            if value is not None: safe_trend["deltas_per_day"][key] = value
    try:
        report = store.get_safety_report(c["github_id"], c.get("evidence_digest") or "") if c.get("evidence_digest") else None
    except (KeyError, TypeError, ValueError, OverflowError, json.JSONDecodeError):
        report = None
    safety = _safety_view(report)
    canonical = _canonical_github_url(c.get("canonical_url"), c.get("owner"), c.get("name"))
    view = {"github_id": c["github_id"], "owner": c["owner"], "name": c["name"],
            "state": c["state"], "evidence_digest_present": bool(c.get("evidence_digest")),
            "updated_at": c["updated_at"], "availability": "available" if c.get("public") == 1 else "unavailable",
            "trend": safe_trend, "safety": safety}
    if canonical is not None: view["canonical_url"] = canonical
    return view

def _safety_view(report):
    if not isinstance(report, dict):
        return {"status": "missing", "coverage": {"complete": False, "file_count": 0, "byte_count": 0}, "findings": []}
    status = report.get("status") if report.get("status") in {"missing", "no_indicators", "incomplete", "suspicious"} else "incomplete"
    coverage = report.get("coverage") if isinstance(report.get("coverage"), dict) else {}
    complete = coverage.get("complete") if isinstance(coverage.get("complete"), bool) else False
    file_count = coverage.get("file_count") if type(coverage.get("file_count")) is int else 0
    byte_count = coverage.get("byte_count") if type(coverage.get("byte_count")) is int else 0
    findings = report.get("findings") if isinstance(report.get("findings"), list) else []
    safe_findings = []
    for finding in findings:
        if not isinstance(finding, dict): continue
        item = {key: _identifier(finding.get(key)) for key in ("rule_id", "severity", "location")}
        if any(value is None for value in item.values()): continue
        count = finding.get("count")
        item["count"] = min(999, max(0, count)) if type(count) is int else 0
        safe_findings.append(item)
        if len(safe_findings) == 32: break
    return {"status": status, "coverage": {"complete": complete, "file_count": min(64, max(0, file_count)),
            "byte_count": min(2 * 1024 * 1024, max(0, byte_count))}, "findings": safe_findings}

def _review(row):
    report = {}
    try: report = json.loads(row.get("report") or "{}")
    except (TypeError, ValueError): pass
    if not isinstance(report, dict): report = {}
    verdict = row.get("verdict") or report.get("verdict")
    confidence = report.get("confidence")
    status = row.get("status")
    return {"id": row["id"], "github_id": row["github_id"], "status": status if status in _REVIEW_STATUSES else "error",
            "verdict": verdict if verdict in _REVIEW_VERDICTS else "inconclusive",
            "confidence": confidence if confidence in _REVIEW_CONFIDENCE else "low",
            "summary": str(report.get("summary", ""))[:800], "updated_at": str(row.get("updated_at", ""))[:40]}


def _source_health(row):
    """Expose only the deliberately small, public source-health contract."""
    data = row.get("data") if isinstance(row, dict) else {}
    status = row.get("status")
    source = _identifier(row.get("source", ""), 80) or "unknown"
    return {"source": source,
            "status": status if status in {"running", "success", "partial", "error"} else "unknown",
            "health": _health(data)}


def _health(data):
    data = data if isinstance(data, dict) else {}
    health = {key: data[key] for key in _HEALTH_KEYS if key in data}
    health["error"] = bool(health.get("error", False))
    auth = health.get("authentication")
    health["authentication"] = auth if auth in {"anonymous", "authenticated", "unauthenticated", "unknown"} else "unknown"
    if isinstance(health.get("rate_limit"), dict):
        rate = {}
        for key in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset"):
            value = health["rate_limit"].get(key)
            if isinstance(value, (int, str)) and not isinstance(value, bool) and re.fullmatch(r"\d{1,12}", str(value)):
                rate[key] = str(value)
        health["rate_limit"] = rate
    else:
        health["rate_limit"] = {}
    return health


def _scheduler_run(store):
    row = store.get_latest_scheduler_run()
    if not row:
        return None
    allowed = {"discovered", "reverified", "evidence", "assessments", "reviews",
               "errors_total", "errors_truncated"}
    summary = row.get("summary") if isinstance(row.get("summary"), dict) else {}
    safe_summary = {key: min(10**6, summary[key]) for key in allowed
                    if key in summary and type(summary[key]) is int and summary[key] >= 0}
    source = summary.get("source")
    if isinstance(source, dict):
        source_view = {}
        if source.get("status") in {"success", "partial", "error", "not_due"}:
            source_view["status"] = source["status"]
        if type(source.get("lead_count")) is int and source["lead_count"] >= 0:
            source_view["lead_count"] = min(10**6, source["lead_count"])
        if source_view: safe_summary["source"] = source_view
    status = row.get("status")
    return {"status": status if status in {"success", "partial", "skipped_live_lease"} else "unknown",
            "started_at": _iso_like(row.get("started_at")),
            "finished_at": _iso_like(row.get("finished_at")),
            "summary": safe_summary}

def ecosystem_call(workspace: Path, args: dict) -> tuple[str, bool]:
    if not isinstance(args, dict): raise ValueError("arguments must be an object")
    action = args.get("action")
    if action not in _ACTIONS: raise ValueError("action is required and must be one of status, register, scan, discover, assess, review, list")
    if set(args) - ({"action"} | _KEYS[action]): raise ValueError("unexpected action argument")
    if action == "review" and "github_id" not in args:
        raise ValueError("review requires github_id")
    if "annotations" in args and not isinstance(args["annotations"], dict): raise ValueError("annotations must be an object")
    if "limit" in args and (type(args["limit"]) is not int or not 1 <= args["limit"] <= 30): raise ValueError("limit must be an integer from 1 to 30")
    if "github_id" in args and (type(args["github_id"]) is not int or args["github_id"] <= 0): raise ValueError("github_id must be a positive integer")
    if "force" in args and type(args["force"]) is not bool: raise ValueError("force must be a boolean")
    workspace = _workspace(workspace)
    store = RadarStore(radar_home())
    if action == "status":
        projects = store.list_projects(); runs = store.list_source_runs()
        inventory=[{"name":p.get("name","project"),"updated_at":p.get("updated_at"),"sbom":store.get_sbom_summary(p["id"])} for p in projects]
        leads = store.list_leads()
        lead_counts = {"verified": min(10**6, sum(row.get("status") == "verified" for row in leads)),
                       "unverified": min(10**6, sum(row.get("status") == "unverified" for row in leads))}
        return json.dumps({"action":"status", "registered": any(p["host_path"] == str(workspace) for p in projects),
            "project_count": len(projects), "candidate_count": len(store.list_candidates()),
            "review_count": len(store.list_reviews(reconcile=False)), "latest_source_health": [_source_health(r) for r in runs[-10:]],
            "lead_counts": lead_counts, "projects": inventory,
            "scheduler": {"latest_run": _scheduler_run(store)}}, sort_keys=True), False
    if action == "register":
        annotations = normalize_annotations(args.get("annotations", {}))
        pid = store.add_project(workspace, annotations=annotations)
        return json.dumps({"action":"register", "name":workspace.name, "annotations":annotations}, sort_keys=True), False
    if action == "scan":
        project, _ = _require(store, workspace, manifest=False)
        manifest = collect_manifest(workspace, project.get("annotations", {}))
        store.save_manifest(project["id"], manifest)
        return json.dumps({"action":"scan",
                           "warnings":manifest.get("warnings", [])[:100], "source_categories":sorted({s.get("category") for s in manifest.get("sources", []) if s.get("category")}), "sbom":store.get_sbom_summary(project["id"])}, sort_keys=True), False
    if action in {"assess", "review"} and "github_id" in args and store.get_candidate(args["github_id"]) is None:
        raise ValueError("unknown candidate")
    project, manifest = _require(store, workspace)
    if action == "discover":
        result = discover_public_repositories(store, manifest, GitHubClient(), args.get("limit", 10))
        return json.dumps(_bounded({"action":"discover", "status":result.get("status"), "ids":result.get("ids", []),
                                    "source_health":_health(result.get("source_health", {})), "errors":result.get("errors", [])}), sort_keys=True), False
    if action == "assess":
        selected = ([store.get_candidate(args["github_id"])] if "github_id" in args
                    else store.list_candidates()[:100])
        digest = semantic_manifest_digest(manifest); out=[]
        for c in selected:
            data = deterministic_match(manifest, c.get("stable_metadata", {}), {})
            store.save_assessment(c["github_id"], digest, c.get("evidence_digest", ""), data)
            out.append({"github_id":c["github_id"], "assessment":_bounded(data)})
        return json.dumps({"action":"assess", "assessments":out}, sort_keys=True), False
    if action == "review":
        from .ecosystem_review import deep_review
        row = asyncio.run(deep_review(store, project["id"], args["github_id"], force=args.get("force", False)))
        return json.dumps({"action":"review", "review":_review(row)}, sort_keys=True), False
    digest = semantic_manifest_digest(manifest)
    assessments=[]
    for c in store.list_candidates()[:100]:
        a=store.get_assessment(c["github_id"], digest, c.get("evidence_digest", ""))
        if a: assessments.append({"github_id":c["github_id"], "assessment":_bounded(a["data"])})
    reviews = [r for r in store.list_reviews(reconcile=False) if r.get("project_id") == project["id"]]
    return json.dumps({"action":"list",
                       "candidates":[_candidate_view(store, c) for c in store.list_candidates()[:100]], "assessments":assessments,
                       "reviews":[_review(r) for r in reviews[:100]]}, sort_keys=True), False
