"""Local, read-only ecosystem radar dashboard."""
from __future__ import annotations
import http.server, json, math, re, threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from .ecosystem import RadarStore, normalize_annotations, radar_home, semantic_manifest_digest
from .ecosystem_scheduler import run_radar_cycle

MAX_ITEMS = 100
VERDICTS = {"recommended", "trial", "watch", "not_recommended", "inconclusive"}
OUTCOMES = {"pending", "running", "reviewed", "blocked", "cancelled", "abandoned", "error"}
ANNOTATIONS = {"purpose", "interests", "ignored_categories", "supported_platforms", "constraints", "deliberate_exclusions"}
METADATA = {"description", "language", "languages", "topics", "platforms", "license", "archived", "fork", "default_branch"}
SECRET = re.compile(r"(?i)(?:password|secret|token|authorization|bearer|api[_ -]?key|cache_key|owner_pid|raw_evidence|helper_envelope|raw_response_hash)\s*[:=]?\s*[^\s,;]+")
PATH = re.compile(r"(?<![A-Za-z0-9])(?:/(?:home|Users|private|var/tmp|tmp)/[^\s]+|[A-Za-z]:\\[^\s]+)")

def _text(value, limit=300):
    if not isinstance(value, str): return ""
    value = "".join(c if ord(c) >= 32 else " " for c in value).replace("`", "'")
    value = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|AKIA[0-9A-Z]{16})\b", "[redacted]", value)
    value = SECRET.sub("[redacted]", value)
    return PATH.sub("[local path redacted]", re.sub(r"(?i)https?://[^\s<>]+", "[url redacted]", " ".join(value.split())))[:limit]

def _url(value):
    if not isinstance(value, str) or len(value) > 512: return None
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value): return None
    try: p = urlsplit(value)
    except ValueError: return None
    try: port = p.port
    except ValueError: return None
    try: hostname = p.hostname
    except ValueError: return None
    if p.scheme != "https" or not p.netloc or not hostname or p.username or p.password or p.fragment or (port is not None and port != 443): return None
    return value

def _arr(value, limit=16): return [_text(x, 300) for x in value[:limit] if isinstance(x, str) and _text(x, 300)] if isinstance(value, list) else []
def _iso(value):
    if not isinstance(value, str) or len(value) > 40: return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00")); return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt.tzinfo else None
    except (TypeError, ValueError, OverflowError): return None

def _identifier(value, limit=128):
    if not isinstance(value, (str, int)) or isinstance(value, bool): return None
    value = _text(str(value), limit)
    return value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value) else None

def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value): return None
    return value

def _allow(mapping, keys):
    if not isinstance(mapping, dict): return {}
    out = {}
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str): value = _text(value)
        elif isinstance(value, list): value = _arr(value)
        elif not isinstance(value, (bool, int, float)) and value is not None: continue
        if value not in (None, ""): out[key] = value
    return out

def _scheduler_state(value):
    value = value if isinstance(value, dict) else {}
    return {"enabled": value.get("enabled") is True, "running": value.get("running") is True, "last_started": _iso(value.get("last_started")), "last_finished": _iso(value.get("last_finished")), "next_run": _iso(value.get("next_run")), "error": "scheduled radar run failed" if value.get("error") else None}

