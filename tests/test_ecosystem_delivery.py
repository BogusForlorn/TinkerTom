import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tinkertom.ecosystem import RadarStore, collect_manifest, semantic_manifest_digest
from tinkertom.ecosystem_delivery import deliver_advisory, advisory_inbox, MAX_ADVISORY, _write_exclusive, _read_fd, _evidence_digest
from tinkertom.mcp import TOOLS, available_tools, call


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.ws = self.root / "project"; self.ws.mkdir(); self.radar = self.root / "radar"
        self.store = RadarStore(self.radar); self.pid = self.store.add_project(self.ws)
        self.store.save_manifest(self.pid, collect_manifest(self.ws, {}))
        self.store.upsert_candidate({"github_id": 7, "owner": "owner", "name": "repo", "public": True, "private": False, "visibility": "public", "description": "safe"})

    def tearDown(self): self.tmp.cleanup()

    def test_content_is_bounded_and_inconclusive_is_visible(self):
        result = deliver_advisory(self.store, self.pid, 7)
        text = (self.ws / ".tinkertom/advisories" / (result["advisory_id"] + ".md")).read_text()
        self.assertLessEqual(len(text.encode()), MAX_ADVISORY)
        self.assertIn("Status: `missing`", text); self.assertIn("untrusted", text.lower())
        for secret in (str(self.ws), "raw_response_hash", "owner_pid", "cache_key", "RAW_EVIDENCE_SENTINEL"):
            self.assertNotIn(secret, text)
        self.assertIn("Relevance score", text)
        self.assertIn("Recommendation", text)
        self.assertIn("Required checks", text)
        self.assertIn("Scope boundaries", text)

    def test_registered_inbox_without_advisory_directory_is_empty(self):
        self.assertEqual(advisory_inbox(self.store, self.ws, "list"), {"advisories": []})
        with self.assertRaises(ValueError): advisory_inbox(self.store, self.ws, "read", "adv-missing")

    def test_reviewed_content_renders_all_deep_fields_and_disagreement(self):
        md = semantic_manifest_digest(self.store.get_manifest(self.pid))
        self.store.save_assessment(7, md, "", {"relevance_score": .9, "reasons": ["fit"], "likely_benefits": ["gain"], "likely_risks": ["risk"]})
        report = {"summary":"summary", "confidence":"high", "verdict":"watch", "benefits":["b"], "risks":["r"], "required_checks":["c"], "scope_boundaries":["s"]}
        self.store.create_review(project_id=self.pid, github_id=7, manifest_digest=md, evidence_digest="", status="reviewed", verdict="watch", report=json.dumps(report))
        text = (self.ws / deliver_advisory(self.store, self.pid, 7)["path"]).read_text()
        for field in ("Relevance score", "Reasons", "Likely benefits", "Likely risks", "Status", "Verdict", "Confidence", "Summary", "Benefits", "Risks", "Required checks", "Scope boundaries", "Disagreement: `disagree"):
            self.assertIn(field, text)

    def test_review_visibility_is_explicit_for_terminal_states(self):
        md = semantic_manifest_digest(self.store.get_manifest(self.pid))
        for status in ("blocked", "error", "cancelled"):
            self.store.create_review(project_id=self.pid, github_id=7, manifest_digest=md, evidence_digest="", status=status, verdict=None, report="{}")
            text = (self.ws / deliver_advisory(self.store, self.pid, 7)["path"]).read_text()
            self.assertIn(f"Status: `{status}`", text); self.assertIn("Verdict: `inconclusive`", text)

    def test_corrupt_evidence_references_are_omitted_and_redacted(self):
        md = semantic_manifest_digest(self.store.get_manifest(self.pid))
        self.store.save_assessment(7, md, "", {"reasons": ["`/private/local/path` bearer SECRET"]})
        with self.store.transaction() as c:
            c.execute("INSERT INTO evidence(github_id,kind,digest,data,sha256,media,source,evaluated_commit,collected_at) VALUES(?,?,?,?,?,?,?,?,?)", (7, "unknown", "x", b"x", "BAD", "text/plain", "x", "bad", "now"))
        text = (self.ws / deliver_advisory(self.store, self.pid, 7)["path"]).read_text()
        self.assertNotIn("unknown", text); self.assertNotIn("SECRET", text); self.assertNotIn("/private/local/path", text)

    def test_repeat_is_idempotent_and_changed_review_changes_id(self):
        first = deliver_advisory(self.store, self.pid, 7); path = self.ws / first["path"]
        stamp = path.stat().st_mtime_ns; second = deliver_advisory(self.store, self.pid, 7)
        self.assertEqual(first["advisory_id"], second["advisory_id"]); self.assertEqual(stamp, path.stat().st_mtime_ns)
        self.store.create_review(project_id=self.pid, github_id=7, manifest_digest=semantic_manifest_digest(self.store.get_manifest(self.pid)), evidence_digest="", status="blocked", verdict="inconclusive", report="{}")
        self.assertNotEqual(first["advisory_id"], deliver_advisory(self.store, self.pid, 7)["advisory_id"])

    def test_symlink_rejection_and_exclusive_file(self):
        tink = self.ws / ".tinkertom"; (tink / "advisories").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError): deliver_advisory(self.store, self.pid, 7)

    def test_inbox_scopes_and_acknowledges_only_delivery(self):
        result = deliver_advisory(self.store, self.pid, 7); aid = result["advisory_id"]
        listed = advisory_inbox(self.store, self.ws, "list"); self.assertEqual(listed["advisories"][0]["advisory_id"], aid)
        read = advisory_inbox(self.store, self.ws, "read", aid); self.assertIn("warning", read)
        self.assertEqual(advisory_inbox(self.store, self.ws, "acknowledge", aid)["status"], "acknowledged")
        self.assertTrue((self.ws / result["path"]).exists())

    def test_missing_delivered_file_is_not_idempotent_success(self):
        result = deliver_advisory(self.store, self.pid, 7); path = self.ws / result["path"]; path.unlink()
        retry = deliver_advisory(self.store, self.pid, 7)
        self.assertEqual(retry["advisory_id"], result["advisory_id"]); self.assertTrue(path.is_file())

    def test_list_is_store_driven_and_excludes_queued_and_untracked_files(self):
        folder = self.ws / ".tinkertom/advisories"; folder.mkdir(parents=True, exist_ok=True)
        (folder / "untracked.md").write_text("x"); self.store.reserve_delivery("queued", self.pid, 7)
        self.assertEqual(advisory_inbox(self.store, self.ws, "list"), {"advisories": []})

    def test_private_regular_output_and_special_targets_are_preserved(self):
        result = deliver_advisory(self.store, self.pid, 7); path = self.ws / result["path"]
        self.assertTrue(stat.S_ISREG(path.stat().st_mode)); self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.unlink(); path.mkdir()
        with self.store.transaction() as c: c.execute("UPDATE deliveries SET status='error' WHERE advisory_id=?", (result["advisory_id"],))
        with self.assertRaises((FileExistsError, IsADirectoryError, OSError)): deliver_advisory(self.store, self.pid, 7)
        self.assertTrue(path.is_dir())

    def test_security_primitives_fail_closed(self):
        with patch("tinkertom.ecosystem_delivery._OD", None):
            with self.assertRaises(ValueError): deliver_advisory(self.store, self.pid, 7)

    def test_folder_fsync_failure_is_nonfatal_and_does_not_strand(self):
        original = os.fsync
        def fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode): raise OSError("folder")
            return original(fd)
        with patch("tinkertom.ecosystem_delivery.os.fsync", side_effect=fsync):
            result = deliver_advisory(self.store, self.pid, 7)
        self.assertTrue((self.ws / result["path"]).is_file())

    def test_mcp_call_rejects_non_object_before_handover_or_dispatch(self):
        with self.assertRaises(ValueError): call("ecosystem_advisories", None, self.ws)

    def test_mcp_schema_is_separate_and_helpers_do_not_see_inbox(self):
        radar = next(x for x in TOOLS if x["name"] == "ecosystem_radar")
        self.assertNotIn("deliver", radar["inputSchema"]["properties"]["action"]["enum"])
        inbox = next(x for x in TOOLS if x["name"] == "ecosystem_advisories")
        self.assertEqual(inbox["inputSchema"]["properties"]["action"]["enum"], ["list", "read", "acknowledge"])
        with patch.dict(os.environ, {"TINKERTOM_HELPER": "1"}): self.assertNotIn("ecosystem_advisories", {x["name"] for x in available_tools(self.ws)})

    def test_injected_write_failure_is_visible(self):
        with patch("tinkertom.ecosystem_delivery.os.write", side_effect=OSError("injected")):
            with self.assertRaises(OSError): deliver_advisory(self.store, self.pid, 7)
        rows = self.store.list_deliveries(project_id=self.pid); self.assertEqual(rows[0]["status"], "error")
        self.assertEqual(list((self.ws / ".tinkertom/advisories").iterdir()), [])
        with patch("tinkertom.ecosystem_delivery.os.write", wraps=os.write):
            self.assertEqual(deliver_advisory(self.store, self.pid, 7)["status"], "delivered")

    def test_zero_write_is_cleaned_and_preexisting_target_is_preserved(self):
        with patch("tinkertom.ecosystem_delivery.os.write", return_value=0):
            with self.assertRaises(OSError): deliver_advisory(self.store, self.pid, 7)
        self.assertEqual(list((self.ws / ".tinkertom/advisories").iterdir()), [])
        result = deliver_advisory(self.store, self.pid, 7)
        path = self.ws / result["path"]
        original = path.read_bytes()
        with self.store.transaction() as c:
            c.execute("UPDATE deliveries SET status='error' WHERE advisory_id=?", (result["advisory_id"],))
        with self.assertRaises(FileExistsError): deliver_advisory(self.store, self.pid, 7)
        self.assertEqual(path.read_bytes(), original)

    def _evidence(self, commit, kind="readme", data=b"evidence"):
        source = f"https://api.github.com/repos/owner/repo/{kind}?ref={commit}"
        self.store.save_evidence(7, kind=kind, data=data, media="text/plain", source=source, evaluated_commit=commit)

    def _deliver_with_evidence(self):
        rows = self.store.evidence_group(7)
        self.store.update_candidate_evidence_digest(7, _evidence_digest(rows))
        return deliver_advisory(self.store, self.pid, 7)

    def test_current_evidence_group_excludes_stale_commit(self):
        old, current = "1" * 40, "2" * 40
        self._evidence(old, "readme", b"old readme"); self._evidence(old, "license", b"old license")
        self._evidence(current, "readme", b"current readme"); self._evidence(current, "license", b"current license")
        current_rows = self.store.evidence_group(7, current)
        self.store.update_candidate_evidence_digest(7, _evidence_digest(current_rows))
        text = (self.ws / deliver_advisory(self.store, self.pid, 7)["path"]).read_text()
        self.assertIn(current, text); self.assertNotIn(old, text)
        self.assertIn(next(r["sha256"] for r in current_rows), text)
        self.assertNotIn(next(r["sha256"] for r in self.store.evidence_group(7, old)), text)

    def test_manifest_evidence_and_review_each_change_advisory_id(self):
        base = deliver_advisory(self.store, self.pid, 7)["advisory_id"]
        manifest = self.store.get_manifest(self.pid); manifest["annotations"]["purpose"] = "changed purpose"
        self.store.save_manifest(self.pid, manifest)
        manifest_id = deliver_advisory(self.store, self.pid, 7)["advisory_id"]
        self.assertNotEqual(base, manifest_id)
        self._evidence("3" * 40); self.store.update_candidate_evidence_digest(7, _evidence_digest(self.store.evidence_group(7)))
        evidence_id = deliver_advisory(self.store, self.pid, 7)["advisory_id"]
        self.assertNotEqual(manifest_id, evidence_id)
        md = semantic_manifest_digest(self.store.get_manifest(self.pid)); ed = self.store.get_candidate(7)["evidence_digest"]
        self.store.create_review(project_id=self.pid, github_id=7, manifest_digest=md, evidence_digest=ed, status="reviewed", verdict="watch", report="{}")
        self.assertNotEqual(evidence_id, deliver_advisory(self.store, self.pid, 7)["advisory_id"])

    def test_oversize_rejected_before_final_open(self):
        with self.assertRaises(ValueError): _write_exclusive(self.ws, "too-large.md", "x" * (MAX_ADVISORY + 1))
        marker = self.ws / ".tinkertom"
        self.assertTrue(marker.is_dir())
        self.assertFalse((marker / "advisories").exists())
        self.assertFalse((marker / "advisories/too-large.md").exists())

    def test_partial_write_then_error_cleans_and_retry_succeeds(self):
        real = os.write; calls = [0]
        def partial(fd, data):
            calls[0] += 1
            if calls[0] == 1: return real(fd, data[:7])
            raise OSError("partial")
        with patch("tinkertom.ecosystem_delivery.os.write", side_effect=partial), self.assertRaises(OSError): deliver_advisory(self.store, self.pid, 7)
        self.assertEqual(list((self.ws / ".tinkertom/advisories").iterdir()), [])
        self.assertEqual(self.store.list_deliveries(project_id=self.pid)[0]["status"], "error")
        self.assertEqual(deliver_advisory(self.store, self.pid, 7)["status"], "delivered")

    def test_database_failure_after_create_cleans_owned_file(self):
        with patch.object(self.store, "complete_delivery", side_effect=RuntimeError("db")), self.assertRaises(RuntimeError): deliver_advisory(self.store, self.pid, 7)
        self.assertEqual(list((self.ws / ".tinkertom/advisories").iterdir()), [])
        self.assertEqual(deliver_advisory(self.store, self.pid, 7)["status"], "delivered")

    def test_acknowledged_missing_file_is_not_recreated(self):
        result = deliver_advisory(self.store, self.pid, 7); path = self.ws / result["path"]
        advisory_inbox(self.store, self.ws, "acknowledge", result["advisory_id"]); path.unlink()
        with self.assertRaises(ValueError): deliver_advisory(self.store, self.pid, 7)
        self.assertFalse(path.exists()); self.assertEqual(self.store.get_delivery(result["advisory_id"])["status"], "acknowledged")

    def test_final_symlink_and_broken_symlink_are_preserved(self):
        existing = self.root / "outside"
        existing.write_bytes(b"external sentinel")
        for external in (existing, self.root / "missing"):
            result = deliver_advisory(self.store, self.pid, 7); path = self.ws / result["path"]; path.unlink();
            with self.store.transaction() as c: c.execute("UPDATE deliveries SET status='error' WHERE advisory_id=?", (result["advisory_id"],))
            path.symlink_to(external)
            before = external.read_bytes() if external.exists() else None
            with self.assertRaises((FileExistsError, OSError, ValueError)): deliver_advisory(self.store, self.pid, 7)
            self.assertTrue(path.is_symlink()); self.assertEqual(path.resolve(strict=False), external.resolve(strict=False))
            if before is not None: self.assertEqual(external.read_bytes(), before)
            path.unlink()

    def test_component_symlink_broken_symlink_and_non_directory_rejected(self):
        for component_name in (".tinkertom", ".tinkertom/advisories"):
            for kind in ("existing symlink", "broken symlink", "non-directory"):
                with tempfile.TemporaryDirectory() as temp:
                    root = Path(temp); workspace = root / "project"; workspace.mkdir()
                    project_id = self.store.add_project(workspace); self.store.save_manifest(project_id, collect_manifest(workspace, {}))
                    if component_name == ".tinkertom":
                        shutil.rmtree(workspace / ".tinkertom")
                    component = workspace / component_name; component.parent.mkdir(parents=True, exist_ok=True)
                    if kind == "existing symlink":
                        target = root / "external"; target.mkdir()
                        component.symlink_to(target, target_is_directory=True)
                    elif kind == "broken symlink":
                        component.symlink_to(root / "no-target", target_is_directory=True)
                    else:
                        component.write_text("file")
                    with self.assertRaises((ValueError, OSError)): deliver_advisory(self.store, project_id, 7)

    def test_bounded_multichunk_read_invalid_utf8_and_oversize(self):
        folder = self.ws / ".tinkertom/advisories"; folder.mkdir(parents=True)
        p = folder / "private.md"; p.write_bytes(b"a" * (16 * 1024 + 1)); os.chmod(p, 0o600)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY); self.assertEqual(len(_read_fd(fd, "private.md")), 16 * 1024 + 1); os.close(fd)
        p.write_bytes(b"\xff");
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        with self.assertRaises(UnicodeDecodeError): _read_fd(fd, "private.md")
        os.close(fd); p.write_bytes(b"x" * (MAX_ADVISORY + 1)); fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        with self.assertRaises(ValueError): _read_fd(fd, "private.md")
        os.close(fd)

    def test_malformed_actions_ids_traversal_unknown_and_cross_project_isolation(self):
        with self.assertRaises(ValueError): advisory_inbox(self.store, self.ws, "unknown")
        for aid in (None, "../x", "bad/id", "unknown"):
            with self.assertRaises(ValueError): advisory_inbox(self.store, self.ws, "read", aid)
        other = self.root / "other"; other.mkdir(); pid2 = self.store.add_project(other); self.store.save_manifest(pid2, collect_manifest(other, {}))
        (other / ".tinkertom/advisories").mkdir(parents=True, mode=0o700)
        (other / ".tinkertom").chmod(0o700); (other / ".tinkertom/advisories").chmod(0o700)
        result = deliver_advisory(self.store, self.pid, 7)
        self.assertEqual(self.store.get_delivery(result["advisory_id"])["project_id"], self.pid)
        with self.assertRaises(ValueError): advisory_inbox(self.store, other, "read", result["advisory_id"])
        with self.assertRaises(ValueError): advisory_inbox(self.store, other, "acknowledge", result["advisory_id"])

    def test_direct_mcp_list_read_ack_with_temp_radar_home_and_strict_args(self):
        result = deliver_advisory(self.store, self.pid, 7)
        with patch.dict(os.environ, {"TINKERTOM_RADAR_HOME": str(self.radar)}):
            listed, err = call("ecosystem_advisories", {"action":"list"}, self.ws); self.assertFalse(err); self.assertEqual(json.loads(listed)["advisories"][0]["advisory_id"], result["advisory_id"])
            read, _ = call("ecosystem_advisories", {"action":"read", "advisory_id":result["advisory_id"]}, self.ws); self.assertIn("advisory", json.loads(read))
            ack, _ = call("ecosystem_advisories", {"action":"acknowledge", "advisory_id":result["advisory_id"]}, self.ws); self.assertEqual(json.loads(ack)["status"], "acknowledged")
            for args in ({"action":"list", "advisory_id":"x"}, {"action":"read"}, {"action":"wat"}):
                with self.assertRaises(ValueError): call("ecosystem_advisories", args, self.ws)

    def test_no_agent_subprocess_or_integration_side_effects(self):
        with patch("tinkertom.agents.agent_call") as agent, patch("subprocess.run") as run, patch("subprocess.Popen") as popen:
            deliver_advisory(self.store, self.pid, 7)
        agent.assert_not_called(); run.assert_not_called(); popen.assert_not_called()
        radar = next(x for x in TOOLS if x["name"] == "ecosystem_radar")
        for action in ("deliver", "install", "integrate", "apply", "merge"):
            self.assertNotIn(action, radar["inputSchema"]["properties"]["action"]["enum"])
        self.assertEqual([d["action"] for d in self.store.list_decisions()], ["send_to_project"])

    def test_all_review_statuses_and_verdicts_visible(self):
        md = semantic_manifest_digest(self.store.get_manifest(self.pid)); statuses = ("pending", "running", "reviewed", "blocked", "cancelled", "abandoned", "error")
        texts = [(self.ws / deliver_advisory(self.store, self.pid, 7)["path"]).read_text()]
        for i, status in enumerate(statuses):
            verdict = ("recommended", "trial", "watch", "not_recommended", "inconclusive")[i % 5]
            self.store.create_review(project_id=self.pid, github_id=7, manifest_digest=md, evidence_digest="", status=status, verdict=verdict, report=json.dumps({"verdict":verdict}))
            texts.append((self.ws / deliver_advisory(self.store, self.pid, 7)["path"]).read_text())
        combined = "\n".join(texts)
        for value in statuses + ("recommended", "trial", "watch", "not_recommended", "inconclusive"): self.assertIn(value, combined)
        self.assertIn("Status: `missing`", combined); self.assertIn("Verdict: `inconclusive`", combined)

    def test_reservation_identity_collision_and_narrow_transitions(self):
        self.store.reserve_delivery("collision", self.pid, 7)
        with self.assertRaises(ValueError): self.store.reserve_delivery("collision", "other", 8)
        with self.assertRaises(ValueError): self.store.update_delivery("collision", "acknowledged")
        self.store.update_delivery("collision", "error")
        with self.assertRaises(ValueError): self.store.update_delivery("collision", "acknowledged")
        deliver_advisory(self.store, self.pid, 7); deliver_advisory(self.store, self.pid, 7)
        self.assertEqual(len(self.store.list_decisions()), 1)

    def test_mode_enforcement_failure_cleans_created_file_and_descriptor_paths(self):
        (self.ws / ".tinkertom/advisories").mkdir(parents=True)
        real = os.fchmod; calls = [0]
        def fail(fd, mode):
            calls[0] += 1
            if mode == 0o600: raise OSError("mode")
            return real(fd, mode)
        with patch("tinkertom.ecosystem_delivery.os.fchmod", side_effect=fail), self.assertRaises(OSError): deliver_advisory(self.store, self.pid, 7)
        self.assertEqual(list((self.ws / ".tinkertom/advisories").iterdir()), [])

    def test_canonical_url_and_standalone_credentials_are_sanitized(self):
        md = semantic_manifest_digest(self.store.get_manifest(self.pid)); github_pat = "github_pat_" + "a" * 40; ghp = "ghp_" + "b" * 36
        self.store.save_assessment(7, md, "", {"reasons": [f"https://github.com/owner/repo {github_pat} {ghp} AKIA1234567890ABCDEF bearer SECRET key=VALUE /Users/alice/x /home/alice/y `tick`"]})
        text = (self.ws / deliver_advisory(self.store, self.pid, 7)["path"]).read_text()
        self.assertIn("https://github.com/owner/repo", text)
        for secret in (github_pat, ghp, "AKIA", "bearer SECRET", "key=VALUE", "/Users/alice", "/home/alice", "`tick`"): self.assertNotIn(secret, text)


if __name__ == "__main__": unittest.main()
