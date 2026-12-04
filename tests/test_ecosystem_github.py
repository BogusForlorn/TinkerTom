import base64, json, tempfile, unittest
from unittest.mock import patch
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from urllib.error import HTTPError
from tinkertom.ecosystem import EvidenceQuotaExceeded, RadarStore
from tinkertom.ecosystem_github import GitHubClient, SameOriginRedirect, build_query, build_queries, collect_candidate_evidence, discover_public_repositories, normalize_candidate, reverify_public_repositories, _decode_content, _instruction_path, MAX_QUERY, MAX_QUERIES

class Response:
    def __init__(self, value=None, status=200, headers=None, raw=None): self.status=status; self.headers=headers or {}; self.value=value; self.raw=raw
    def read(self, n=-1): return self.raw if self.raw is not None else json.dumps(self.value).encode()
    def close(self): pass

def file_payload(data=b"safe"):
    return {"type":"file","encoding":"base64","size":len(data),"content":base64.b64encode(data).decode()}

class FakeOpener:
    def __init__(self, token=None, not_modified=False, sha="a"*40): self.calls=[]; self.token=token; self.not_modified=not_modified; self.sha=sha
    def __call__(self, request):
        self.calls.append((request.full_url,dict(request.header_items()))); u=request.full_url
        if "/search/" in u:
            if self.not_modified: return Response(status=304,headers={"ETag":"e1","Last-Modified":"yesterday"})
            return Response({"items":[{"id":1,"owner":{"login":"owner"},"name":"repo","private":False,"visibility":"public","default_branch":"main","language":"Python","license":{"spdx_id":"MIT"},"stargazers_count":4,"forks_count":2,"watchers_count":5,"open_issues_count":1,"pushed_at":"2025-01-01T00:00:00Z","unknown":{"token":"no"}}]},headers={"ETag":"e1","Last-Modified":"yesterday"})
        if "/branches/" in u: return Response({"commit":{"sha":self.sha}})
        if "download" in u: raise AssertionError("download_url must not be opened")
        return Response(file_payload())