def _review(row):
    row = row if isinstance(row, dict) else {}; status = row.get("status") if row.get("status") in OUTCOMES else "error"
    try: report = json.loads(row.get("report") or "{}")
    except (TypeError, ValueError): report = {}
    verdict = row.get("verdict") if row.get("verdict") in VERDICTS else report.get("verdict"); confidence = report.get("confidence") if report.get("confidence") in {"low", "medium", "high"} else "low"
    valid = status == "reviewed" and isinstance(report, dict) and verdict in VERDICTS and isinstance(report.get("summary", ""), str)
    return {"id": row.get("id"), "project_id": _identifier(row.get("project_id")), "github_id": row.get("github_id"), "status": status, "outcome": status, "verdict": verdict if valid else "inconclusive", "confidence": confidence if valid else "low", "summary": _text(report.get("summary"), 800) if valid else "Review outcome: " + status, "benefits": _arr(report.get("benefits")) if valid else [], "risks": _arr(report.get("risks")) if valid else [], "checks": _arr(report.get("required_checks")) if valid else [], "scope": _arr(report.get("scope_boundaries")) if valid else [], "provider": _identifier(row.get("provider"), 64), "model": _identifier(row.get("model"), 128), "profile": _identifier(row.get("profile"), 64), "prompt_schema": _identifier(row.get("prompt_schema"), 128), "manifest_digest": _text(row.get("manifest_digest"), 64), "evidence_digest": _text(row.get("evidence_digest"), 64), "created_at": _iso(row.get("created_at")), "updated_at": _iso(row.get("updated_at"))}

def _assessment(value):
    if not isinstance(value, dict): return {"status": "missing", "recommendation": "uncertain", "confidence": "low", "reasons": [], "matched_terms": [], "benefits": [], "risks": [], "conflicts": [], "missing_context": []}
    try: score = float(value.get("relevance_score", value.get("score", 0))); score = max(0.0, min(1.0, score)) if math.isfinite(score) else 0.0
    except (TypeError, ValueError, OverflowError): score = 0.0
    conflict = bool(value.get("conflicts") or "conflict" in str(value.get("platform_flags", ""))); recommendation = "not_recommended" if value.get("suppressed") or conflict else "recommended" if score >= .66 else "trial" if score >= .33 else "watch"
    return {"status": "persisted", "recommendation": recommendation, "confidence": _text(value.get("confidence"), 20) or "medium", "relevance_score": score, "reasons": _arr(value.get("reasons")), "matched_terms": _arr(value.get("matched_terms"), 24), "benefits": _arr(value.get("likely_benefits", value.get("benefits"))), "risks": _arr(value.get("likely_risks", value.get("risks"))), "conflicts": _arr(value.get("conflicts")), "missing_context": _arr(value.get("missing_context"))}

def _safety(store, cid, evidence):
    try: report = store.get_safety_report(cid, evidence) if evidence else None
    except Exception: report = None
    if not isinstance(report, dict): return {"status": "missing", "coverage": {}, "findings": [], "limitations": []}
    status = report.get("status") if report.get("status") in {"missing", "no_indicators", "incomplete", "suspicious"} else "incomplete"
    coverage = report.get("coverage") if isinstance(report.get("coverage"), dict) else {}; limitations = _arr(coverage.get("limitations"))
    findings = []
    for finding in report.get("findings", []) if isinstance(report.get("findings"), list) else []:
        if not isinstance(finding, dict): continue
        count = finding.get("count")
        count = count if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 999 else 0
        item = {"rule_id": _identifier(finding.get("rule_id"), 64), "severity": _identifier(finding.get("severity"), 20), "location": _text(finding.get("location"), 96), "count": count}
        if item["rule_id"] and item["severity"] and item["location"]: findings.append(item)
    file_count = coverage.get("file_count"); byte_count = coverage.get("byte_count")
    file_count = file_count if isinstance(file_count, int) and not isinstance(file_count, bool) and 0 <= file_count <= 64 else 0
    byte_count = byte_count if isinstance(byte_count, int) and not isinstance(byte_count, bool) and 0 <= byte_count <= 2 * 1024 * 1024 else 0
    return {"status": status, "ruleset_version": _identifier(report.get("ruleset_version"), 64), "coverage": {"bounded": coverage.get("bounded") is True, "complete": coverage.get("complete") is True, "file_count": file_count, "byte_count": byte_count, "limitations": limitations}, "findings": findings[:32], "limitations": limitations}

