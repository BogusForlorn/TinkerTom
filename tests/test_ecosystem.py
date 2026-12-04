import json
import errno
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from tinkertom.ecosystem import (RadarStore, assessment_cache_key,
    build_sbom, collect_manifest, deterministic_match, radar_home,
    semantic_manifest_digest, _safe_text, _valid_description,
    _valid_version_constraint, _instruction_path_allowed)


class EcosystemTests(unittest.TestCase):
    def test_text_description_and_version_input_bounds(self):
        for value in ("MCP server: pentest tools",):
            self.assertTrue(_valid_description(value))
        for value in ("https://example.test/tools", "token=secret"):
            self.assertFalse(_valid_description(value))
        for value in ("\u0085", "\u202e", "\u2066", "\u200b", "\ufeff"):
            self.assertIsNone(_safe_text("safe" + value))
            self.assertFalse(_valid_description("safe" + value))
        self.assertEqual(
            [True, True, True, True],
            [_valid_version_constraint(value) for value in ("*", "==2.*", "!=1.5.*", "2.3.0+cu121")],
        )
        self.assertFalse(_valid_version_constraint("https://example.test"))
        self.assertEqual(
            [True, True, True, True],
            [_valid_version_constraint(value) for value in ("1.0rc1", ">=2.0a1", "1.0.dev0", "1.0.post1")],
        )
        self.assertEqual(
            [False, False, False],
            [_valid_version_constraint(value) for value in ("https://example.test/x", "../1.0", ">=>>2.0")],
        )

    def test_instruction_surface_allowlist(self):
        allowed = ("AGENTS.override.md", ".codex/rules.md", ".continue/config.yaml",
                   ".aider.conf.yml", ".goosehints", ".goose/config", "opencode.json",
                   ".opencode/config.json", "CONVENTIONS.md")
        self.assertTrue(all(_instruction_path_allowed(path) for path in allowed))
        self.assertFalse(_instruction_path_allowed("README.md"))

    def _manifest(self, constraint="1.2.3"):
        return {"generated_at": "2024-01-01T00:00:00Z", "project": {"name": "demo"},
                "annotations": {}, "detected": {"dependencies": [
                    {"name": "requests", "ecosystem": "python", "constraint": constraint}],
                    "files": {}, "skills": []}, "sources": [], "warnings": []}

    def test_deterministic_sbom_and_changed_only_snapshots(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t) / "state"); project = Path(t) / "project"; project.mkdir()
            pid = store.add_project(project)
            first = self._manifest(); second = json.loads(json.dumps(first))
            store.save_manifest(pid, first); digest = store.list_snapshots(pid)[0]["sbom_digest"]
            store.save_manifest(pid, second)
            self.assertEqual(len(store.list_snapshots(pid)), 1)
            self.assertEqual(store.list_snapshots(pid)[0]["sbom_digest"], digest)
            changed = self._manifest("2.0.0"); store.save_manifest(pid, changed)
            self.assertEqual(len(store.list_snapshots(pid)), 2)
            self.assertNotEqual(store.list_snapshots(pid)[0]["sbom_digest"], digest)

    def test_sbom_exact_unresolved_and_purl_encoding(self):
        manifest = self._manifest()
        manifest["detected"]["dependencies"] = [
            {"name": "requests", "ecosystem": "python", "constraint": "3"},
            {"name": "dotted", "ecosystem": "python", "constraint": "1.2.3"},
            {"name": "range", "ecosystem": "python", "constraint": ">=1,<2"},
            {"name": "workspace", "ecosystem": "javascript", "constraint": "workspace:*"},
            {"name": "@scope/pkg", "ecosystem": "javascript", "constraint": "1.2.3"},
        ]
        sbom = build_sbom(manifest); components = sbom["components"]
        scoped = next(c for c in components if c["name"] == "@scope/pkg")
        self.assertEqual(scoped["purl"], "pkg:npm/%40scope/pkg@1.2.3")
        self.assertEqual(next(c for c in components if c["name"] == "requests")["version"], "3")
        unresolved = {c["name"] for c in components if any(p.get("name") == "tinkertom:resolved" and p.get("value") == "false" for p in c["properties"])}
        self.assertEqual(unresolved, {"range", "workspace"})
        for component in components:
            self.assertNotIn("version", component) if component["name"] in unresolved else None
            for prop in component["properties"]: self.assertIsInstance(prop["value"], str)
        self.assertEqual(json.dumps(sbom, sort_keys=True, separators=(",", ":")), json.dumps(build_sbom(json.loads(json.dumps(manifest))), sort_keys=True, separators=(",", ":")))

    def test_snapshot_retention_64(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t) / "state"); project = Path(t) / "project"; project.mkdir(); pid = store.add_project(project)
            for n in range(65): store.save_manifest(pid, self._manifest(f"{n}.0.0"))
            snapshots = store.list_snapshots(pid)
            self.assertEqual(len(snapshots), 64); self.assertEqual(snapshots[0]["manifest"]["detected"]["dependencies"][0]["constraint"], "64.0.0")

    def test_project_move_preserves_identity_and_history(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); old = root / "old"; old.mkdir(); store = RadarStore(root / "state"); pid = store.add_project(old)
            store.save_manifest(pid, self._manifest()); store.create_review(project_id=pid, github_id=None, manifest_digest="m", evidence_digest="e", status="reviewed", report="{}")
            new = root / "new"; old.rename(new)
            self.assertEqual(store.add_project(new), pid); self.assertEqual(store.list_snapshots(pid)[0]["project_id"], pid)
            self.assertEqual(store.list_reviews(reconcile=False)[0]["project_id"], pid)

    def test_invalid_and_symlink_project_markers_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); store = RadarStore(root / "state")
            bad = root / "bad"; bad.mkdir(); (bad / ".tinkertom").mkdir(); (bad / ".tinkertom/.project-id").write_text("not-a-project-id")
            with self.assertRaises(ValueError): store.add_project(bad)
            marker_link = root / "marker-link"; marker_link.mkdir(); (marker_link / ".tinkertom").mkdir()
            marker_target = root / "marker-target"; marker_target.write_text("a" * 64)
            (marker_link / ".tinkertom/.project-id").symlink_to(marker_target)
            with self.assertRaises(ValueError): store.add_project(marker_link)
            linked = root / "linked"; target = root / "target"; target.mkdir(); linked.symlink_to(target, target_is_directory=True)
            with self.assertRaises(ValueError): store.add_project(linked)

    def test_schema_v2_and_v3_migrations_preserve_rows(self):
        for version in (2, 3):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as t:
                root = Path(t); root.mkdir(exist_ok=True)
                db = root / "radar.sqlite3"; c = sqlite3.connect(db)
                c.executescript("""
                    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    INSERT INTO meta VALUES('schema_version', '2');
                    CREATE TABLE projects(id TEXT PRIMARY KEY,name TEXT,host_path TEXT UNIQUE,created_at TEXT,updated_at TEXT);
                    CREATE TABLE candidates(github_id INTEGER PRIMARY KEY,owner TEXT,name TEXT,canonical_url TEXT,public INTEGER,stable_metadata TEXT,evidence_digest TEXT,state TEXT,created_at TEXT,updated_at TEXT);
                    CREATE TABLE assessments(github_id INTEGER,manifest_digest TEXT,evidence_digest TEXT,matcher_version TEXT,data TEXT);
                    CREATE TABLE reviews(id INTEGER PRIMARY KEY,project_id TEXT,github_id INTEGER,manifest_digest TEXT,evidence_digest TEXT,status TEXT,created_at TEXT);
                    CREATE TABLE deliveries(id INTEGER PRIMARY KEY,advisory_id TEXT UNIQUE,project_id TEXT,github_id INTEGER,status TEXT,created_at TEXT);
                    CREATE TABLE safety_reports(candidate_id INTEGER,evidence_digest TEXT,ruleset_version TEXT,report TEXT,created_at TEXT);
                """)
                c.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(version),))
                c.execute("INSERT INTO projects VALUES(?,?,?,?,?)", ("a" * 64, "legacy", str(root / "legacy"), "now", "now"))
                c.execute("INSERT INTO candidates VALUES(1,'o','n','https://github.com/o/n',1,'{}','', 'new','now','now')")
                c.execute("INSERT INTO assessments VALUES(1,'m','e','1','{}')")
                c.execute("INSERT INTO reviews(project_id,github_id,manifest_digest,evidence_digest,status,created_at) VALUES(?,?,?,?,?,?)", ("a" * 64, 1, "m", "e", "reviewed", "now"))
                c.execute("INSERT INTO deliveries(advisory_id,project_id,github_id,status,created_at) VALUES(?,?,?,?,?)", ("adv", "a" * 64, 1, "queued", "now"))
                c.execute("INSERT INTO safety_reports(candidate_id,evidence_digest,ruleset_version,report,created_at) VALUES(?,?,?,?,?)", (1, "e", "1", "{}", "now")); c.commit(); c.close()
                manifest = self._manifest()
                manifest_value = json.dumps({"digest": semantic_manifest_digest(manifest), "manifest": manifest})
                c = sqlite3.connect(db); c.execute("INSERT INTO meta VALUES(?,?)", ("manifest:" + "a" * 64, manifest_value)); c.commit(); c.close()
                store = RadarStore(root)
                with store._connect() as migrated:
                    self.assertEqual(migrated.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "7")
                    self.assertEqual(migrated.execute("SELECT COUNT(*) FROM leads").fetchone()[0], 0)
                    self.assertEqual(json.loads(migrated.execute("SELECT value FROM meta WHERE key=?", ("manifest:" + "a" * 64,)).fetchone()[0])["manifest"], manifest)
                    self.assertEqual(migrated.execute("SELECT COUNT(*) FROM assessments").fetchone()[0], 1)
                    self.assertEqual(migrated.execute("SELECT COUNT(*) FROM safety_reports").fetchone()[0], 1)
                    self.assertEqual(tuple(row[1] for row in sorted(migrated.execute("PRAGMA table_info(assessments)"), key=lambda row: row[5]) if row[5]),
                                     ("github_id", "manifest_digest", "evidence_digest", "matcher_version"))
                    self.assertEqual(tuple(row[1] for row in sorted(migrated.execute("PRAGMA table_info(safety_reports)"), key=lambda row: row[5]) if row[5]),
                                     ("candidate_id", "evidence_digest", "ruleset_version"))
                store.save_assessment(1, "m", "e", {"latest": True})
                with store._connect() as migrated:
                    self.assertEqual(migrated.execute("SELECT COUNT(*) FROM assessments").fetchone()[0], 2)
                    self.assertEqual(json.loads(migrated.execute("SELECT data FROM assessments WHERE matcher_version='3'").fetchone()[0])["latest"], True)
                self.assertEqual(len(store.list_projects()), 1); self.assertEqual(len(store.list_reviews(reconcile=False)), 1); self.assertEqual(len(store.list_deliveries()), 1)

    def test_schema_v6_to_v7_preserves_data_and_adds_scheduler_state(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); project = root / "project"; project.mkdir(); store = RadarStore(root / "state")
            pid = store.add_project(project, annotations={"interests": ["python"]})
            store.upsert_candidate({"github_id": 77, "owner": "owner", "name": "repo",
                                    "canonical_url": "https://github.com/owner/repo", "public": True,
                                    "private": False, "visibility": "public"})
            with store.transaction() as c:
                c.execute("DROP TABLE scheduler_leases")
                c.execute("DROP TABLE scheduler_runs")
                c.execute("UPDATE meta SET value='6' WHERE key='schema_version'")
            migrated = RadarStore(root / "state")
            self.assertEqual(len(migrated.list_projects()), 1)
            self.assertEqual(migrated.get_candidate(77)["name"], "repo")
            with migrated._connect() as c:
                self.assertEqual(c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "7")
            self.assertTrue(migrated.acquire_scheduler_lease("owner", now="2026-01-01T00:00:00Z", duration_seconds=30))
            migrated.record_scheduler_run("2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", "success", {"safe": True})
            self.assertEqual(migrated.list_scheduler_runs(latest=True)["status"], "success")
            self.assertTrue(migrated.release_scheduler_lease("owner"))
    def test_home_override_and_platforms(self):
        with tempfile.TemporaryDirectory() as t:
            env = {"TINKERTOM_RADAR_HOME": "~/radar"}
            self.assertEqual(radar_home(env, "linux", t), Path.home() / "radar")
            self.assertEqual(radar_home({"XDG_STATE_HOME": t}, "linux", t), Path(t) / "tinkertom/radar")
            self.assertEqual(radar_home({}, "darwin", t), Path(t) / "Library/Application Support/TinkerTom/radar")
            with patch("tinkertom.ecosystem.sys.platform", "darwin"):
                self.assertEqual(radar_home({}, home=t), Path(t) / "Library/Application Support/TinkerTom/radar")

    def test_store_round_trip_and_newer_schema(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / "state"
            s = RadarStore(root)
            p = Path(t) / "project"; p.mkdir()
            pid = s.add_project(p, annotations={"purpose": "test", "secret": "drop"})
            self.assertEqual(s.list_projects()[0]["id"], pid)
            self.assertNotIn("secret", s.list_projects()[0]["annotations"])
            s.upsert_candidate({"github_id": 1, "owner": "o", "name": "n", "canonical_url": "https://evil.example", "public": True, "private": False, "visibility": "public", "stars": 99})
            s.add_observation(1, stars=99)
            self.assertEqual(len(s.list_candidates()), 1)
            c = sqlite3.connect(root / "radar.sqlite3")
            c.execute("UPDATE meta SET value='999' WHERE key='schema_version'"); c.commit(); c.close()
            with self.assertRaises(RuntimeError): RadarStore(root)

    def test_schema_v1_migration_drops_only_derived_assessments(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / "state"
            store = RadarStore(root)
            project = Path(t) / "project"; project.mkdir()
            pid = store.add_project(project)
            store.save_manifest(pid, {"annotations": {"interests": ["python"]}, "detected": {}, "sources": []})
            store.upsert_candidate({"github_id": 11, "owner": "o", "name": "r", "public": True,
                                    "private": False, "visibility": "public"})
            store.add_observation(11, stars=1)
            store.save_evidence(11, kind="readme", data=b"safe", media="text/plain",
                                source="https://api.github.com/repos/o/r/readme?ref=" + "a" * 40, evaluated_commit="a" * 40)
            now = "2020-01-01T00:00:00Z"
            with store.transaction() as c:
                c.execute("DROP TABLE assessments")
                c.execute("CREATE TABLE assessments(manifest_digest TEXT NOT NULL,evidence_digest TEXT NOT NULL,matcher_version TEXT NOT NULL,data TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(manifest_digest,evidence_digest,matcher_version))")
                c.execute("INSERT INTO assessments VALUES(?,?,?,?,?)", ("m", "e", "1", "{}", now))
                c.execute("INSERT INTO reviews(project_id,github_id,manifest_digest,evidence_digest,attempt,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                          (pid, 11, "m", "e", "a", "reviewed", now, now))
                c.execute("INSERT INTO decisions(project_id,github_id,action,created_at) VALUES(?,?,?,?)", (pid, 11, "keep", now))
                c.execute("INSERT INTO deliveries(advisory_id,project_id,github_id,status,created_at) VALUES(?,?,?,?,?)", ("a", pid, 11, "pending", now))
                c.execute("INSERT INTO source_runs(source,started_at,status,data) VALUES(?,?,?,?)", ("github", now, "success", "{}"))
                c.execute("INSERT INTO source_cache(source,data,updated_at) VALUES(?,?,?)", ("github:" + "a" * 64, "{}", now))
                c.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
            migrated = RadarStore(root)
            self.assertIsNotNone(migrated.get_project(pid))
            self.assertEqual(migrated.get_manifest(pid)["annotations"]["interests"], ["python"])
            self.assertEqual(len(migrated.list_candidates()), 1)
            self.assertEqual(len(migrated.list_evidence(11)), 1)
            self.assertEqual(len(migrated.list_reviews()), 1)
            with migrated.transaction() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 1)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 1)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], 1)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM source_cache").fetchone()[0], 1)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM assessments").fetchone()[0], 0)
                columns = {row["name"] for row in c.execute("PRAGMA table_info(assessments)")}
                self.assertIn("github_id", columns)
                self.assertEqual(c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "7")
                self.assertEqual(c.execute("SELECT COUNT(*) FROM leads").fetchone()[0], 0)

            manifest = {"annotations": {"interests": ["python"]}, "detected": {}}
            digest = semantic_manifest_digest(manifest)
            migrated.save_assessment(11, digest, "same", {"score": 1})
            migrated.upsert_candidate({"github_id": 12, "owner": "o", "name": "other", "public": True,
                                       "private": False, "visibility": "public", "evidence_digest": "same"})
            migrated.save_assessment(12, digest, "same", {"score": 2})
            self.assertEqual(migrated.get_assessment(11, digest, "same")["data"]["score"], 1)
            self.assertEqual(migrated.get_assessment(12, digest, "same")["data"]["score"], 2)

    def test_manifest_is_field_limited_and_digest_semantic(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); (root / ".codex/skills/bad").mkdir(parents=True)
            (root / "pyproject.toml").write_text('[project]\nname="demo"\ndependencies=["requests>=2", "evil @ https://user:pass@example/x"]\n')
            (root / "package.json").write_text(json.dumps({"name":"demo", "scripts":{"x":"cat /tmp/SECRET"}, "dependencies":{"safe":"^1"}}))
            (root / ".mcp.json").write_text(json.dumps({"mcpServers":{"x":{"command":"cat SECRET", "env":{"TOKEN":"SECRET"}}}}))
            (root / ".codex/skills/bad/SKILL.md").write_text("PRIVATE PROSE SECRET")
            a = {"purpose":"build", "interests":["python"], "deliberate_exclusions":["bad"], "secret":"drop"}
            m = collect_manifest(root, a, now="2020-01-01T00:00:00Z")
            raw = json.dumps(m)
            for secret in ("SECRET", "user:pass", "cat /tmp/SECRET", "PRIVATE PROSE", "scripts"):
                self.assertNotIn(secret, raw)
            self.assertNotIn(str(root), raw)
            self.assertNotIn("secret", m["annotations"])
            m2 = dict(m); m2["generated_at"] = "2030-01-01T00:00:00Z"
            self.assertEqual(semantic_manifest_digest(m), semantic_manifest_digest(m2))
            m2["sources"] = [{"sha256":"different"}]
            self.assertEqual(semantic_manifest_digest(m), semantic_manifest_digest(m2))
            m2["annotations"] = {"interests":["different"]}
            self.assertNotEqual(semantic_manifest_digest(m), semantic_manifest_digest(m2))

    def test_symlinks_and_matching(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); outside = Path(t).parent / "secret-package.json"
            outside.write_text('{"name":"SECRET"}')
            try: (root / "package.json").symlink_to(outside)
            except OSError: self.skipTest("symlinks unavailable")
            m = collect_manifest(root, {})
            self.assertNotIn("SECRET", json.dumps(m))
            candidate = {"name":"python tools", "description":"python build tools", "license":None}
            result = deterministic_match({"annotations":{"interests":["python"]}, "detected":{}}, candidate)
            self.assertIn("license", result["missing_context"])
            candidate["stars"] = 999999
            self.assertEqual(result["relevance_score"], deterministic_match({"annotations":{"interests":["python"]}, "detected":{}}, candidate)["relevance_score"])
            self.assertEqual(assessment_cache_key("a","b"), "3:a:b")

    def test_ecosystem_specific_parsers_and_config_allowlist(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "pyproject.toml").write_text('[project]\nname="demo"\ndependencies=["requests>=2", "evil @ https://u:p@example/x"]\n[tool.index]\nurl="https://u:p@example/x"\n')
            (root / "package.json").write_text(json.dumps({"name": "demo", "scripts": {"x": "curl SECRET"}, "repository": "https://u:p/x", "publishConfig": {"token": "SECRET"}, "dependencies": {"@scope/name": "workspace:*", "bad": "git+https://x"}}))
            (root / "Cargo.toml").write_text('[package]\nname="demo"\n[dependencies]\nsafe="1.2"\npathdep={path="../x"}\ngitdep={git="https://x"}\n')
            (root / "go.mod").write_text('module example.com/demo\nrequire example.com/safe v1.2.3\nreplace example.com/x => /tmp/private\n')
            (root / "requirements.txt").write_text('--index-url https://u:p@example/x\n-e git+https://x\nlocal @ /tmp/x\nsafe>=1\n')
            (root / "tinkertom.toml").write_text('provider="openai"\nrubber_duck_profile="strict"\nbeads=true\ndelegate_coding=false\nrubber_duck=true\nreview_model="model-a"\nverify="SECRET"\n[executable]\ncommand="cat SECRET"\n')
            manifest = collect_manifest(root, {})
            raw = json.dumps(manifest)
            for secret in ("SECRET", "u:p", "curl", "publishConfig", "pathdep", "gitdep", "/tmp/private"):
                self.assertNotIn(secret, raw)
            names = {(d["ecosystem"], d["name"]) for d in manifest["detected"]["dependencies"]}
            self.assertIn(("javascript", "@scope/name"), names)
            self.assertIn(("go", "example.com/safe"), names)
            self.assertIn(("python", "safe"), names)
            self.assertEqual(manifest["detected"]["files"]["tinkertom.toml"]["provider"], "openai")
            self.assertEqual(manifest["detected"]["files"]["tinkertom.toml"]["review_model"], "model-a")
            self.assertNotIn("verify", manifest["detected"]["files"]["tinkertom.toml"])

    def test_bounded_and_symlinked_inputs_and_digest_rules(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "package.json").write_text("x" * (256 * 1024 + 1))
            (root / ".codex/skills/good").mkdir(parents=True)
            (root / ".codex/skills/good/SKILL.md").write_text("safe prose")
            outside = root.parent / "outside-skill.md"
            outside.write_text("SECRET prose")
            try:
                (root / ".codex/skills/bad").mkdir()
                (root / ".codex/skills/bad/SKILL.md").symlink_to(outside)
            except OSError:
                pass
            manifest = collect_manifest(root, {"interests": ["python"]})
            raw = json.dumps(manifest)
            self.assertNotIn("SECRET", raw)
            self.assertNotIn("package.json", manifest["detected"]["files"])
            changed = dict(manifest)
            changed["generated_at"] = "2099-01-01T00:00:00Z"
            changed["warnings"] = ["volatile source hash"]
            changed["sources"] = [{"sha256": "changed"}]
            self.assertEqual(semantic_manifest_digest(manifest), semantic_manifest_digest(changed))
            changed["annotations"] = {"interests": ["rust"]}
            self.assertNotEqual(semantic_manifest_digest(manifest), semantic_manifest_digest(changed))

    def test_store_public_rows_and_relationships(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t))
            with self.assertRaises(ValueError):
                store.upsert_candidate({"github_id": 4, "name": "private"})
            store.upsert_candidate({"github_id": 4, "owner": "o", "name": "safe", "canonical_url": "https://github.com/o/safe", "public": True, "private": False, "visibility": "public"})
            self.assertIsInstance(store.list_candidates()[0]["stable_metadata"], dict)
            project = Path(t) / "project"; project.mkdir()
            pid = store.add_project(project, annotations={"interests": ["python"]})
            self.assertIsInstance(store.list_projects()[0]["annotations"], dict)
            with self.assertRaises(KeyError):
                store.update_project_annotations("missing", {})
            review = store.create_review(project_id=pid, github_id=4, manifest_digest="m", evidence_digest="e", status="running", owner_pid=999999)
            self.assertEqual(store.list_reviews()[0]["id"], review)
            self.assertEqual(store.list_reviews()[0]["status"], "abandoned")
            self.assertIsNotNone(store.add_decision("accept", project_id=pid, github_id=4))

    def test_matcher_suppression_conflicts_and_popularity_invariance(self):
        manifest = {"annotations": {"interests": ["python"], "ignored_categories": ["crypto"], "supported_platforms": ["linux"]}, "detected": {}}
        candidate = {"name": "crypto tool", "description": "python", "platforms": ["windows"], "license": "MIT", "stars": 1}
        first = deterministic_match(manifest, candidate)
        candidate["stars"] = 999999999
        second = deterministic_match(manifest, candidate)
        self.assertEqual(first, second)
        self.assertTrue(first["suppressed"])
        self.assertIn("platform", first["conflicts"])
        self.assertIn("crypto", first["conflicts"])
        self.assertIn("license", deterministic_match({"annotations": {"deliberate_exclusions": ["mit"]}, "detected": {}}, {"name": "x", "license": "MIT"})["conflicts"])

    def test_dead_review_reconciles(self):
        with tempfile.TemporaryDirectory() as t:
            s = RadarStore(Path(t)); now="2020-01-01T00:00:00Z"
            with s.transaction() as c:
                c.execute("INSERT INTO reviews(manifest_digest,evidence_digest,attempt,status,created_at,updated_at,owner_pid) VALUES(?,?,?,?,?,?,?)", ("m", "e", "a","running",now,now,999999))
            self.assertEqual(s.list_reviews()[0]["status"], "abandoned")

    def test_read_only_review_listing_does_not_reconcile_dead_owner(self):
        with tempfile.TemporaryDirectory() as t:
            s = RadarStore(Path(t)); now = "2020-01-01T00:00:00Z"
            with s.transaction() as c:
                c.execute("INSERT INTO reviews(manifest_digest,evidence_digest,attempt,status,created_at,updated_at,owner_pid,error) VALUES(?,?,?,?,?,?,?,?)",
                          ("m", "e", "a", "running", now, now, 999999, None))
            before = s.get_review(1)
            self.assertEqual(s.list_reviews(reconcile=False)[0], before)
            self.assertEqual(s.get_review(1), before)

    def test_candidate_validation_and_stable_metadata_allowlist(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t))
            base = {"github_id": 9, "owner": "Safe-Owner", "name": "safe_repo", "public": True, "private": False, "visibility": "public"}
            with self.assertRaises(ValueError):
                store.upsert_candidate({**base, "github_id": 0})
            with self.assertRaises(ValueError):
                store.upsert_candidate({**base, "github_id": 1.0})
            with self.assertRaises(ValueError):
                store.upsert_candidate({**base, "github_id": True})
            with self.assertRaises(ValueError):
                store.upsert_candidate({**base, "owner": "bad/owner"})
            with self.assertRaises(ValueError):
                store.upsert_candidate({**base, "private": True})
            store.upsert_candidate({
                **base,
                "canonical_url": "https://evil",
                "description": " useful ",
                "topics": ["Python", "safe-topic", {"token": "drop"}, "https://evil"],
                "languages": ["Python", "C++", "https://evil"],
                "platforms": ["Linux", "<script>", 4],
                "license": "MIT OR <script>",
                "default_branch": "../evil",
                "raw": "SECRET",
                "stars": 999,
                "state": "<script>",
                "evidence_digest": "not-a-digest",
            })
            row = store.list_candidates()[0]
            self.assertEqual(row["canonical_url"], "https://github.com/Safe-Owner/safe_repo")
            self.assertEqual(row["stable_metadata"]["description"], "useful")
            self.assertEqual(row["stable_metadata"]["topics"], ["python", "safe-topic"])
            self.assertEqual(row["stable_metadata"]["languages"], ["Python", "C++"])
            self.assertEqual(row["stable_metadata"]["platforms"], ["Linux"])
            self.assertNotIn("license", row["stable_metadata"])
            self.assertNotIn("default_branch", row["stable_metadata"])
            stable_raw = json.dumps(row["stable_metadata"])
            for unsafe in ("https://evil", "<script>", "token", "../evil"):
                self.assertNotIn(unsafe, stable_raw)
            self.assertNotIn("raw", row["stable_metadata"])
            self.assertNotIn("stars", row["stable_metadata"])
            self.assertEqual(row["state"], "new")
            self.assertEqual(row["evidence_digest"], "")

    def test_candidate_upsert_preserves_digest_and_state_unless_explicitly_updated(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t))
            base = {"github_id": 1, "owner": "o", "name": "r", "public": True,
                    "private": False, "visibility": "public", "state": "reviewing",
                    "evidence_digest": "a" * 64}
            store.upsert_candidate(base)
            store.upsert_candidate({k: v for k, v in base.items() if k not in {"state", "evidence_digest"}})
            row = store.get_candidate(1)
            self.assertEqual(row["state"], "reviewing")
            self.assertEqual(row["evidence_digest"], "a" * 64)
            store.upsert_candidate({**base, "state": "accepted", "evidence_digest": "b" * 64})
            row = store.get_candidate(1)
            self.assertEqual(row["state"], "accepted")
            self.assertEqual(row["evidence_digest"], "b" * 64)

    def test_constraints_go_blocks_and_strict_skill_names(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "pyproject.toml").write_text('[project]\nname="demo"\nrequires-python=">=3.10,<4"\n')
            (root / "Cargo.toml").write_text('[package]\nname="demo"\nrust-version=">=1.70"\n')
            (root / "go.mod").write_text('module example.com/demo\nrequire example.com/one v1.2.3\nrequire (\n example.com/two v2.0.0\n)\n')
            (root / ".codex/skills/good-name").mkdir(parents=True)
            (root / ".codex/skills/good-name/SKILL.md").write_text("safe")
            (root / ".codex/skills/Bad_Name").mkdir()
            (root / ".codex/skills/Bad_Name/SKILL.md").write_text("drop")
            manifest = collect_manifest(root, {})
            self.assertEqual(manifest["detected"]["files"]["pyproject.toml"]["requires-python"], ">=3.10,<4")
            self.assertEqual(manifest["detected"]["files"]["Cargo.toml"]["rust-version"], ">=1.70")
            deps = {(d["name"], d["ecosystem"]) for d in manifest["detected"]["dependencies"]}
            self.assertEqual(deps, {("example.com/one", "go"), ("example.com/two", "go")})
            self.assertEqual([s["name"] for s in manifest["detected"]["skills"]], ["good-name"])
            with self.assertRaises(ValueError):
                collect_manifest(root / "missing", {})
            link = root / "linked-root"
            try:
                link.symlink_to(root, target_is_directory=True)
            except OSError as error:
                if error.errno in {errno.EACCES, errno.EPERM, errno.ENOSYS, errno.EOPNOTSUPP}:
                    self.skipTest(f"symlinks unavailable: {error}")
                raise
            with self.assertRaises(ValueError):
                collect_manifest(link, {})

    def test_digest_capabilities_and_case_insensitive_match(self):
        manifest = {"project": {"name": "demo"}, "annotations": {"supported_platforms": ["Linux"]}, "detected": {"dependencies": [{"name": "Requests", "ecosystem": "python", "constraint": ">=1"}], "skills": [{"name": "skill", "sha256": "a"}], "files": {"tinkertom.toml": {"provider": "openai", "review_model": "model-a", "beads": True}, ".mcp.json": {"servers": [{"name": "build", "transport": "stdio"}]}, "pyproject.toml": {}}}}
        same = json.loads(json.dumps(manifest))
        same["detected"]["dependencies"][0]["constraint"] = "<99"
        self.assertNotEqual(semantic_manifest_digest(manifest), semantic_manifest_digest(same))
        changed = json.loads(json.dumps(manifest)); changed["detected"]["files"][".mcp.json"]["servers"][0]["name"] = "other"
        self.assertNotEqual(semantic_manifest_digest(manifest), semantic_manifest_digest(changed))
        result = deterministic_match({"annotations": {"supported_platforms": ["LINUX"], "interests": ["python"]}, "detected": {}}, {"name": "tool", "description": "Python tool", "platforms": ["linux"], "license": "mit"})
        self.assertNotIn("platform", result["conflicts"])
        self.assertIn("reasons", result)
        self.assertIn("likely_risks", result)

    def test_language_fit_is_advisory_and_bounded(self):
        manifest = {"annotations": {"interests": ["python"]}, "detected": {"files": {"pyproject.toml": {}}, "dependencies": []}}
        mismatch = deterministic_match(manifest, {"language": "Go", "topics": ["python"], "license": "MIT"})
        self.assertEqual(["python"], mismatch["project_languages"])
        self.assertEqual(["go"], mismatch["candidate_languages"])
        self.assertIn("language_integration", mismatch["likely_risks"])
        self.assertTrue(any("candidate languages differ" in reason for reason in mismatch["reasons"]))
        self.assertEqual(["gap"], mismatch["language_flags"])
        self.assertEqual([], mismatch["conflicts"]); self.assertFalse(mismatch["suppressed"]); self.assertGreater(mismatch["relevance_score"], 0)
        self.assertEqual(["compatible"], deterministic_match(manifest, {"language": "Python", "license": "MIT"})["language_flags"])
        self.assertEqual(["go", "python"], deterministic_match(manifest, {"languages": ["Python", "Go"], "license": "MIT"})["candidate_languages"])
        unknown = deterministic_match(manifest, {"license": "MIT"})
        self.assertEqual(["unknown"], unknown["language_flags"]); self.assertNotIn("language_integration", unknown["likely_risks"])
        explicit = {"detected": {"families": ["Go", "not-a-language", 42], "dependencies": []}}
        self.assertEqual(["go"], deterministic_match(explicit, {"language": "Go"})["project_languages"])

    def test_matcher_uses_meaningful_one_character_terms_and_exclusions(self):
        base = {"annotations": {"interests": ["go", "ai", "mcp", "r", "c"],
                                  "ignored_categories": ["application"],
                                  "deliberate_exclusions": ["multi word"]},
                "detected": {"dependencies": []}}
        generic = deterministic_match(base, {"name": "and for application", "description": "tool"})
        self.assertNotIn("and", generic["matched_terms"])
        self.assertNotIn("for", generic["matched_terms"])
        self.assertNotIn("application", generic["matched_terms"])
        shared = deterministic_match(base, {"name": "multi"})
        self.assertFalse(shared["suppressed"])
        self.assertTrue(deterministic_match(base, {"name": "multi word"})["suppressed"])
        self.assertTrue(deterministic_match(base, {"name": "go"})["suppressed"] is False)
        ignored = deterministic_match({**base, "annotations": {**base["annotations"], "ignored_categories": ["go"]}}, {"name": "go"})
        self.assertTrue(ignored["suppressed"])
        gap = deterministic_match({"annotations": {"interests": ["r"]}, "detected": {"families": ["r"]}}, {"name": "compiler", "language": "Go"})
        self.assertFalse(gap["suppressed"])
        self.assertIn("gap", gap["language_flags"])

    def test_manifest_omits_malicious_github_remote_identity(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            completed = type("Completed", (), {"stdout": "https://github.com/good-owner/../../secret"})()
            with patch("tinkertom.ecosystem.subprocess.run", return_value=completed):
                manifest = collect_manifest(root, {})
            self.assertNotIn("repository", manifest["project"])

    def test_observation_trend_is_chronological_and_safe_for_edge_cases(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t)); store.upsert_candidate({"github_id": 1, "owner": "o", "name": "r", "public": True, "private": False, "visibility": "public"})
            self.assertEqual(store.observation_trend(1)["sample_count"], 0)
            store.add_observation(1, observed_at="2025-01-02T00:00:00Z", stars=5, forks=None)
            self.assertEqual(store.observation_trend(1)["sample_count"], 1)
            store.add_observation(1, observed_at="2025-01-01T00:00:00Z", stars=10, forks=3)
            trend = store.observation_trend(1)
            self.assertEqual(trend["latest_stars"], 5); self.assertEqual(trend["deltas_per_day"]["stars"], -5.0)
            store.add_observation(1, observed_at="2025-01-02T00:00:00Z", stars=None, forks=4)
            equal = store.observation_trend(1)
            self.assertIsNone(equal["stars_per_day"]); self.assertEqual(equal["forks_per_day"], 1.0)
            store.upsert_candidate({"github_id": 2, "owner": "o", "name": "equal", "public": True, "private": False, "visibility": "public"})
            store.add_observation(2, observed_at="2025-01-01T00:00:00Z", stars=1, forks=1)
            store.add_observation(2, observed_at="2025-01-01T00:00:00Z", stars=2, forks=2)
            same = store.observation_trend(2)
            self.assertIsNone(same["stars_per_day"]); self.assertIsNone(same["forks_per_day"])


if __name__ == "__main__": unittest.main()