class GithubTests(unittest.TestCase):
    def test_instruction_surface_allowlist(self):
        allowed = ("AGENTS.override.md", ".codex/rules.md", ".continue/config.yaml",
                   ".aider.conf.yml", ".goosehints", ".goose/config", "opencode.json",
                   ".opencode/config.json", "CONVENTIONS.md")
        self.assertTrue(all(_instruction_path(path) for path in allowed))
        self.assertFalse(_instruction_path("README.md"))

    def test_query_anchors_skip_families_and_dependency_artifacts(self):
        now = "2026-12-02T00:00:00Z"
        self.assertIn("b", build_queries({"detected": {"dependencies": [{"name": "github.com/a/b/v2"}]}}, now=now)[0])
        self.assertIn("babel core", build_queries({"detected": {"dependencies": [{"name": "@babel/core"}]}}, now=now)[0])
        self.assertIn("pytest", build_queries({"detected": {"dependencies": [{"name": "pytest"}]}}, now=now)[0])
        self.assertEqual(build_queries({"detected": {"families": ["python"]}}, now=now), [])
        queries = build_queries({"annotations": {"interests": ["AI"], "purpose": "purpose words"}, "detected": {"dependencies": [{"name": "pytest"}]}}, now=now)
        self.assertTrue(queries[0].startswith("ai ")); self.assertTrue(any(q.startswith("purpose words ") for q in queries))
        self.assertFalse(any(q.startswith("v2 ") or q.startswith("123 ") for q in build_queries({"annotations": {"interests": ["v2", "123", "x"]}}, now=now)))

    def test_query_limit_zero_skips_search_and_bounded_limit_is_reported(self):
        class Client:
            def __init__(self): self.calls = 0
            def search(self, *args, **kwargs): self.calls += 1; return ({"ok": True, "status": 200, "payload": {"items": []}, "health": {"status": 200}}, "")
        with tempfile.TemporaryDirectory() as d:
            client = Client(); store = RadarStore(Path(d)); skipped = discover_public_repositories(store, {"annotations": {"interests": ["python"]}}, client, query_limit=0)
            self.assertEqual(client.calls, 0); self.assertIn("skipped", skipped)
            discovered = discover_public_repositories(store, {"annotations": {"interests": ["python", "rust"]}}, client, query_limit=1)
            self.assertEqual(len(discovered["queries"]), 1); self.assertEqual(client.calls, 1)

    def test_queries_are_bounded_sanitized_and_use_valid_recent_signals(self):
        queries = build_queries({"annotations": {"interests": ["and", "python", "a very long " * 100]}, "detected": {"families": ["OR", "Build", "rust"]}}, now="2026-12-02T00:00:00Z")
        self.assertLessEqual(len(queries), MAX_QUERIES)
        self.assertTrue(all("archived:false" in q for q in queries))
        self.assertTrue(all("pushed:>=2025-12-02" in q for q in queries))
        self.assertTrue(any("python" in q for q in queries))
        self.assertTrue(all(len(q) <= MAX_QUERY and " OR " not in q for q in queries))
        self.assertNotIn(" build ", " ".join(queries).lower())

    def test_many_terms_reserve_a_recent_query(self):
        queries = build_queries({"annotations": {"interests": [f"term{i}" for i in range(12)]}}, now="2026-12-02T00:00:00Z")
        self.assertLessEqual(len(queries), MAX_QUERIES)
        self.assertTrue(all("archived:false" in q for q in queries))
        self.assertTrue(any("term0" in q for q in queries))

    def test_discovery_dedupes_queries_and_reports_bounded_health(self):
        class SearchClient:
            def __init__(self): self.calls = 0
            def search(self, query, **kwargs):
                self.calls += 1
                if self.calls == 2: return ({"ok": False, "status": 503, "health": {"status": 503, "error": "api_error", "authentication": "anonymous"}}, "")
                item = {"id": 1, "owner": {"login": "owner"}, "name": "repo", "private": False, "visibility": "public"}
                return ({"ok": True, "status": 200, "payload": {"items": [item, item]}, "headers": {}, "health": {"status": 200, "authentication": "anonymous"}}, "")
            def get_json(self, path, **kwargs): return {"ok": False, "status": 503, "health": {"status": 503}}
        with tempfile.TemporaryDirectory() as d, patch("tinkertom.ecosystem_github.collect_candidate_evidence", return_value={"status": "success"}):
            out = discover_public_repositories(RadarStore(Path(d)), {"annotations": {"interests": ["python", "rust"]}}, SearchClient(), 1)
        self.assertEqual(out["ids"], [1]); self.assertEqual(out["status"], "partial")
        self.assertEqual(out["source_health"]["aggregate"]["total"], len(out["queries"]))
        self.assertEqual(len(out["candidates"]), 1)

    def test_discovery_drops_candidates_without_persisted_observations_and_sanitizes_health(self):
        class RejectStore(RadarStore):
            def add_observation(self, *args, **kwargs):
                raise ValueError("rejected")
        class SearchClient:
            def search(self, query, **kwargs):
                item = {"id": 1, "owner": {"login": "owner"}, "name": "repo", "private": False, "visibility": "public"}
                health = {"status": 200, "authentication": "anonymous", "rate_limit": {"x-ratelimit-remaining": "1", "token": "secret"}, "nested": {"token": "secret"}}
                return ({"ok": True, "status": 200, "payload": {"items": [item]}, "headers": {}, "health": health}, "")
            def get_json(self, path, **kwargs):
                raise AssertionError("rejected candidate must not reach evidence collection")
        with tempfile.TemporaryDirectory() as d:
            out = discover_public_repositories(RejectStore(Path(d)), {"annotations": {"interests": ["python"]}}, SearchClient(), 1)
        self.assertEqual(out["ids"], [])
        self.assertEqual(out["candidates"], [])
        health = out["source_health"]["queries"][0]
        self.assertNotIn("nested", health)
        self.assertNotIn("token", json.dumps(health))

    def test_reverify_requires_identity_match_and_valid_unique_bounded_ids(self):
        class Client:
            def get_json(self, path, **kwargs):
                return {"ok": True, "status": 200, "payload": {"id": 2, "owner": {"login": "o"}, "name": "renamed", "private": False, "visibility": "public"}}
        with tempfile.TemporaryDirectory() as d:
            store = RadarStore(Path(d)); store.upsert_candidate(normalize_candidate({"id": 1, "owner": {"login": "o"}, "name": "old", "private": False, "visibility": "public"}))
            with self.assertRaises(ValueError): reverify_public_repositories(store, Client(), [1, 1])
            with self.assertRaises(ValueError): reverify_public_repositories(store, Client(), [1], limit=0)
            result = reverify_public_repositories(store, Client(), [1])
            self.assertEqual(result["updated"], 0); self.assertIn("mismatch", result["errors"][0]); self.assertEqual(store.get_candidate(1)["name"], "old")

    def test_reverify_renames_and_handles_not_found_without_erasing_transient_candidate(self):
        class Client:
            def __init__(self, status): self.status = status
            def get_json(self, path, **kwargs):
                if self.status == 200:
                    return {"ok": True, "status": 200, "payload": {"id": 1, "owner": {"login": "o"}, "name": "renamed", "private": False, "visibility": "public"}}
                return {"ok": False, "status": self.status}
        with tempfile.TemporaryDirectory() as d:
            store = RadarStore(Path(d)); store.upsert_candidate(normalize_candidate({"id": 1, "owner": {"login": "o"}, "name": "old", "private": False, "visibility": "public"}))
            self.assertEqual(reverify_public_repositories(store, Client(200), [1])["updated"], 1)
            self.assertEqual(store.get_candidate(1)["name"], "renamed")
            self.assertEqual(reverify_public_repositories(store, Client(404), [1])["unavailable"], 1)
            self.assertFalse(store.get_candidate(1)["public"])
            store.upsert_candidate(normalize_candidate({"id": 1, "owner": {"login": "o"}, "name": "old", "private": False, "visibility": "public"}))
            self.assertEqual(reverify_public_repositories(store, Client(410), [1])["unavailable"], 1)
            transient = reverify_public_repositories(store, Client(503), [1])
            self.assertEqual(transient["updated"], 0); self.assertEqual(store.get_candidate(1)["name"], "old")

    def test_reverify_rename_preserves_evidence_digest_and_state(self):
        class Client:
            def get_json(self, path, **kwargs):
                return {"ok": True, "status": 200, "payload": {"id": 1, "owner": {"login": "new-owner"}, "name": "renamed", "private": False, "visibility": "public", "description": "updated"}}
        with tempfile.TemporaryDirectory() as d:
            store = RadarStore(Path(d))
            store.upsert_candidate({"github_id": 1, "owner": "old-owner", "name": "old", "public": True, "private": False, "visibility": "public", "state": "reviewing", "evidence_digest": "a" * 64})
            self.assertEqual(reverify_public_repositories(store, Client(), [1])["updated"], 1)
            row = store.get_candidate(1)
            self.assertEqual(row["canonical_url"], "https://github.com/new-owner/renamed")
            self.assertEqual(row["state"], "reviewing")
            self.assertEqual(row["evidence_digest"], "a" * 64)

    def test_reverify_verified_ids_keep_input_order(self):
        class Client:
            def get_json(self, path, **kwargs):
                cid = int(path.rsplit("/", 1)[-1])
                return {"ok": True, "status": 200, "payload": {"id": cid, "owner": {"login": "o"}, "name": f"r{cid}", "private": False, "visibility": "public"}}
        with tempfile.TemporaryDirectory() as d:
            store = RadarStore(Path(d))
            for cid in (1, 2): store.upsert_candidate(normalize_candidate({"id": cid, "owner": {"login": "o"}, "name": f"old{cid}", "private": False, "visibility": "public"}))
            result = reverify_public_repositories(store, Client(), [2, 1])
        self.assertEqual(result["verified_ids"], [2, 1])

    def test_candidate_digest_round_trip_and_unsupported_instructions_are_not_fetched(self):
        class EvidenceClient:
            def __init__(self): self.paths=[]
            def get_json(self, path, **kwargs):
                self.paths.append(path)
                if "/branches/" in path: return {"ok": True, "payload": {"commit": {"sha": "a" * 40}}}
                if "/git/trees/" in path:
                    return {"ok": True, "payload": {"tree": [
                        {"path": "AGENTS.md", "type": "blob", "mode": "100644", "sha": "b" * 40, "size": 4},
                        {"path": ".claude/LINK.md", "type": "blob", "mode": "120000", "sha": "c" * 40, "size": 4},
                        {"path": ".cursor/rules/SUBMODULE.md", "type": "commit", "mode": "160000", "sha": "d" * 40, "size": 4},
                        {"path": ".github/instructions/BIG.md", "type": "blob", "mode": "100644", "sha": "e" * 40, "size": 16 * 1024 + 1},
                        {"path": ".cursor/mcp.json", "type": "blob", "mode": "100644", "sha": "f" * 40, "size": 4},
                        {"path": ".github/prompts/review.md", "type": "blob", "mode": "100644", "sha": "1" * 40, "size": 4},
                        {"path": ".gemini/settings.json", "type": "blob", "mode": "100644", "sha": "2" * 40, "size": 4},
                    ]}}
                if "/readme?" in path or "/license?" in path: return {"ok": True, "payload": file_payload(b"safe")}
                if "/contents/" in path: return {"ok": True, "payload": file_payload(b"safe")}
                return {"ok": False}
        with tempfile.TemporaryDirectory() as d:
            store = RadarStore(Path(d)); candidate = normalize_candidate({"id": 1, "owner": {"login": "o"}, "name": "r", "private": False, "visibility": "public"}); store.upsert_candidate(candidate)
            client = EvidenceClient(); result = collect_candidate_evidence(store, client, candidate)
            digest = result["evidence_digest"]
            self.assertEqual(store.get_safety_report(1, digest, "ecosystem-safety-v1")["evidence_digest"], digest)
            self.assertIn("instruction_symlink", result["safety_report"]["coverage"]["limitations"])
            self.assertIn("instruction_submodule", result["safety_report"]["coverage"]["limitations"])
            self.assertNotIn("/contents/.claude/LINK.md", " ".join(client.paths))
            self.assertNotIn("/contents/.cursor/rules/SUBMODULE.md", " ".join(client.paths))
            self.assertNotIn("/contents/.github/instructions/BIG.md", " ".join(client.paths))
            self.assertIn("/contents/.cursor/mcp.json", " ".join(client.paths))
            self.assertIn("/contents/.github/prompts/review.md", " ".join(client.paths))
            self.assertIn("/contents/.gemini/settings.json", " ".join(client.paths))
            self.assertGreaterEqual(len([path for path in client.paths if "/contents/" in path]), 3)

    def test_branch_http_403_and_429_are_rate_limited_and_5xx_is_network(self):
        candidate = normalize_candidate({"id": 9, "owner": {"login": "o"}, "name": "r", "private": False, "visibility": "public"})
        for status in (403, 429, 503):
            class Client:
                def get_json(self, path, **kwargs): return {"ok": False, "status": status}
            with tempfile.TemporaryDirectory() as d:
                result = collect_candidate_evidence(RadarStore(Path(d)), Client(), candidate)
            self.assertEqual(result["reason_codes"], ["rate_limited" if status in (403, 429) else "network"])

    def test_branch_http_exceptions_are_bounded_and_do_not_leak(self):
        candidate = normalize_candidate({"id": 10, "owner": {"login": "o"}, "name": "r", "private": False, "visibility": "public"})
        for status, message in ((403, "https://secret/403 token"), (429, "https://secret/429 token")):
            errors = []
            class Client:
                def get_json(self, path, **kwargs):
                    error = HTTPError(path, status, message, {}, None)
                    errors.append(error)
                    raise error
            try:
                with tempfile.TemporaryDirectory() as d:
                    result = collect_candidate_evidence(RadarStore(Path(d)), Client(), candidate)
            finally:
                for error in errors:
                    error.close()
            self.assertEqual(result["reason_codes"], ["rate_limited"])
            self.assertNotIn(message, json.dumps(result))

    def test_no_current_commit_evidence_produces_empty_digest_without_report(self):
        candidate = normalize_candidate({"id": 11, "owner": {"login": "o"}, "name": "r", "private": False, "visibility": "public"})
        class Client:
            def get_json(self, path, **kwargs):
                if "/branches/" in path: return {"ok": True, "payload": {"commit": {"sha": "a" * 40}}}
                return {"ok": False, "status": 404}
        with tempfile.TemporaryDirectory() as d:
            store = RadarStore(Path(d)); store.upsert_candidate(candidate)
            result = collect_candidate_evidence(store, Client(), candidate)
            self.assertEqual(result["evidence_digest"], "")
            self.assertFalse(result["evidence_digest_updated"])
            self.assertIsNone(store.get_safety_report(11))

    def test_tree_fetch_exception_is_contained_with_bounded_unique_reason(self):
        candidate = normalize_candidate({"id": 12, "owner": {"login": "o"}, "name": "r", "private": False, "visibility": "public"})
        class Client:
            def get_json(self, path, **kwargs):
                if "/branches/" in path: return {"ok": True, "payload": {"commit": {"sha": "a" * 40}}}
                if "/readme?" in path: raise RuntimeError("readme https://secret")
                if "/license?" in path: return {"ok": True, "payload": file_payload()}
                if "/git/trees/" in path: raise RuntimeError("tree https://secret")
                return {"ok": False, "status": 404}
        with tempfile.TemporaryDirectory() as d:
            store = RadarStore(Path(d)); store.upsert_candidate(candidate)
            result = collect_candidate_evidence(store, Client(), candidate)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["reason_codes"], list(dict.fromkeys(result["reason_codes"])))
        self.assertIn("tree_request_failed", result["reason_codes"])
        self.assertLessEqual(len(result["reason_codes"]), 16)
        self.assertNotIn("https://secret", json.dumps(result))

    def test_allowlisted_instruction_fetch_exception_is_contained_and_bounded(self):
        candidate = normalize_candidate({"id": 13, "owner": {"login": "o"}, "name": "r", "private": False, "visibility": "public"})
        instruction_url = "https://secret.example/instruction?token=abc"
        instruction_message = "instruction fetch failed " + instruction_url

        class Client:
            def get_json(self, path, **kwargs):
                if "/branches/" in path: return {"ok": True, "payload": {"commit": {"sha": "a" * 40}}}
                if "/readme?" in path or "/license?" in path: return {"ok": True, "payload": file_payload()}
                if "/git/trees/" in path:
                    return {"ok": True, "payload": {"tree": [
                        {"path": "AGENTS.md", "type": "blob", "mode": "100644", "sha": "b" * 40, "size": 4},
                    ]}}
                if "/contents/AGENTS.md?" in path: raise RuntimeError(instruction_message)
                return {"ok": False, "status": 404}

        with tempfile.TemporaryDirectory() as d:
            store = RadarStore(Path(d)); store.upsert_candidate(candidate)
            result = collect_candidate_evidence(store, Client(), candidate)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["reason_codes"], ["instruction_blob_unusable"])
        self.assertEqual(result["reason_codes"], list(dict.fromkeys(result["reason_codes"])))
        self.assertLessEqual(len(result["reason_codes"]), 16)
        limitations = result["safety_report"]["coverage"]["limitations"]
        self.assertIn("instruction_blob_unusable", limitations)
        self.assertEqual(limitations, list(dict.fromkeys(limitations)))
        self.assertLessEqual(len(limitations), 24)
        serialized = json.dumps(result)
        self.assertNotIn(instruction_url, serialized)
        self.assertNotIn(instruction_message, serialized)

    def test_query_and_deterministic_search_endpoint(self):
        q=build_query({"annotations":{"purpose":"bounded purpose words","interests":["python"]}})
        self.assertTrue(q); self.assertLessEqual(len(q),180)
        op=FakeOpener(); GitHubClient(opener=op,environment={}).search(q,per_page=100)
        p=urlsplit(op.calls[0][0]); qs=parse_qs(p.query); self.assertNotIn("sort",qs); self.assertNotIn("order",qs); self.assertEqual(qs["per_page"],["30"]); self.assertIn("Accept",op.calls[0][1])

    def test_zero_usable_terms_skips_network(self):
        class NoNetwork:
            def search(self, *args, **kwargs): raise AssertionError("network should be skipped")
        with tempfile.TemporaryDirectory() as d:
            out = discover_public_repositories(RadarStore(Path(d)), {"annotations": {"interests": ["OR NOT ::: ---"]}}, NoNetwork(), 1)
        self.assertEqual(out["status"], "success"); self.assertEqual(out["queries"], []); self.assertIn("skipped", out)

    def test_multiword_terms_are_bounded_and_hostile_text_is_sanitized(self):
        queries = build_queries({"annotations": {"interests": ["machine learning tools", "-evil OR NOT repo:bad"]}, "detected": {"families": ["data science"]}}, now="2026-12-02T00:00:00Z")
        self.assertIn("machine learning tools", queries[0])
        self.assertTrue(all(" OR " not in q and "NOT" not in q and "repo:" not in q and " -" not in q for q in queries))
        self.assertTrue(all(len(q.split(" pushed:")[0].split()) <= 5 for q in queries))

    def test_round_robin_preserves_relevance_and_dedupes(self):
        class SearchClient:
            def __init__(self): self.n = 0
            def search(self, query, **kwargs):
                self.n += 1
                base = 10 * self.n
                def item(cid): return {"id": cid, "owner": {"login": "o"}, "name": f"r{cid}", "private": False, "visibility": "public"}
                return ({"ok": True, "status": 200, "payload": {"items": [item(base), item(99)]}, "headers": {}, "health": {"status": 200}}, "")
            def get_json(self, *args, **kwargs): return {"ok": False, "status": 503}
        with tempfile.TemporaryDirectory() as d:
            out = discover_public_repositories(RadarStore(Path(d)), {"annotations": {"interests": ["python", "rust"]}}, SearchClient(), 4, evidence_limit=0)
        self.assertEqual(out["ids"], [10, 20, 99])

    def test_size_and_non_main_branch_round_trip(self):
        class BranchClient:
            def __init__(self): self.paths = []
            def get_json(self, path, **kwargs):
                self.paths.append(path)
                if "/branches/" in path: return {"ok": True, "payload": {"commit": {"sha": "a" * 40}}}
                if "/git/trees/" in path: return {"ok": True, "payload": {"tree": []}}
                if "/readme?" in path or "/license?" in path: return {"ok": True, "payload": file_payload()}
                return {"ok": False}
        with tempfile.TemporaryDirectory() as d:
            store = RadarStore(Path(d)); candidate = normalize_candidate({"id": 7, "owner": {"login": "o"}, "name": "r", "private": False, "visibility": "public", "default_branch": "develop", "size": 42})
            store.upsert_candidate(candidate); loaded = store.get_candidate(7)
            self.assertEqual(loaded["stable_metadata"]["size_kb"], 42)
            client = BranchClient(); collect_candidate_evidence(store, client, loaded)
            self.assertIn("/branches/develop", client.paths[0])

    def test_token_only_header_and_no_leaks(self):
        op=FakeOpener(); token="super-secret"; c=GitHubClient(opener=op,environment={"GITHUB_TOKEN":token})
        with tempfile.TemporaryDirectory() as d: out=discover_public_repositories(RadarStore(Path(d)),{"annotations":{"interests":["python"]}},c,1); blob=(Path(d)/"radar.sqlite3").read_bytes()
        self.assertIn(token,op.calls[0][1]["Authorization"]); self.assertNotIn(token,op.calls[0][0]); self.assertNotIn(token,json.dumps(out)); self.assertNotIn(token,blob.decode("latin1"))

    def test_normalization_allowlist_and_observation(self):
        self.assertIsNone(normalize_candidate({"id":1,"name":"x","private":False,"visibility":"public"}))
        c=normalize_candidate({"id":1,"owner":{"login":"o"},"name":"r","private":False,"visibility":"public","language":"Python","license":{"spdx_id":"MIT"},"stargazers_count":3,"forks_count":2,"watchers_count":4,"open_issues_count":1,"pushed_at":"2025-01-01T00:00:00Z","x":"attacker"})
        self.assertEqual(c["observations"],{"stars":3,"forks":2,"watchers":4,"issues":1,"pushed_at":"2025-01-01T00:00:00Z"}); self.assertNotIn("x",c)

    def test_304_replays_cache_and_records_observation(self):
        with tempfile.TemporaryDirectory() as d:
            s=RadarStore(Path(d)); op=FakeOpener(); c=GitHubClient(opener=op,environment={}); first=discover_public_repositories(s,{"annotations":{"interests":["python"]}},c,1); op.not_modified=True; second=discover_public_repositories(s,{"annotations":{"interests":["python"]}},c,1)
            self.assertEqual(second["ids"],[1]); self.assertEqual(len(s.list_observations(1)),2); self.assertTrue(first["source_health"]["authentication"]=="anonymous")

    def test_304_without_cache_is_visible_error(self):
        with tempfile.TemporaryDirectory() as d:
            op=FakeOpener(not_modified=True); out=discover_public_repositories(RadarStore(Path(d)),{"annotations":{"interests":["python"]}},GitHubClient(opener=op,environment={}),1); self.assertEqual(out["status"],"error"); self.assertIn("304",out["errors"][0])

    def test_outer_discovery_propagates_partial_candidate_status(self):
        with tempfile.TemporaryDirectory() as d, patch("tinkertom.ecosystem_github.collect_candidate_evidence", return_value={"status": "partial", "errors": [], "safety_report": {"status": "incomplete"}}):
            out = discover_public_repositories(RadarStore(Path(d)), {"annotations": {"interests": ["python"]}}, GitHubClient(opener=FakeOpener(), environment={}), 1)
        self.assertEqual(out["status"], "partial")

    def test_redirect_and_health_are_bounded(self):
        h=SameOriginRedirect(); req=type("R",(),{"full_url":"https://api.github.com/x"})();
        with self.assertRaises(ValueError): h.redirect_request(req,None,302,"",{},"http://api.github.com/x")
        with self.assertRaises(ValueError): h.redirect_request(req,None,302,"",{},"https://evil.test/x")
        with self.assertRaises(ValueError): h.redirect_request(req,None,302,"",{},"https://api.github.com:444/x")
        class Bad:
            def __call__(self,r): return Response({"secret":"body"},status=500,headers={"X-Ratelimit-Remaining":"1"})
        out=GitHubClient(opener=Bad(),environment={}).request("https://api.github.com/x"); self.assertNotIn("body",json.dumps(out)); self.assertIn("rate_limit",out["health"])

    def test_content_validation(self):
        self.assertEqual(_decode_content(file_payload(b"abc")),b"abc")
        for p in [dict(file_payload(b"abc"),size=2),dict(file_payload(b"abc"),encoding="utf-8"),dict(file_payload(b"abc"),type="dir"),dict(file_payload(b"abc"),content="%%%"),dict(file_payload(b"abc"),size=65537)]: self.assertIsNone(_decode_content(p))

    def test_evidence_source_binding_digest_and_history(self):
        with tempfile.TemporaryDirectory() as d:
            s=RadarStore(Path(d)); s.upsert_candidate({"github_id":1,"owner":"o","name":"r","public":True,"private":False,"visibility":"public"}); a="a"*40; b="b"*40
            with self.assertRaises(ValueError): s.save_evidence(1,kind="readme",data=b"x",media="application/octet-stream",source=f"https://api.github.com/repos/o/r/readme?ref={a}",evaluated_commit=a)
            s.save_evidence(1,kind="readme",data=b"x",media="text/plain",source=f"https://api.github.com/repos/o/r/readme?ref={a}",evaluated_commit=a); s.save_evidence(1,kind="readme",data=b"x",media="text/plain",source=f"https://api.github.com/repos/o/r/readme?ref={b}",evaluated_commit=b)
            self.assertEqual(len(s.list_evidence(1)),2); self.assertNotEqual(s.list_evidence(1)[0]["digest"],s.list_evidence(1)[1]["digest"])

    def test_quota_preserves_old_rows_and_source_validation(self):
        with tempfile.TemporaryDirectory() as d:
            s=RadarStore(Path(d),evidence_quota_bytes=5); s.upsert_candidate({"github_id":1,"owner":"o","name":"r","public":True,"private":False,"visibility":"public"}); sha="a"*40; src=f"https://api.github.com/repos/o/r/readme?ref={sha}"; s.save_evidence(1,kind="readme",data=b"1234",media="text/plain",source=src,evaluated_commit=sha)
            with self.assertRaises(EvidenceQuotaExceeded): s.save_evidence(1,kind="license",data=b"56",media="text/plain",source=f"https://api.github.com/repos/o/r/license?ref={sha}",evaluated_commit=sha)
            self.assertEqual(len(s.list_evidence(1)),1)

if __name__=="__main__": unittest.main()