def _trend(value):
    value = value if isinstance(value, dict) else {}; out = {}
    for key in ("sample_count", "latest_stars", "latest_forks", "stars_per_day", "forks_per_day"):
        number = _number(value.get(key))
        if number is not None: out[key] = number
    deltas = value.get("deltas_per_day") if isinstance(value.get("deltas_per_day"), dict) else {}
    safe_deltas = {key: _number(deltas.get(key)) for key in ("stars", "forks")}
    out["deltas_per_day"] = {key: number for key, number in safe_deltas.items() if number is not None}
    return out

def build_snapshot(store, workspace=None, scheduler=None):
    projects = (store.list_projects() or [])[:64]; result = {"registered": bool(projects), "scanned": False, "advisory": "Advisory only: human triage; no automatic integration or dashboard mutations.", "scheduler": _scheduler_state(scheduler.status() if scheduler else None), "projects": [], "candidates": [], "leads": {"unverified": [], "verified": []}, "source_health": [], "reviews": []}
    project_cache = {}
    for project in projects:
        pid = project.get("id"); manifest = store.get_manifest(pid); digest = semantic_manifest_digest(manifest) if isinstance(manifest, dict) else None; project_cache[pid] = digest; sbom = None
        for name in ("get_latest_sbom_summary", "get_sbom_summary"):
            try: sbom = getattr(store, name)(pid); break
            except (AttributeError, TypeError, KeyError): continue
        safe_sbom = _allow(sbom, {"generated_at", "manifest_digest", "sbom_digest", "component_count", "unresolved_count", "ecosystems"})
        result["projects"].append({"id": _text(pid, 80), "name": _text(project.get("name"), 160), "annotations": _allow(normalize_annotations(project.get("annotations")), ANNOTATIONS), "scanned": manifest is not None, "manifest_digest": _text(digest, 64), "sbom": safe_sbom or None}); result["scanned"] |= manifest is not None
    try: review_rows = store.list_reviews(reconcile=False) or []
    except TypeError: review_rows = store.list_reviews() or []
    candidates = (store.list_candidates() or [])[:MAX_ITEMS]
    for candidate in candidates:
        cid, evidence = candidate.get("github_id"), _text(candidate.get("evidence_digest"), 64); assessments = []
        for project in projects:
            pid = project.get("id"); md = project_cache.get(pid)
            try: row = store.get_assessment(cid, md, evidence) if md else None
            except Exception: row = None
            assessments.append({"project_id": _identifier(pid), "project": _text(project.get("name"), 160), "current": bool(row), "assessment": _assessment(row.get("data") if isinstance(row, dict) else None)})
        try: trend = store.observation_trend(cid)
        except Exception: trend = {"sample_count": 0, "deltas_per_day": {}}
        raw_reviews = [row for row in review_rows if row.get("github_id") == cid]
        reviews = [_review(row) for row in raw_reviews][-32:]
        per_project = []
        for assessment in assessments:
            pid = assessment["project_id"]; matching = [row for row in raw_reviews if _identifier(row.get("project_id")) == pid]
            current = [row for row in matching if row.get("manifest_digest") == project_cache.get(pid) and row.get("evidence_digest") == evidence]
            selected = _review(current[-1] if current else (matching[-1] if matching else None)); rec = assessment["assessment"]["recommendation"] if assessment["current"] else None
            disagreement = bool(current and selected["status"] == "reviewed" and selected["verdict"] in VERDICTS and rec and selected["verdict"] != rec)
            per_project.append({"project_id": pid, "review": selected, "review_current": bool(current), "review_stale": bool(matching and not current), "disagreement": disagreement, "disagreement_state": "disagree" if disagreement else "agree_or_unknown"})
        for assessment, project_review in zip(assessments, per_project):
            assessment.update({key: project_review[key] for key in ("review", "review_current", "review_stale", "disagreement", "disagreement_state")})
        current_rows = [row for row in raw_reviews if any(row.get("project_id") == project.get("id") and row.get("manifest_digest") == project_cache.get(project.get("id")) and row.get("evidence_digest") == evidence for project in projects)]
        stale_rows = [row for row in raw_reviews if row not in current_rows]
        current_reviews = [_review(row) for row in current_rows]
        stale_reviews = [_review(row) for row in stale_rows]
        # Legacy stores may not attach a project id; retain those reviews as stale
        # candidate-level evidence while project-scoped entries remain authoritative.
        if not current_reviews and not stale_reviews and reviews:
            stale_reviews = reviews
        aggregate_review = (current_reviews or stale_reviews or [_review(None)])[-1]
        aggregate_disagreement = any(entry["disagreement"] for entry in per_project)
        result["candidates"].append({"github_id": cid, "name": _text(candidate.get("name"), 100), "owner": _text(candidate.get("owner"), 100), "url": _url(candidate.get("canonical_url")), "metadata": _allow(candidate.get("stable_metadata"), METADATA), "availability": "available" if candidate.get("public") == 1 else "unavailable", "evidence_digest": evidence, "assessments": assessments, "trend": _trend(trend), "reviews": reviews, "reviews_by_project": per_project, "review": aggregate_review, "review_current": bool(current_reviews), "review_stale": bool(stale_reviews), "disagreement": aggregate_disagreement, "disagreement_state": "disagree" if aggregate_disagreement else "agree_or_unknown", "safety": _safety(store, cid, evidence)})
    try: leads = (store.list_leads() or [])[:MAX_ITEMS]
    except (AttributeError, TypeError): leads = []
    for lead in leads:
        item = {"source": _text(lead.get("source"), 80), "title": _text(lead.get("title"), 200), "url": _url(lead.get("canonical_url")), "status": "verified" if lead.get("status") == "verified" else "unverified", "github_id": lead.get("github_id"), "first_seen": _iso(lead.get("first_seen")), "last_seen": _iso(lead.get("last_seen"))}
        if item["url"]: result["leads"][item["status"]].append(item)
    for row in (store.list_source_runs() or [])[-16:]:
        data = row.get("data") if isinstance(row.get("data"), dict) else {}; result["source_health"].append({"source": _text(row.get("source"), 80), "status": _text(row.get("status"), 32), "last_run": _iso(row.get("started_at")), "error": "source unavailable" if data.get("error") else None})
    result["reviews"] = [_review(row) for row in review_rows[-MAX_ITEMS:]]
    try:
        latest = store.get_latest_scheduler_run(); result["scheduler"]["latest_run"] = {"status": _text(latest.get("status"), 32), "started_at": _iso(latest.get("started_at")), "finished_at": _iso(latest.get("finished_at"))} if isinstance(latest, dict) else None
    except (AttributeError, TypeError): result["scheduler"]["latest_run"] = None
    return result

