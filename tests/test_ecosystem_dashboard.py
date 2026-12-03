import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from tinkertom.ecosystem import semantic_manifest_digest
from tinkertom.ecosystem_dashboard import DashboardScheduler, DashboardServer, JS, _url, build_snapshot


class Store:
    def __init__(self):
        self.projects = [{"id": "p1", "host_path": str(Path.cwd()), "name": "Project", "annotations": {"purpose": "triage", "secret": "drop"}}]
        self.manifest = {"files": ["README.md"]}; self.candidates = [{"github_id": 1, "owner": "o", "name": "r", "public": 1, "canonical_url": "https://github.com/o/r", "evidence_digest": "e" * 64, "stable_metadata": {"description": "ok", "token": "drop"}}]
        self.reviews = []; self.leads = []; self.runs = []; self.assessments = {}; self.safety = None
    def list_projects(self): return self.projects
    def get_manifest(self, _): return self.manifest
    def list_candidates(self): return self.candidates
    def get_assessment(self, *key): return self.assessments.get(key)
    def list_reviews(self, reconcile=False): return self.reviews
    def list_leads(self): return self.leads
    def list_source_runs(self): return self.runs
    def get_safety_report(self, *_): return self.safety
    def observation_trend(self, _): return {"sample_count": 2, "deltas_per_day": {"stars": 1.5}}
    def get_latest_sbom_summary(self, _): return {"component_count": 2, "manifest_digest": "m"}
    def get_latest_scheduler_run(self): return {"status": "success", "started_at": "2025-01-01T00:00:00Z", "finished_at": "2025-01-01T00:01:00Z"}


class SnapshotTests(unittest.TestCase):
    def test_global_snapshot_is_bounded_sanitized_and_read_only(self):
        store = Store(); store.projects += [{"id": "p2", "host_path": "/tmp/private", "name": "x", "annotations": {}}]
        store.candidates += [{**store.candidates[0], "github_id": i, "name": "n"} for i in range(2, 140)]
        store.leads = [{"source": "web", "title": "lead", "canonical_url": "https://example.test/a", "status": "unverified"}, {"source": "web", "title": "bad", "canonical_url": "https://u:p@example.test/a#x", "status": "verified"}]
        store.runs = [{"source": "web", "status": "success", "started_at": "2025-01-01T00:00:00Z", "data": {}}]
        raw = json.dumps(build_snapshot(store))
        self.assertEqual(100, len(json.loads(raw)["candidates"])); self.assertIn("sbom", json.loads(raw)["projects"][0]); self.assertIn("unverified", json.loads(raw)["leads"])
        for value in ("drop", "/tmp/private", "u:p@example"): self.assertNotIn(value, raw)

    def test_reviews_all_outcomes_safety_and_current_assessment(self):
        store = Store(); store.assessments[(1, semantic_manifest_digest(store.manifest), "e" * 64)] = {"data": {"relevance_score": .9, "reasons": ["match"], "matched_terms": ["python"]}}
        store.reviews = [{"id": i, "github_id": 1, "status": status, "verdict": "not_recommended", "manifest_digest": "old", "evidence_digest": "old", "report": "{}"} for i, status in enumerate(("pending", "running", "blocked", "cancelled", "abandoned", "error"))]
        store.safety = {"status": "suspicious", "coverage": {"bounded": True, "complete": False, "file_count": 1, "limitations": ["truncated"]}, "findings": [{"rule_id": "x"}]}
        result = build_snapshot(store); candidate = result["candidates"][0]
        self.assertEqual({"pending", "running", "blocked", "cancelled", "abandoned", "error"}, {r["status"] for r in result["reviews"]}); self.assertTrue(candidate["review_stale"]); self.assertEqual("suspicious", candidate["safety"]["status"]); self.assertEqual("persisted", candidate["assessments"][0]["assessment"]["status"])

    def test_unavailable_and_project_scoped_review_currency_and_trends(self):
        store = Store(); store.projects.append({"id": "p2", "name": "Other", "annotations": {}})
        digest = semantic_manifest_digest(store.manifest)
        report = json.dumps({"verdict": "recommended", "confidence": "high", "summary": "safe", "benefits": [], "risks": [], "required_checks": [], "scope_boundaries": []})
        store.assessments[(1, digest, "e" * 64)] = {"data": {"relevance_score": .9}}
        store.reviews = [
            {"id": 1, "project_id": "p1", "github_id": 1, "status": "reviewed", "verdict": "recommended", "manifest_digest": digest, "evidence_digest": "e" * 64, "provider": "codex", "model": "gpt-test", "profile": "general", "prompt_schema": "schema-v1", "report": report},
            {"id": 2, "project_id": "p2", "github_id": 1, "status": "reviewed", "verdict": "watch", "manifest_digest": "old", "evidence_digest": "e" * 64, "report": report},
        ]
        store.candidates.append({"github_id": 2, "owner": "o", "name": "private", "public": 0, "canonical_url": "https://github.com/o/private", "evidence_digest": "f" * 64})
        store.observation_trend = lambda _cid: {"sample_count": 2, "latest_stars": 3, "latest_forks": 1, "raw": "drop", "deltas_per_day": {"stars": 1.5, "forks": float("nan"), "raw": "drop"}}
        result = build_snapshot(store); candidate = result["candidates"][0]
        self.assertEqual(2, len(result["candidates"])); self.assertEqual("unavailable", result["candidates"][1]["availability"])
        self.assertEqual("p1", candidate["assessments"][0]["project_id"]); self.assertTrue(candidate["assessments"][0]["review_current"])
        self.assertEqual("p2", candidate["assessments"][1]["project_id"]); self.assertTrue(candidate["assessments"][1]["review_stale"])
        self.assertTrue(candidate["review_current"]); self.assertTrue(candidate["review_stale"]); self.assertEqual("recommended", candidate["review"]["verdict"])
        self.assertEqual({"sample_count", "latest_stars", "latest_forks", "deltas_per_day"}, set(candidate["trend"])); self.assertEqual({"stars"}, set(candidate["trend"]["deltas_per_day"]))
        self.assertEqual("codex", candidate["assessments"][0]["review"]["provider"]); self.assertNotIn("raw_response_hash", json.dumps(result))

    def test_safety_status_does_not_change_assessment_recommendation(self):
        store = Store(); store.assessments[(1, semantic_manifest_digest(store.manifest), "e" * 64)] = {"data": {"relevance_score": .9}}
        baseline = build_snapshot(store)["candidates"][0]["assessments"][0]["assessment"]["recommendation"]
        store.safety = {"status": "suspicious", "ruleset_version": "ecosystem-safety-v1", "coverage": {"bounded": True, "complete": False, "file_count": 1, "byte_count": 1, "limitations": ["truncated"]}, "findings": [{"rule_id": "x", "severity": "high", "location": "metadata:name", "count": 1}]}
        self.assertEqual(baseline, build_snapshot(store)["candidates"][0]["assessments"][0]["assessment"]["recommendation"])

    def test_links_and_structured_safety_are_tightly_bounded(self):
        self.assertIsNone(_url("https://user:pass@example.test/repo")); self.assertIsNone(_url("https://example.test:444/repo")); self.assertIsNone(_url("javascript:alert(1)")); self.assertEqual("https://example.test:443/repo", _url("https://example.test:443/repo"))
        store = Store(); store.safety = {"status": "unknown", "coverage": {"file_count": -1, "byte_count": 999999999, "limitations": []}, "findings": [{"rule_id": "x", "severity": "high", "location": "a", "count": -2}, {"rule_id": "y", "severity": "low", "location": "b", "count": 1000}]}
        safety = build_snapshot(store)["candidates"][0]["safety"]
        self.assertEqual("incomplete", safety["status"]); self.assertEqual(0, safety["coverage"]["file_count"]); self.assertEqual(0, safety["coverage"]["byte_count"]); self.assertEqual([0, 0], [f["count"] for f in safety["findings"]])

    def test_no_forbidden_imports_or_mutation_controls(self):
        source = Path("tinkertom/ecosystem_dashboard.py").read_text()
        for forbidden in ("ecosystem_delivery", "ecosystem_review", "ecosystem_service", "dashboard_action", "perform_action", "def _future", "do_POST"):
            self.assertNotIn(forbidden, source)
        for unsafe in ("innerHTML", "document.write", "eval(", "fetch('/api/action", "<button", "<form"):
            self.assertNotIn(unsafe, JS)
        self.assertEqual(1, JS.count("fetch('/api/state')")); self.assertIn("textContent", JS); self.assertIn("createElement", JS)
        self.assertIn("line('GitHub ID',c.github_id)", JS)


