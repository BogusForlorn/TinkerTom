import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from tinkertom.ecosystem import review_currency_key, semantic_manifest_digest
from tinkertom.ecosystem_safety import RULESET_VERSION
from tinkertom.ecosystem_dashboard import CSS, DashboardScheduler, DashboardServer, JS, _assessment, _compact_summary, _text, _url, build_snapshot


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
    def test_compact_summary_selects_persisted_current_rows_deterministically(self):
        rows = [
            {"project_id": "z", "project": "Same", "current": True, "assessment": {"status": "persisted", "recommendation": "trial"}, "_data": {"relevance_score": .655}, "review": {"status": "reviewed", "verdict": "recommended"}, "review_current": True},
            {"project_id": "a", "project": "Same", "current": True, "assessment": {"status": "persisted", "recommendation": "not_recommended", "conflicts": ["x"]}, "_data": {"relevance_score": .655}, "review": {"status": "pending", "outcome": "pending"}, "review_stale": True},
            {"project_id": "ignored", "project": "Top", "current": False, "assessment": {"status": "persisted"}, "_data": {"relevance_score": 1}},
        ]
        summary = _compact_summary(rows)
        self.assertEqual(("a", "Same", 66), (summary["project_id"], summary["project"], summary["interest_percent"]))
        self.assertEqual("pending", summary["review"]); self.assertEqual(1, summary["other_count"]); self.assertFalse(summary["other_project_caution"])
        rows[1]["review_stale"] = True
        self.assertTrue(_compact_summary(rows)["review_stale"])

    def test_compact_summary_distinguishes_missing_and_zero_and_other_caution(self):
        zero = {"project_id": "p", "project": "P", "current": True, "assessment": {"status": "persisted", "recommendation": "watch"}, "_data": {"relevance_score": 0}}
        summary = _compact_summary([zero])
        self.assertTrue(summary["has_current_rating"]); self.assertEqual(0, summary["interest_percent"])
        self.assertTrue(_compact_summary([])["no_current_rating"])
        top = dict(zero, project_id="top", project="Top", _data={"relevance_score": .9})
        other = dict(zero, project_id="q", project="Q", _data={"relevance_score": .1}, assessment={"status": "persisted", "recommendation": "not_recommended", "conflicts": []})
        self.assertTrue(_compact_summary([top, other])["other_project_caution"])

    def test_compact_summary_does_not_display_missing_review(self):
        row = {"project_id": "p", "project": "P", "current": True, "assessment": {"status": "persisted", "recommendation": "watch"}, "_data": {"relevance_score": .5}, "review": {"status": "error", "outcome": "error"}}
        self.assertIsNone(_compact_summary([row])["review"])

    def test_dashboard_projection_removes_spoofing_controls(self):
        for value in ("\u0085", "\u202e", "\u2066", "\u200b", "\ufeff"):
            self.assertNotIn(value, _text("safe" + value + "text"))

    def test_language_assessment_projection_is_bounded_and_rendered(self):
        value = _assessment({"relevance_score": .5, "language_flags": ["gap", "conflict", "bad"], "project_languages": ["python"], "candidate_languages": ["go"], "integration_guidance": ["use a separate service", "secret token=bad"]})
        self.assertEqual(["gap"], value["language_flags"])
        self.assertEqual(["use a separate service", "[redacted]"], value["integration_guidance"])
        self.assertIn("Language fit", JS); self.assertIn("Integration guidance", JS)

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
            {"id": 1, "project_id": "p1", "github_id": 1, "status": "reviewed", "verdict": "recommended", "manifest_digest": digest, "evidence_digest": "e" * 64, "assessment_key": review_currency_key({"relevance_score": .9}, digest, "e" * 64, {"ruleset_version": RULESET_VERSION, "report_digest": ""}), "provider": "codex", "model": "gpt-test", "profile": "general", "prompt_schema": "schema-v1", "report": report},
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

    def test_exact_currency_required_but_route_does_not_matter(self):
        store = Store(); digest = semantic_manifest_digest(store.manifest); assessment = {"relevance_score": .9, "reasons": ["match"]}
        store.assessments[(1, digest, "e" * 64)] = {"data": assessment}
        base = {"id": 1, "project_id": "p1", "github_id": 1, "status": "reviewed", "verdict": "recommended", "manifest_digest": digest, "evidence_digest": "e" * 64, "report": "{}"}
        store.reviews = [dict(base, assessment_key=None), dict(base, id=2, assessment_key="old")]
        self.assertFalse(build_snapshot(store)["candidates"][0]["review_current"])
        key = review_currency_key(assessment, digest, "e" * 64, {"ruleset_version": RULESET_VERSION, "report_digest": ""})
        store.reviews = [dict(base, assessment_key=key, provider="route-a", model="one", profile="a"), dict(base, id=2, assessment_key=key, provider="route-b", model="two", profile="b")]
        self.assertTrue(build_snapshot(store)["candidates"][0]["review_current"])

    def test_current_matches_rank_before_alphabetical_history_and_retain_bound(self):
        store = Store(); digest = semantic_manifest_digest(store.manifest); store.candidates = [
            {"github_id": 2, "owner": "a", "name": "irrelevant", "public": 1, "canonical_url": "https://github.com/a/irrelevant", "evidence_digest": "f" * 64},
            {"github_id": 1, "owner": "z", "name": "relevant", "public": 1, "canonical_url": "https://github.com/z/relevant", "evidence_digest": "e" * 64},
        ]; store.assessments[(1, digest, "e" * 64)] = {"data": {"relevance_score": .8}}
        result = build_snapshot(store)
        self.assertEqual([1, 2], [candidate["github_id"] for candidate in result["candidates"]]); self.assertEqual(2, len(result["candidates"])); self.assertTrue(result["candidates"][0]["current_match"])
        def private_keys(value):
            if isinstance(value, dict):
                return [key for key, item in value.items() if isinstance(key, str) and key.startswith("_")] + sum((private_keys(item) for item in value.values()), [])
            if isinstance(value, list): return sum((private_keys(item) for item in value), [])
            return []
        self.assertEqual([], private_keys(result))

    def test_safety_status_does_not_change_assessment_recommendation(self):
        store = Store(); store.assessments[(1, semantic_manifest_digest(store.manifest), "e" * 64)] = {"data": {"relevance_score": .9}}
        baseline = build_snapshot(store)["candidates"][0]["assessments"][0]["assessment"]["recommendation"]
        store.safety = {"status": "suspicious", "ruleset_version": "ecosystem-safety-v1", "coverage": {"bounded": True, "complete": False, "file_count": 1, "byte_count": 1, "limitations": ["truncated"]}, "findings": [{"rule_id": "x", "severity": "high", "location": "metadata:name", "count": 1}]}
        self.assertEqual(baseline, build_snapshot(store)["candidates"][0]["assessments"][0]["assessment"]["recommendation"])

    def test_links_and_structured_safety_are_tightly_bounded(self):
        self.assertIsNone(_url("https://user:pass@example.test/repo")); self.assertIsNone(_url("https://example.test:444/repo")); self.assertIsNone(_url("javascript:alert(1)")); self.assertEqual("https://example.test:443/repo", _url("https://example.test:443/repo"))
        store = Store(); store.safety = {"status": "unknown", "coverage": {"file_count": -1, "byte_count": 999999999, "limitations": []}, "findings": [{"rule_id": "instruction_takeover", "severity": "high", "location": "a", "count": -2}, {"rule_id": "concealment", "severity": "medium", "location": "b", "count": 1000}]}
        safety = build_snapshot(store)["candidates"][0]["safety"]
        self.assertEqual("incomplete", safety["status"]); self.assertEqual(0, safety["coverage"]["file_count"]); self.assertEqual(0, safety["coverage"]["byte_count"]); self.assertEqual([0, 0], [f["count"] for f in safety["findings"]])

    def test_safety_projection_keeps_known_indicators_and_drops_unknown_labels(self):
        store = Store(); store.safety = {"status": "suspicious", "coverage": {"bounded": True, "complete": False, "file_count": 1, "byte_count": 10, "limitations": []}, "findings": [
            {"rule_id": "secret_exfiltration", "severity": "high", "location": "evidence:readme:README.md", "count": 2},
            {"rule_id": "unknown_rule", "severity": "high", "location": "evidence:readme:README.md", "count": 3},
            {"rule_id": "tool_execution", "severity": "critical", "location": "evidence:readme:README.md", "count": 4},
        ]}
        findings = build_snapshot(store)["candidates"][0]["safety"]["findings"]
        self.assertEqual([{"rule_id": "secret_exfiltration", "severity": "high", "location": "evidence:readme:README.md", "count": 2}], findings)

    def test_no_forbidden_imports_or_mutation_controls(self):
        source = Path("tinkertom/ecosystem_dashboard.py").read_text()
        for forbidden in ("ecosystem_delivery", "ecosystem_review", "ecosystem_service", "dashboard_action", "perform_action", "def _future", "do_POST"):
            self.assertNotIn(forbidden, source)
        for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "fetch('/api/action", "<button", "<form"):
            self.assertNotIn(unsafe, JS)
        self.assertEqual(1, JS.count("fetch('/api/state')")); self.assertIn("textContent", JS); self.assertIn("createElement", JS)
        self.assertIn("line('GitHub ID',c.github_id)", JS)
        self.assertIn("Current matches", JS); self.assertIn("details", JS); self.assertIn("summary", JS); self.assertIn("Other discoveries (", JS)

    def test_progressive_disclosure_renderer_contract(self):
        self.assertIn("className='candidate'", JS); self.assertIn("Interest not rated", JS); self.assertIn("Other project caution", JS)
        for label in ("GitHub ID", "Availability", "Current match", "Description", "Language", "Topics", "Platforms", "License", "Archived", "Fork", "Trend/activity", "Safety", "Safety coverage", "Safety finding", "Score", "Confidence", "Language fit", "Project languages", "Candidate languages", "Language overlap", "Integration guidance", "Reasons", "Matched terms", "Benefits", "Risks", "Conflicts", "Missing context", "Recommendation", "Deep review"):
            self.assertIn(label, JS)
        for safety in ("Suspicious", "Not scanned", "Incomplete/partial", "Complete, no indicators", "unavailable", "archived"):
            self.assertIn(safety, JS)
        self.assertIn("noreferrer noopener", JS); self.assertIn("target='_blank'", JS); self.assertIn("detail-hint", JS)
        self.assertNotIn(".setAttribute('open'", JS); self.assertNotIn("open=true", JS); self.assertNotIn(" open", JS)
        self.assertIn("text-overflow:ellipsis", CSS); self.assertIn("summary:focus-visible", CSS); self.assertIn("details", CSS)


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