class DashboardScheduler:
    def __init__(self, workspace, interval=None, *, store=None, call=None):
        if interval is not None and (type(interval) is not int or not 60 <= interval <= 86400): raise ValueError("interval must be 60..86400 seconds")
        self.workspace, self.store, self.interval, self.call = Path(workspace), store or RadarStore(radar_home()), interval, call or run_radar_cycle; self._lock, self._stop, self._thread, self._running = threading.Lock(), threading.Event(), None, False; self._state = {"enabled": interval is not None, "running": False, "last_started": None, "last_finished": None, "next_run": None, "error": None}
    def status(self):
        with self._lock: return dict(self._state)
    def run_once(self):
        with self._lock:
            if self.interval is None or self._running: return False
            self._running = True; self._state.update(running=True, last_started=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), error=None)
        try: self.call(self.store, radar_home=getattr(self.store, "root", radar_home()))
        except Exception:
            with self._lock: self._state["error"] = "scheduled radar run failed"
        finally:
            with self._lock:
                self._running = False; self._state["running"] = False; finished = datetime.now(timezone.utc); self._state["last_finished"] = finished.isoformat().replace("+00:00", "Z"); self._state["next_run"] = (finished + timedelta(seconds=self.interval)).isoformat().replace("+00:00", "Z") if self.interval and not self._stop.is_set() else None
        return True
    def start(self):
        if self.interval is None or (self._thread and self._thread.is_alive()): return
        self._stop.clear()
        with self._lock: self._state["next_run"] = (datetime.now(timezone.utc) + timedelta(seconds=self.interval)).isoformat().replace("+00:00", "Z")
        self._thread = threading.Thread(target=self._loop, daemon=True); self._thread.start()
    def _loop(self):
        while not self._stop.wait(self.interval): self.run_once()
    def stop(self):
        self._stop.set()
        with self._lock: self._state["next_run"] = None
        if self._thread: self._thread.join(timeout=5)

