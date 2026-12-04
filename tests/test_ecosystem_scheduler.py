import asyncio
import json
import sqlite3
import socket
import threading
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from urllib.error import HTTPError, URLError

from tinkertom.ecosystem import EvidenceQuotaExceeded, RadarStore, _hash, collect_manifest, semantic_manifest_digest, review_currency_key
from tinkertom.ecosystem_github import discover_public_repositories
from tinkertom.ecosystem_sources import SourceConfig
from tinkertom.ecosystem_scheduler import SchedulerConfig, load_scheduler_config, run_radar_cycle, _error, _lease_heartbeat


class SearchClient:
    def search(self, query, *, per_page=10, cache=None):
        return {"ok": True, "status": 200, "payload": {"items": []}, "headers": {}, "health": {"status": 200}}, None


class SchedulerTests(unittest.TestCase):
    @staticmethod
    def _candidate(github_id, description="tools", evidence_digest="a" * 64):
        return {"github_id": github_id, "owner": "owner", "name": f"repo-{github_id}",
                "public": True, "private": False, "visibility": "public",
                "description": description, "evidence_digest": evidence_digest}

    @staticmethod
    def _config(**changes):
        values = {"max_source_leads": 0, "max_github_candidates": 0, "max_github_queries": 8, "max_evidence": 0,
                  "max_reverification": 0, "max_assessments": 0, "max_deep_reviews": 0}
        values.update(changes)
        return SchedulerConfig(**values)

    def test_config_allows_independent_zero_budgets_and_rejects_bool_nan(self):
        config = SchedulerConfig(max_source_leads=0, max_github_candidates=0,
                                 max_evidence=0, max_reverification=0,
                                 max_assessments=0, max_deep_reviews=0)
        self.assertEqual(config.max_assessments, 0)
        with self.assertRaises(ValueError): SchedulerConfig(max_projects=True)
        with self.assertRaises(ValueError): SchedulerConfig(min_review_score=float("nan"))
        with self.assertRaises(ValueError): SchedulerConfig(max_github_candidates=True)

    def test_error_classification_is_structural_and_does_not_leak_exception_text(self):
        cases = ((RuntimeError("https://secret/runtime"), "runtime"),
                 (ValueError("validation token"), "validation"),
                 (sqlite3.OperationalError("sqlite secret"), "database"),
                 (UnicodeError("unicode secret"), "io"),
                 (OSError("/private/path"), "io"),
                 (HTTPError("https://secret.example/private?token=abc", 503,
                            "secret HTTP response", {}, None), "network"),
                 (URLError("https://secret.example/unreachable?token=abc"), "network"),
                 (socket.timeout("socket timeout https://secret.example"), "network"),
                 (TimeoutError("timeout https://secret"), "network"),
                 (EvidenceQuotaExceeded("quota secret"), "quota"))
        for exc, category in cases:
            try:
                result = _error("step", exc)
                self.assertEqual(result["category"], category)
                self.assertNotIn(str(exc), json.dumps(result))
                self.assertNotIn("secret.example", json.dumps(result))
            finally:
                if isinstance(exc, HTTPError):
                    exc.close()

    def test_lease_heartbeat_renews_without_long_sleep(self):
        class Store:
            def __init__(self): self.calls = []
            def acquire_scheduler_lease(self, owner, **kwargs): self.calls.append((owner, kwargs)); return True
        class ImmediateEvent:
            def __init__(self): self.waits = 0; self.stopped = False
            def wait(self, _interval=None):
                self.waits += 1
                return self.waits > 1 or self.stopped
            def set(self): self.stopped = True
            def is_set(self): return self.stopped
        store = Store()
        real_event = threading.Event
        events = []
        def event_factory():
            event = ImmediateEvent() if not events else real_event()
            events.append(event)
            return event
        with patch("tinkertom.ecosystem_scheduler.threading.Event", side_effect=event_factory):
            stop, thread = _lease_heartbeat(store, "heartbeat", 3, "2026-01-01T00:00:00Z")
            thread.join(2)
            stop.set()
        self.assertTrue(store.calls)
        self.assertEqual(store.calls[0][0], "heartbeat")

    def test_invalid_project_host_paths_are_skipped_before_path_construction(self):
        class Store(RadarStore):
            def list_projects(self):
                return [{"id": "bad", "host_path": None}, {"id": "also-bad", "host_path": 12},
                        {"id": "blank", "host_path": "   "}]
        with tempfile.TemporaryDirectory() as tmp:
            result = run_radar_cycle(Store(Path(tmp) / "state"), config=self._config(), owner="bad-host")
        self.assertEqual(result["projects"], [])
        self.assertEqual(result["errors"], [])

    def test_evidence_partial_with_digest_is_collected_without_partial_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root / "project"; project.mkdir(); store = RadarStore(root / "state")
            store.add_project(project); store.upsert_candidate(self._candidate(1, evidence_digest=""))
            with patch("tinkertom.ecosystem_scheduler.collect_candidate_evidence",
                       return_value={"status": "partial", "evidence_digest": "d" * 64,
                                     "reason_codes": ["tree_request_failed"]}):
                result = run_radar_cycle(store, config=self._config(max_evidence=1), owner="partial-evidence")
        self.assertEqual(result["status"], "success")
        self.assertEqual((result["evidence_collected"], result["evidence_partial"], result["evidence_failed"]), (1, 1, 0))
        self.assertEqual(result["evidence_reasons"], {"tree_request_failed": 1})

    def test_evidence_no_digest_and_thrown_exception_are_failed_with_bounded_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root / "project"; project.mkdir(); store = RadarStore(root / "state")
            store.add_project(project)
            store.upsert_candidate(self._candidate(1, evidence_digest="")); store.upsert_candidate(self._candidate(2, evidence_digest=""))
            with patch("tinkertom.ecosystem_scheduler.collect_candidate_evidence",
                       side_effect=[{"status": "partial", "reason_codes": ["https://raw-secret"]}, RuntimeError("raw secret https://url")]):
                result = run_radar_cycle(store, config=self._config(max_evidence=2), owner="failed-evidence")
        self.assertEqual(result["evidence_failed"], 2)
        self.assertEqual(result["evidence_reasons"], {"no_digest": 1, "exception": 1})
        self.assertNotIn("raw-secret", json.dumps(result))

    def test_lease_and_run_accessor_are_public_and_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RadarStore(Path(tmp))
            self.assertTrue(store.acquire_scheduler_lease("one", now="2026-01-01T00:00:00Z", duration_seconds=30))
            self.assertFalse(store.acquire_scheduler_lease("two", now="2026-01-01T00:00:01Z", duration_seconds=30))
            self.assertTrue(store.acquire_scheduler_lease("one", now="2026-01-01T00:00:01Z", duration_seconds=30))
            self.assertFalse(store.release_scheduler_lease("two"))
            self.assertTrue(store.release_scheduler_lease("one"))
            store.record_scheduler_run("2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", "success", {"safe": True})
            self.assertEqual(store.list_scheduler_runs(latest=True)["status"], "success")

    def test_lease_expired_owner_is_reclaimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RadarStore(Path(tmp))
            self.assertTrue(store.acquire_scheduler_lease("owner-a", now="2026-01-01T00:00:00Z", duration_seconds=30))
            self.assertFalse(store.acquire_scheduler_lease("owner-b", now="2026-01-01T00:00:29Z", duration_seconds=30))
            self.assertTrue(store.acquire_scheduler_lease("owner-b", now="2026-01-01T00:00:31Z", duration_seconds=30))
            self.assertFalse(store.release_scheduler_lease("owner-a"))
            self.assertTrue(store.release_scheduler_lease("owner-b"))

    def test_scheduler_config_file_requires_exact_contract(self):
        valid = {"version": 1, "max_projects": 8, "max_source_leads": 25,
                 "max_github_candidates": 20, "max_github_queries": 8, "max_evidence": 10,
                 "max_reverification": 10, "max_assessments": 50,
                 "max_deep_reviews": 3, "min_review_score": 0.0,
                 "lease_duration_seconds": 300}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scheduler.json"
            path.write_text(json.dumps(valid), encoding="utf-8")
            self.assertEqual(load_scheduler_config(path).max_projects, 8)
            for mutation in ({"extra": 1}, {"max_projects": True}, {"max_projects": 65},
                             {"min_review_score": float("nan")}, {"min_review_score": float("inf")}):
                bad = dict(valid); bad.update(mutation); path.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ValueError): load_scheduler_config(path)

    def test_manual_discovery_evidence_zero_collects_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RadarStore(Path(tmp))
            result = discover_public_repositories(store, {"annotations": {}}, SearchClient(), limit=1, evidence_limit=0)
            self.assertEqual(result["ids"], [])

    def test_scheduler_persists_changed_only_manifest_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root / "project"; project.mkdir()
            store = RadarStore(root / "state"); store.add_project(project)
            config = SchedulerConfig(max_source_leads=0, max_github_candidates=0,
                                     max_github_queries=0,
                                     max_evidence=0, max_reverification=0,
                                     max_assessments=0, max_deep_reviews=0)
            first = run_radar_cycle(store, config=config, owner="test-owner", clock="2026-01-01T00:00:00Z")
            self.assertIn(first["status"], {"success", "partial"})
            count = len(store.list_snapshots(store.list_projects()[0]["id"]))
            second = run_radar_cycle(store, config=config, owner="test-owner", clock="2026-01-01T00:00:01Z")
            self.assertEqual(len(store.list_snapshots(store.list_projects()[0]["id"])), count)
            self.assertEqual(store.list_scheduler_runs(limit=4)[0]["status"], second["status"])

    def test_changed_supported_dependency_adds_one_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root / "project"; project.mkdir()
            dep = project / "requirements.txt"; dep.write_text("requests==1.0\n", encoding="utf-8")
            store = RadarStore(root / "state"); store.add_project(project)
            config = SchedulerConfig(max_source_leads=0, max_github_candidates=0,
                                     max_evidence=0, max_reverification=0,
                                     max_assessments=0, max_deep_reviews=0)
            run_radar_cycle(store, config=config, owner="snapshot", clock="2026-01-01T00:00:00Z")
            before = len(store.list_snapshots(store.list_projects()[0]["id"]))
            dep.write_text("requests==2.0\n", encoding="utf-8")
            run_radar_cycle(store, config=config, owner="snapshot", clock="2026-01-01T00:00:01Z")
            self.assertEqual(len(store.list_snapshots(store.list_projects()[0]["id"])), before + 1)

    def test_partial_source_and_reverification_errors_are_bounded_and_not_leaked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root / "project"; project.mkdir(); store = RadarStore(root / "state")
            store.add_project(project)
            config = SchedulerConfig(max_source_leads=1, max_github_candidates=0,
                                     max_evidence=0, max_reverification=1,
                                     max_assessments=0, max_deep_reviews=0)
            source = {"status": "partial", "lead_count": 0, "errors": ["arbitrary source secret"]}
            with patch("tinkertom.ecosystem_scheduler.load_source_configs",
                       return_value=[SourceConfig("feed", "https://example.com/feed", max_items=1)]), \
                 patch("tinkertom.ecosystem_scheduler.reverify_public_repositories",
                       return_value={"status": "partial", "checked": 0, "errors": ["arbitrary verify secret"]}):
                result = run_radar_cycle(store, config=config, source_fetcher=lambda *a, **k: source,
                                         github_client=SearchClient(), owner="partial", clock="2026-01-01T00:00:00Z")
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["errors_total"], 1)
            self.assertNotIn("arbitrary", json.dumps(result))

    def test_awaitable_reviewer_is_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RadarStore(Path(tmp)); called = []
            async def reviewer(store, project_id, github_id):
                called.append((project_id, github_id))
            # A zero-review cycle still exercises the explicit interface
            # without requiring network clients or candidate setup.
            run_radar_cycle(store, config=SchedulerConfig(max_source_leads=0, max_github_candidates=0,
                           max_evidence=0, max_reverification=0, max_assessments=0, max_deep_reviews=0),
                           reviewer=reviewer, owner="awaitable", clock="2026-01-01T00:00:00Z")
            self.assertEqual(called, [])

    def test_zero_source_budget_skips_invalid_source_file_and_clients(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"; home.mkdir()
            (home / "sources.json").write_text("not json", encoding="utf-8")
            config = SchedulerConfig(max_source_leads=0, max_github_candidates=0,
                                     max_evidence=0, max_reverification=0,
                                     max_assessments=0, max_deep_reviews=0)
            with patch("tinkertom.ecosystem_scheduler.load_source_configs") as load, \
                 patch("tinkertom.ecosystem_scheduler.WebSourceClient") as web, \
                 patch("tinkertom.ecosystem_scheduler.GitHubClient") as github:
                result = run_radar_cycle(RadarStore(Path(tmp) / "state"), config=config,
                                         radar_home=home, owner="zero", clock="2026-01-01T00:00:00Z")
            load.assert_not_called(); web.assert_not_called(); github.assert_not_called()
            self.assertEqual(result["errors_total"], 0)

    def test_scheduler_reverification_uses_candidate_canonical_url_and_stable_id(self):
        class Client:
            def __init__(self): self.paths = []
            def get_json(self, path, **kwargs):
                self.paths.append(path)
                return {"ok": True, "status": 200, "payload": {"id": 7, "owner": {"login": "owner"},
                        "name": "repo", "private": False, "visibility": "public"}}
        with tempfile.TemporaryDirectory() as tmp:
            store = RadarStore(Path(tmp)); store.upsert_candidate({"github_id": 7, "owner": "owner", "name": "repo",
                "public": True, "private": False, "visibility": "public"})
            client = Client()
            result = run_radar_cycle(store, config=SchedulerConfig(max_source_leads=0, max_github_candidates=0,
                max_evidence=0, max_reverification=1, max_assessments=0, max_deep_reviews=0),
                github_client=client, owner="verify", clock="2026-01-01T00:00:00Z")
            self.assertEqual(result["reverified"], 1)
            self.assertIn("/repositories/7", client.paths)

    def test_global_budgets_cover_multiple_projects_and_assessments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); first = root / "first"; second = root / "second"
            first.mkdir(); second.mkdir(); store = RadarStore(root / "state")
            p1 = store.add_project(first, annotations={"purpose": "alpha"})
            p2 = store.add_project(second, annotations={"purpose": "beta"})
            for gid, description in ((1, "alpha"), (2, "beta")):
                store.upsert_candidate(self._candidate(gid, description))
            discovered = []
            def discovery(*args, **kwargs):
                discovered.append(kwargs.get("limit"))
                return {"status": "success", "ids": [1, 2]}
            matched = []
            def matcher(manifest, candidate, evidence):
                matched.append(manifest["annotations"]["purpose"])
                return {"relevance_score": 1.0}
            with patch("tinkertom.ecosystem_scheduler.discover_public_repositories", side_effect=discovery), \
                 patch("tinkertom.ecosystem_scheduler.deterministic_match", side_effect=matcher), \
                 patch("tinkertom.ecosystem_scheduler._run_reviewer") as reviewer:
                result = run_radar_cycle(store, config=self._config(max_github_candidates=2,
                    max_evidence=1, max_assessments=4, max_deep_reviews=2), owner="global-2", clock="2026-01-01T00:00:01Z",
                    github_client=SearchClient())
            self.assertEqual(result["discovered"], 2)
            self.assertLessEqual(sum(discovered), 2)
            self.assertLessEqual(result["evidence"], 1)
            self.assertEqual(result["assessments"], 4)
            self.assertLessEqual(result["reviews"], 2)
            self.assertEqual(reviewer.call_count, result["reviews"])
            self.assertEqual(set(matched), {"alpha", "beta"})
            self.assertEqual(len(store.list_projects()), 2)

    def test_scheduler_preserves_discovery_order_through_reverify_evidence_and_assessment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root / "project"; project.mkdir(); store = RadarStore(root / "state")
            store.add_project(project, annotations={"purpose": "tools"})
            for github_id in (30, 5, 17):
                store.upsert_candidate(self._candidate(github_id, evidence_digest=""))
            reverified = []; evidenced = []; assessed = []

            def collect(store, client, candidate):
                evidenced.append(candidate["github_id"])
                store.update_candidate_evidence_digest(candidate["github_id"], "d" * 64)
                return {"status": "success"}

            def match(manifest, candidate, evidence):
                assessed.append(candidate["github_id"])
                return {"relevance_score": 1.0}

            def verify(store, client, ids, limit):
                reverified.extend(ids)
                return {"status": "success", "checked": len(ids), "verified_ids": list(ids)}

            with patch("tinkertom.ecosystem_scheduler.discover_public_repositories",
                       return_value={"status": "success", "ids": [30, 5, 17]}), \
                 patch("tinkertom.ecosystem_scheduler.reverify_public_repositories", side_effect=verify), \
                 patch("tinkertom.ecosystem_scheduler.collect_candidate_evidence", side_effect=collect), \
                 patch("tinkertom.ecosystem_scheduler.deterministic_match", side_effect=match):
                result = run_radar_cycle(store, config=self._config(max_github_candidates=3,
                    max_reverification=3, max_evidence=3, max_assessments=3), owner="ordered",
                    clock="2026-01-01T00:00:00Z", github_client=SearchClient())
            self.assertEqual(reverified, [30, 5, 17])
            self.assertEqual(evidenced, [30, 5, 17])
            self.assertEqual(assessed, [30, 5, 17])
            self.assertEqual((result["evidence"], result["assessments"]), (3, 3))

    def test_global_github_query_budget_spans_projects_and_charges_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); first = root / "first"; second = root / "second"; first.mkdir(); second.mkdir()
            store = RadarStore(root / "state"); store.add_project(first); store.add_project(second)
            calls = []
            def discovery(*args, **kwargs):
                calls.append(kwargs["query_limit"])
                return {"status": "partial", "queries": ["q1", "q2"] if len(calls) == 1 else ["q3"], "ids": []}
            with patch("tinkertom.ecosystem_scheduler.discover_public_repositories", side_effect=discovery):
                result = run_radar_cycle(store, config=self._config(max_github_candidates=10, max_github_queries=2),
                                         owner="query-budget", clock="2026-01-01T00:00:00Z", github_client=SearchClient())
            self.assertEqual(calls, [2]); self.assertEqual(result["github_queries"], 2)

    def test_default_github_query_budget_is_bounded_per_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); first = root / "first"; second = root / "second"; first.mkdir(); second.mkdir()
            store = RadarStore(root / "state"); store.add_project(first); store.add_project(second)
            calls = []

            def discovery(*args, **kwargs):
                calls.append(kwargs["query_limit"])
                return {"status": "success", "queries": ["q1", "q2", "q3", "q4"], "ids": []}

            config = SchedulerConfig(max_source_leads=0, max_github_candidates=10,
                                     max_evidence=0, max_reverification=0,
                                     max_assessments=0, max_deep_reviews=0)
            with patch("tinkertom.ecosystem_scheduler.discover_public_repositories", side_effect=discovery):
                result = run_radar_cycle(store, config=config, owner="default-query-budget",
                                         clock="2026-01-01T00:00:00Z", github_client=SearchClient())
            self.assertEqual(calls, [4, 4])
            self.assertEqual(result["github_queries"], 8)
            self.assertEqual(result["errors"], [])

    def test_scheduler_evidence_requires_successful_reverification_and_nonempty_repository(self):
        class Client:
            def get_json(self, path, **kwargs):
                github_id = int(path.rsplit("/", 1)[-1])
                if github_id == 2:
                    return {"ok": False, "status": 404, "payload": {}}
                if github_id == 3:
                    return {"ok": False, "status": 503, "payload": {}}
                return {"ok": True, "status": 200, "payload": {"id": 1, "owner": {"login": "owner"},
                    "name": "repo-1", "private": False, "visibility": "public", "size": 1}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root / "project"; project.mkdir(); store = RadarStore(root / "state")
            store.add_project(project)
            store.upsert_candidate(self._candidate(1, evidence_digest=""))
            store.upsert_candidate(self._candidate(2, evidence_digest=""))
            store.upsert_candidate({**self._candidate(3, evidence_digest=""), "size_kb": 0})
            evidenced = []

            def collect(store, client, candidate):
                evidenced.append(candidate["github_id"])
                return {"status": "error"}

            with patch("tinkertom.ecosystem_scheduler.collect_candidate_evidence", side_effect=collect):
                result = run_radar_cycle(store, config=self._config(max_reverification=3,
                    max_evidence=1), owner="eligibility", clock="2026-01-01T00:00:00Z", github_client=Client())
            self.assertEqual(evidenced, [1])
            self.assertEqual(result["evidence"], 1)

    def test_unavailable_candidates_and_review_identity_freshness(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root / "project"; project.mkdir(); store = RadarStore(root / "state")
            pid = store.add_project(project, annotations={"purpose": "tools"})
            store.upsert_candidate(self._candidate(1))
            with store.transaction() as c: c.execute("UPDATE candidates SET public=0 WHERE github_id=1")
            with patch("tinkertom.ecosystem_scheduler.collect_candidate_evidence") as evidence, \
                 patch("tinkertom.ecosystem_scheduler.deterministic_match") as matcher, \
                 patch("tinkertom.ecosystem_scheduler._run_reviewer") as reviewer:
                result = run_radar_cycle(store, config=self._config(max_evidence=1, max_assessments=1, max_deep_reviews=1),
                    owner="unavailable", clock="2026-01-01T00:00:00Z", github_client=SearchClient())
            self.assertEqual((result["evidence"], result["assessments"], result["reviews"]), (0, 0, 0))
            evidence.assert_not_called(); matcher.assert_not_called(); reviewer.assert_not_called()

            store.upsert_candidate(self._candidate(2, evidence_digest="b" * 64))
            manifest = collect_manifest(project, {"purpose": "tools"}, now="2026-01-01T00:00:00Z")
            store.save_manifest(pid, manifest)
            mdigest = semantic_manifest_digest(manifest)
            store.create_review(project_id=pid, github_id=2, manifest_digest=mdigest,
                evidence_digest="b" * 64, assessment_key="deliberately-wrong", status="reviewed")
            calls = []
            with patch("tinkertom.ecosystem_scheduler.deterministic_match", return_value={"relevance_score": 1.0}), \
                 patch("tinkertom.ecosystem_scheduler._run_reviewer", side_effect=lambda *args: calls.append(args[3])) as run_review:
                run_radar_cycle(store, config=self._config(max_assessments=1, max_deep_reviews=1), owner="fresh-1",
                    clock="2026-01-01T00:00:01Z")
                self.assertEqual(calls, [2])
                currency = review_currency_key({"relevance_score": 1.0}, mdigest, "b" * 64,
                    {"ruleset_version": "ecosystem-safety-v1", "report_digest": ""})
                store.create_review(project_id=pid, github_id=2, manifest_digest=mdigest,
                    evidence_digest="b" * 64, assessment_key=currency, status="running")
                run_radar_cycle(store, config=self._config(max_assessments=1, max_deep_reviews=1), owner="fresh-2",
                    clock="2026-01-01T00:00:02Z")
            self.assertEqual(calls, [2]); run_review.assert_called_once()

    def test_async_reviewer_runs_once_inside_running_event_loop(self):
        async def exercise():
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp); project = root / "project"; project.mkdir(); store = RadarStore(root / "state")
                store.add_project(project, annotations={"purpose": "tools"})
                store.upsert_candidate(self._candidate(1))
                calls = []
                async def reviewer(*args): calls.append(args[2])
                with patch("tinkertom.ecosystem_scheduler.deterministic_match", return_value={"relevance_score": 1.0}):
                    run_radar_cycle(store, config=self._config(max_assessments=1, max_deep_reviews=1), reviewer=reviewer,
                        owner="async", clock="2026-01-01T00:00:00Z")
                self.assertEqual(calls, [1])
        asyncio.run(exercise())

    def test_partial_failure_is_bounded_persisted_and_releases_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); project = root / "project"; project.mkdir(); store = RadarStore(root / "state")
            store.add_project(project, annotations={"purpose": "tools"})
            for gid in range(1, 35): store.upsert_candidate(self._candidate(gid, evidence_digest="c" * 64))
            with patch("tinkertom.ecosystem_scheduler.deterministic_match", side_effect=RuntimeError("secret")):
                result = run_radar_cycle(store, config=self._config(max_assessments=40), owner="failing",
                    clock="2026-01-01T00:00:00Z")
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["errors_total"], 34)
            self.assertEqual(len(result["errors"]), 32)
            self.assertEqual(result["errors_truncated"], 2)
            self.assertEqual({(e["step"], e["code"], e["category"]) for e in result["errors"]},
                             {("assessment", "step_failed", "runtime")})
            self.assertEqual(store.list_scheduler_runs(latest=True)["status"], "partial")
            self.assertTrue(store.acquire_scheduler_lease("new-owner", now="2026-01-01T00:00:01Z"))


if __name__ == "__main__":
    unittest.main()