class SchedulerTests(unittest.TestCase):
    def test_one_cycle_semantics_and_failure_sanitation(self):
        calls = []; store = Store()
        def cycle(*args, **kwargs): calls.append((args, kwargs)); return {"status": "success"}
        scheduler = DashboardScheduler(Path.cwd(), 60, store=store, call=cycle); self.assertTrue(scheduler.run_once()); self.assertEqual(1, len(calls)); self.assertIs(calls[0][0][0], store); scheduler.stop()
        scheduler = DashboardScheduler(Path.cwd(), 60, store=store, call=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("secret /tmp/x"))); scheduler.run_once(); self.assertEqual("scheduled radar run failed", scheduler.status()["error"]); self.assertNotIn("secret", json.dumps(scheduler.status()))


class HTTPTests(unittest.TestCase):
    def setUp(self):
        try: self.server = DashboardServer(tempfile.mkdtemp(), store=Store(), port=0); self.server.start()
        except PermissionError: self.skipTest("local sockets unavailable")
        self.addCleanup(self.server.close)
    def request(self, method, path, headers=None):
        conn = http.client.HTTPConnection(self.server.host, self.server.port, timeout=2); conn.request(method, path, headers={"Host": "tailnet.example", **(headers or {})}); response = conn.getresponse(); body = response.read(); out = response.status, dict(response.getheaders()), body; conn.close(); return out
    def test_tailscale_host_get_head_and_methods(self):
        for path in ("/", "/app.js", "/style.css", "/api/state"): self.assertEqual(200, self.request("GET", path)[0])
        status, headers, body = self.request("HEAD", "/api/state"); self.assertEqual(200, status); self.assertEqual(b"", body); self.assertEqual("no-store", headers["Cache-Control"]); self.assertEqual("nosniff", headers["X-Content-Type-Options"])
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"): self.assertEqual(405, self.request(method, "/")[0])
    def test_generic_500_and_lifecycle(self):
        with patch("tinkertom.ecosystem_dashboard.build_snapshot", side_effect=RuntimeError("secret")): status, _, body = self.request("GET", "/api/state")
        self.assertEqual(500, status); self.assertEqual({"error": "server error"}, json.loads(body)); self.server.close(); self.server.close();
        with self.assertRaises(RuntimeError): self.server.start()


if __name__ == "__main__": unittest.main()