HTML = "<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>Ecosystem radar</title><link rel=stylesheet href=/style.css></head><body><main><h1>Ecosystem radar</h1><p class=notice>Advisory only · human triage · no automatic integration</p><div id=state>Loading…</div><script src=/app.js defer></script></main></body></html>"
JS = """(()=>{const root=document.getElementById('state');const node=(tag,text)=>{const n=document.createElement(tag);n.textContent=String(text??'');return n};const line=(label,value)=>{const p=document.createElement('p');p.appendChild(node('strong',label+': '));p.appendChild(node('span',Array.isArray(value)?value.join('; '):value));return p};const review=(r,x)=>{const s=document.createElement('div');r=r||{};s.appendChild(node('h5','Deep review'));[['Status',r.status],['Verdict',r.verdict],['Confidence',r.confidence],['Summary',r.summary],['Benefits',r.benefits],['Risks',r.risks],['Checks',r.checks],['Scope',r.scope],['Provider',r.provider],['Model',r.model],['Profile',r.profile],['Current',x&&x.review_current?'yes':'no'],['Stale',x&&x.review_stale?'yes':'no'],['Disagreement',x&&x.disagreement?'yes':'no']].forEach(v=>s.appendChild(line(v[0],v[1])));return s};const candidateCard=(c)=>{const a=document.createElement('article');a.className='candidate';a.appendChild(node('h3',(c.owner||'')+'/'+(c.name||'Unnamed')));if(c.url){const l=document.createElement('a');l.href=c.url;l.textContent=c.url;l.rel='noreferrer noopener';l.target='_blank';a.appendChild(l)}a.appendChild(line('GitHub ID',c.github_id));a.appendChild(line('Availability',c.availability));const m=c.metadata||{};[['Description',m.description],['Language',m.language||m.languages],['Topics',m.topics],['Platforms',m.platforms],['License',m.license],['Archived',m.archived],['Fork',m.fork]].forEach(v=>a.appendChild(line(v[0],v[1])));const t=c.trend||{};a.appendChild(line('Trend/activity',[t.sample_count,t.latest_stars,t.latest_forks].filter(v=>v!==undefined).join(' / ')));a.appendChild(line('Safety',c.safety&&c.safety.status));a.appendChild(line('Safety coverage',c.safety&&c.safety.coverage&&('files '+c.safety.coverage.file_count+', bytes '+c.safety.coverage.byte_count)));(c.safety&&c.safety.findings||[]).forEach(f=>a.appendChild(line('Safety finding',f.rule_id+' ('+f.severity+') at '+f.location+' ['+f.count+']')));(c.assessments||[]).forEach(x=>{const s=document.createElement('section');const q=x.assessment||{};s.appendChild(node('h4',x.project||x.project_id||'Project'));[['Score',q.relevance_score],['Confidence',q.confidence],['Reasons',q.reasons],['Matched terms',q.matched_terms],['Benefits',q.benefits],['Risks',q.risks],['Conflicts',q.conflicts],['Missing context',q.missing_context],['Recommendation',q.recommendation]].forEach(v=>s.appendChild(line(v[0],v[1])));s.appendChild(review(x.review,x));a.appendChild(s)});return a};const detail=(title,value)=>{const s=document.createElement('section');s.appendChild(node('h2',title));const p=document.createElement('pre');p.textContent=JSON.stringify(value,null,2);s.appendChild(p);return s};fetch('/api/state').then(r=>r.json()).then(d=>{root.replaceChildren(node('p',d.advisory));const cs=document.createElement('section');cs.appendChild(node('h2','Candidates'));(d.candidates||[]).forEach(c=>cs.appendChild(candidateCard(c)));root.appendChild(cs);root.appendChild(detail('Projects',d.projects));root.appendChild(detail('Leads',Object.values(d.leads||{}).flat()));root.appendChild(detail('Source health',d.source_health));root.appendChild(detail('Scheduler',d.scheduler));root.appendChild(detail('Review outcomes',d.reviews));}).catch(()=>root.replaceChildren(node('p','Unable to load dashboard.')));})();"""
CSS = "body{font:16px system-ui;margin:0;background:#f6f7f9;color:#18202a}main{max-width:1100px;margin:auto;padding:1.5rem}section{background:white;border:1px solid #d8dee8;border-radius:8px;padding:1rem;margin:1rem 0;overflow:auto}.notice{background:#fff3cd;border-left:4px solid #c88a00;padding:.75rem}pre{white-space:pre-wrap;overflow-wrap:anywhere}h1,h2{margin-top:0}@media(max-width:600px){main{padding:.75rem}section{padding:.75rem}}"

