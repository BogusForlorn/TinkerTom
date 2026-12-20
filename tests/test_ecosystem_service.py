import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from tinkertom.ecosystem import RadarStore, collect_manifest
from tinkertom.ecosystem_service import ecosystem_call


class EcosystemServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.radar = self.root / "radar"
        self.env = patch.dict(os.environ, {"TINKERTOM_RADAR_HOME": str(self.radar)}, clear=False)
        self.env.start()
        self.store = RadarStore(self.radar)
        self.store.add_project(self.workspace, annotations={"purpose": "tools"})

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def call(self, **args):
        output, error = ecosystem_call(self.workspace, args)
        self.assertFalse(error, output)
        return json.loads(output)

    def candidate(self, github_id=7):
        self.store.upsert_candidate({"github_id": github_id, "owner": "owner", "name": "repo",
            "public": True, "private": False, "visibility": "public", "description": "tools"})

    def test_service_inventory_sbom_redaction(self):
        dependency = "private-package"
        (self.workspace / "package.json").write_text(json.dumps({"dependencies": {dependency: "^1.2.3"}}))
        registered = self.call(action="register", annotations={"purpose": "safe", "secret": "SECRET_ANNOTATION"})
        self.assertNotIn("SECRET_ANNOTATION", json.dumps(registered))
        scanned = self.call(action="scan")
        status = self.call(action="status")
        raw = json.dumps({"scanned": scanned, "status": status})
        self.assertIn("sbom_digest", raw); self.assertIn("component_count", raw)
        for secret in (str(self.workspace), self.store.list_projects()[0]["id"], dependency, "^1.2.3", "SECRET_ANNOTATION"):
            self.assertNotIn(secret, raw)

    def test_every_action_is_bounded_and_project_scoped(self):
        internal = ("HOST_PATH_SENTINEL", "MANIFEST_DIGEST_SENTINEL", "EVIDENCE_DIGEST_SENTINEL",
                    "RAW_RESPONSE_HASH_SENTINEL", "OWNER_PID_SENTINEL", "CACHE_KEY_SENTINEL",
                    "RAW_EVIDENCE_SENTINEL", "REPORT_SENTINEL", "HELPER_ENVELOPE_SENTINEL",
                    "TOKEN_SENTINEL", "HEADER_SENTINEL")
        self.assertEqual(self.call(action="status")["action"], "status")
        registered = self.call(action="register", annotations={"purpose": "updated"})
        self.assertNotIn("project_id", registered)
        for sentinel in internal: self.assertNotIn(sentinel, json.dumps(registered))
        self.assertEqual(self.call(action="scan")["action"], "scan")
        with patch("tinkertom.ecosystem_service.discover_public_repositories", return_value={
                "status": "success", "ids": [7], "source_health": {"status": 200, "token": "TOKEN_SENTINEL",
                "header": "HEADER_SENTINEL"}, "errors": [], "raw": "RAW_EVIDENCE_SENTINEL"}):
            discovered = self.call(action="discover", limit=1)
        self.assertEqual(discovered["ids"], [7])
        for sentinel in internal: self.assertNotIn(sentinel, json.dumps(discovered))
        self.candidate()
        assessed = self.call(action="assess", github_id=7)
        self.assertEqual(assessed["assessments"][0]["github_id"], 7)
        for sentinel in internal: self.assertNotIn(sentinel, json.dumps(assessed))
        with patch("tinkertom.ecosystem_review.deep_review", new=AsyncMock(return_value={
                "id": 3, "github_id": 7, "status": "blocked", "verdict": "inconclusive",
                "report": json.dumps({"confidence": "low", "summary": "bounded", "raw": "REPORT_SENTINEL",
                "host_path": "HOST_PATH_SENTINEL", "manifest_digest": "MANIFEST_DIGEST_SENTINEL",
                "evidence_digest": "EVIDENCE_DIGEST_SENTINEL", "raw_response_hash": "RAW_RESPONSE_HASH_SENTINEL",
                "owner_pid": "OWNER_PID_SENTINEL", "cache_key": "CACHE_KEY_SENTINEL",
                "helper": "HELPER_ENVELOPE_SENTINEL"}), "updated_at": "2020-01-01T00:00:00Z",
                "raw_response_hash": "RAW_RESPONSE_HASH_SENTINEL", "owner_pid": 1})):
            reviewed = self.call(action="review", github_id=7)
        self.assertEqual(reviewed["review"]["status"], "blocked")
        for sentinel in internal: self.assertNotIn(sentinel, json.dumps(reviewed))
        listed = self.call(action="list")
        self.assertEqual(len(listed["reviews"]), 0)  # mocked review was not persisted
        for sentinel in internal: self.assertNotIn(sentinel, json.dumps(listed))

    def test_assess_without_id_covers_current_candidates_and_targeted_is_narrow(self):
        self.call(action="scan")
        self.candidate(7)
        self.candidate(8)
        bulk = self.call(action="assess")
        self.assertEqual({row["github_id"] for row in bulk["assessments"]}, {7, 8})
        targeted = self.call(action="assess", github_id=8)
        self.assertEqual([row["github_id"] for row in targeted["assessments"]], [8])

    def test_list_filters_persisted_reviews_to_current_project(self):
        self.call(action="scan")
        self.candidate()
        projects = self.store.list_projects()
        other = self.root / "other"
        other.mkdir()
        other_id = self.store.add_project(other)
        current_id = next(p["id"] for p in projects if p["host_path"] == str(self.workspace.resolve()))
        for project_id, attempt in ((current_id, "current"), (other_id, "other")):
            self.store.create_review(project_id=project_id, github_id=7, manifest_digest="m", evidence_digest="e",
                                     attempt=attempt, status="reviewed", verdict="watch",
                                     report=json.dumps({"confidence": "medium", "summary": attempt}))
        listed = self.call(action="list")
        self.assertEqual([row["summary"] for row in listed["reviews"]], ["current"])

    def test_validation_and_unknown_candidates(self):
        for args in (None, {}, {"action": "missing"}, {"action": "review"}, {"action": "status", "limit": 1},
                     {"action": "discover", "github_id": 1}, {"action": "review", "force": True},
                     {"action": "status", "github_id": 1}, {"action": "status", "force": False},
                     {"action": "status", "unknown": 1}, {"action": "register", "annotations": []},
                     {"action": "discover", "annotations": {}}, {"action": "assess", "limit": 1},
                     {"action": "assess", "force": False}, {"action": "list", "github_id": 1}):
            with self.subTest(args=args), self.assertRaises(ValueError): ecosystem_call(self.workspace, args)
        for args in ({"action": "discover", "limit": True}, {"action": "discover", "limit": 0},
                     {"action": "discover", "limit": 31}, {"action": "review", "github_id": True},
                     {"action": "review", "github_id": 0},
                     {"action": "review", "github_id": 1, "force": 1}):
            with self.subTest(args=args), self.assertRaises(ValueError): ecosystem_call(self.workspace, args)
        for action in ("assess", "review"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "unknown candidate"):
                ecosystem_call(self.workspace, {"action": action, "github_id": 999})

    def test_discover_limits_and_review_force_are_forwarded(self):
        self.call(action="scan")
        with patch("tinkertom.ecosystem_service.discover_public_repositories", return_value={"status": "success", "ids": []}) as discover:
            self.call(action="discover", limit=1)
            self.call(action="discover", limit=30)
        self.assertEqual([c.args[-1] for c in discover.call_args_list], [1, 30])
        self.candidate()
        result = {"id": 1, "github_id": 7, "status": "reviewed", "verdict": "watch", "report": "{}", "updated_at": "now"}
        with patch("tinkertom.ecosystem_review.deep_review", new=AsyncMock(return_value=result)) as review:
            self.call(action="review", github_id=7, force=True)
            self.call(action="review", github_id=7, force=False)
        self.assertEqual([c.kwargs["force"] for c in review.await_args_list], [True, False])

    def test_status_and_list_are_read_only_but_store_default_reconciles(self):
        project_id = self.store.list_projects()[0]["id"]
        self.call(action="scan")
        self.candidate()
        rid = self.store.create_review(project_id=project_id, github_id=7, manifest_digest="m", evidence_digest="e",
                                       attempt="dead", status="running", error="keep", owner_pid=999999)
        before = self.store.get_review(rid)
        self.call(action="status")
        self.call(action="list")
        after = self.store.get_review(rid)
        self.assertEqual({k: after[k] for k in ("status", "updated_at", "error")},
                         {k: before[k] for k in ("status", "updated_at", "error")})
        self.assertEqual(self.store.list_reviews()[0]["status"], "abandoned")

    def test_list_renders_only_safe_current_project_terminal_outcomes(self):
        self.call(action="scan")
        current = self.store.list_projects()[0]["id"]
        other = self.root / "other"
        other.mkdir()
        other_id = self.store.add_project(other)
        outcomes = [("reviewed", "recommended", "high", "reviewed summary"),
                    ("blocked", "watch", "medium", "blocked summary"),
                    ("cancelled", "trial", "low", "cancelled summary"),
                    ("abandoned", "not_recommended", "high", "abandoned summary"),
                    ("error", None, "invalid", "error summary")]
        for index in range(1, 6):
            self.candidate(index)
        self.candidate(99)
        for index, (status, verdict, confidence, summary) in enumerate(outcomes, 1):
            self.store.create_review(project_id=current, github_id=index, manifest_digest="m", evidence_digest="e",
                                     status=status, verdict=verdict, report=json.dumps({"confidence": confidence, "summary": summary,
                                     "raw_response_hash": "REPORT_SENTINEL", "raw": "RAW_REPORT_SENTINEL"}),
                                     owner_pid=987654, cache_key="CACHE_SENTINEL", provider="PROVIDER_SENTINEL",
                                     model="MODEL_SENTINEL", profile="PROFILE_SENTINEL")
        self.store.create_review(project_id=other_id, github_id=99, manifest_digest="m", evidence_digest="e",
                                 status="reviewed", verdict="watch", report=json.dumps({"summary": "other summary"}))
        result = self.call(action="list")
        self.assertEqual({row["summary"] for row in result["reviews"]}, {x[3] for x in outcomes})
        for row in result["reviews"]:
            self.assertEqual(set(row), {"id", "github_id", "status", "verdict", "confidence", "summary", "updated_at"})
        self.assertEqual(next(row["verdict"] for row in result["reviews"] if row["status"] == "error"), "inconclusive")
        raw = json.dumps(result)
        for sentinel in ("HOST_PATH_SENTINEL", "MANIFEST_DIGEST_SENTINEL", "EVIDENCE_DIGEST_SENTINEL", "REPORT_SENTINEL", "RAW_REPORT_SENTINEL", "CACHE_SENTINEL", "PROVIDER_SENTINEL", "MODEL_SENTINEL", "PROFILE_SENTINEL", "other summary"):
            self.assertNotIn(sentinel, raw)

    def test_status_health_is_allowlisted_and_workspace_is_strict(self):
        store = RadarStore(self.radar)
        run = store.start_source_run("github", data={"status": 200, "error": "safe", "debug": "drop", "token": "drop"})
        store.finish_source_run(run, "success", {"status": 200, "authentication": "anonymous", "debug": "drop"})
        result = self.call(action="status")
        raw = json.dumps(result)
        self.assertNotIn("debug", raw)
        self.assertNotIn("token", raw)
        link = self.root / "link"
        link.symlink_to(self.workspace, target_is_directory=True)
        with self.assertRaises(ValueError): ecosystem_call(link, {"action": "status"})

    def test_action_enum_has_no_delivery_or_integration(self):
        from tinkertom.ecosystem_service import _ACTIONS
        from tinkertom.mcp import TOOLS

        tool = next(tool for tool in TOOLS if tool["name"] == "ecosystem_radar")
        actions = tool["inputSchema"]["properties"]["action"]["enum"]
        self.assertEqual(set(actions), _ACTIONS)
        for forbidden in ("deliver", "delivery", "integrate", "integration", "apply", "install"):
            self.assertNotIn(forbidden, actions)

    def test_candidate_availability_preserves_public_state_and_normalizes_url(self):
        self.call(action="scan")
        self.candidate(7)
        self.store.mark_candidate_unavailable(7)
        self.store.upsert_candidate({"github_id": 8, "owner": "owner", "name": "public-repo", "public": True,
            "private": False, "visibility": "public", "canonical_url": "https://github.com/owner/public-repo/"})
        result = self.call(action="list")
        by_id = {row["github_id"]: row for row in result["candidates"]}
        self.assertEqual("unavailable", by_id[7]["availability"])
        self.assertEqual("https://github.com/owner/repo", by_id[7]["canonical_url"])
        self.assertEqual("available", by_id[8]["availability"])
        self.assertEqual("https://github.com/owner/public-repo", by_id[8]["canonical_url"])

    def test_trend_is_fixed_allowlist_without_observation_listing(self):
        self.call(action="scan")
        self.candidate()
        self.store.observation_trend = lambda _cid: {"sample_count": 2, "latest_stars": 3,
            "latest_forks": 1, "stars_per_day": 1.5, "forks_per_day": float("nan"),
            "deltas_per_day": {"stars": 1.5, "forks": float("nan"), "secret": "drop"}, "secret": "drop"}
        with patch.object(self.store, "list_observations", side_effect=AssertionError("must not list observations")):
            with patch("tinkertom.ecosystem_service.RadarStore", return_value=self.store):
                row = self.call(action="list")["candidates"][0]
        self.assertEqual({"sample_count", "latest_stars", "latest_forks", "stars_per_day", "forks_per_day", "deltas_per_day"}, set(row["trend"]))
        self.assertEqual({"stars"}, set(row["trend"]["deltas_per_day"]))

    def test_safety_is_closed_and_bounded(self):
        self.call(action="scan")
        self.store.upsert_candidate({"github_id": 7, "owner": "owner", "name": "repo", "public": True,
            "private": False, "visibility": "public", "evidence_digest": "e" * 64})
        unsafe = {"status": "arbitrary", "coverage": {"complete": "yes", "file_count": 999,
            "byte_count": 999999999, "raw": "drop"}, "findings": [{"rule_id": "rule/x", "severity": "high",
            "location": "file:1", "count": 5000, "content": "drop"}] * 40}
        with patch.object(self.store, "get_safety_report", return_value=unsafe), \
             patch("tinkertom.ecosystem_service.RadarStore", return_value=self.store):
            row = self.call(action="list")["candidates"][0]
        self.assertEqual("incomplete", row["safety"]["status"])
        self.assertEqual({"complete", "file_count", "byte_count"}, set(row["safety"]["coverage"]))
        self.assertEqual(64, row["safety"]["coverage"]["file_count"])
        self.assertEqual(2 * 1024 * 1024, row["safety"]["coverage"]["byte_count"])
        self.assertLessEqual(len(row["safety"]["findings"]), 32)
        self.assertEqual(999, row["safety"]["findings"][0]["count"])

    def test_assessment_listing_is_independent_of_safety_status(self):
        self.call(action="scan")
        self.store.upsert_candidate({"github_id": 7, "owner": "owner", "name": "repo", "public": True,
            "private": False, "visibility": "public", "evidence_digest": "e" * 64})
        self.call(action="assess", github_id=7)
        with patch.object(self.store, "get_safety_report", return_value={"status": "no_indicators"}), \
             patch("tinkertom.ecosystem_service.RadarStore", return_value=self.store):
            clean = self.call(action="list")
        with patch.object(self.store, "get_safety_report", return_value={"status": "suspicious"}), \
             patch("tinkertom.ecosystem_service.RadarStore", return_value=self.store):
            suspicious = self.call(action="list")
        self.assertEqual(clean["assessments"], suspicious["assessments"])

    def test_status_and_scheduler_summaries_bound_leads_without_lead_details(self):
        self.store.upsert_lead("feed", "https://example.com/SENTINEL_URL", "SENTINEL_TITLE")
        self.store.record_scheduler_run("2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z", "success",
            {"source": {"status": "success", "lead_count": 10**9,
                         "title": "SENTINEL_TITLE", "url": "https://example.com/SENTINEL_URL"}})
        result = self.call(action="status")
        raw = json.dumps(result)
        self.assertEqual({"status", "lead_count"}, set(result["scheduler"]["latest_run"]["summary"]["source"]))
        self.assertEqual(10**6, result["scheduler"]["latest_run"]["summary"]["source"]["lead_count"])
        self.assertNotIn("SENTINEL_TITLE", raw)
        self.assertNotIn("SENTINEL_URL", raw)

    def test_scheduler_and_source_health_are_sanitized(self):
        self.store.record_scheduler_run("2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z", "skipped_live_lease",
            {"discovered": 99999999, "source": {"status": "not_due", "lead_count": 4, "title": "SENTINEL"}, "path": "SENTINEL"})
        run = self.call(action="status")["scheduler"]["latest_run"]
        self.assertEqual("skipped_live_lease", run["status"])
        self.assertEqual(10**6, run["summary"]["discovered"])
        self.assertEqual({"status", "lead_count"}, set(run["summary"]["source"]))
        source = self.store.start_source_run("github", data={"authentication": "SENTINEL", "error": "SENTINEL"})
        self.store.finish_source_run(source, "success", {"authentication": "SENTINEL", "error": "SENTINEL",
            "rate_limit": {"x-ratelimit-limit": "999999999999999", "x-ratelimit-remaining": "4", "x-ratelimit-reset": "5", "raw": "SENTINEL"}})
        raw = json.dumps(self.call(action="status"))
        self.assertNotIn("SENTINEL", raw)
        self.assertNotIn("title", raw)


if __name__ == "__main__":
    unittest.main()