class DashboardServer:
    def __init__(self, workspace, *, store=None, port=0, scheduler_interval=None):
        if type(port) is not int or not 0 <= port <= 65535: raise ValueError("port must be an integer from 0 to 65535")
        self.workspace, self.store = Path(workspace), store or RadarStore(radar_home()); self.scheduler = DashboardScheduler(self.workspace, scheduler_interval, store=self.store); self._thread = None; self._closed = False; owner = self
        class Handler(http.server.BaseHTTPRequestHandler):
            server_version = "TinkerTomRadar/1"
            def _send(self, status, body, content_type="application/json"):
                data = body if isinstance(body, bytes) else body.encode(); self.send_response(status); self.send_header("Content-Type", content_type); self.send_header("Content-Length", str(len(data))); self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'"); self.send_header("Referrer-Policy", "no-referrer"); self.end_headers()
                if self.command != "HEAD": self.wfile.write(data)
            def do_GET(self):
                try:
                    path = self.path.split("?", 1)[0]
                    if path == "/": self._send(200, HTML, "text/html; charset=utf-8")
                    elif path == "/app.js": self._send(200, JS, "text/javascript; charset=utf-8")
                    elif path == "/style.css": self._send(200, CSS, "text/css; charset=utf-8")
                    elif path == "/api/state": self._send(200, json.dumps(build_snapshot(owner.store, owner.workspace, owner.scheduler), separators=(",", ":")))
                    else: self._send(404, '{"error":"not found"}')
                except Exception: self._send(500, '{"error":"server error"}')
            do_HEAD = do_GET
            def _unsupported(self): self._send(405, '{"error":"method not allowed"}')
            def log_message(self, *_): pass
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"): setattr(Handler, "do_" + method, Handler._unsupported)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler); self.server.daemon_threads = True; self.host, self.port = self.server.server_address
    def start(self):
        if self._closed: raise RuntimeError("dashboard server is closed")
        if self._thread and self._thread.is_alive(): return self.server.server_address
        self.scheduler.start(); self._thread = threading.Thread(target=self.server.serve_forever, daemon=True); self._thread.start(); return self.server.server_address
    def close(self):
        if self._closed: return
        self._closed = True; self.scheduler.stop()
        if self._thread and self._thread.is_alive(): self.server.shutdown(); self._thread.join(timeout=5)
        self.server.server_close()

Dashboard = DashboardServer
create_dashboard_server = DashboardServer
dashboard_snapshot = build_snapshot
