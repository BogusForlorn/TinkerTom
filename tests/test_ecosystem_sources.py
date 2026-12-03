import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from tinkertom.ecosystem import RadarStore
from tinkertom.ecosystem_sources import (
    MAX_BYTES, SourceConfig, WebSourceClient, canonicalize_url,
    load_source_configs, parse_source, poll_configured_sources,
)


class Response:
    def __init__(self, body=b"", status=200, headers=None):
        self.body, self.status, self.headers, self.closed = body, status, headers or {}, False
    @property
    def code(self): return self.status
    def read(self, limit=-1): return self.body if limit < 0 else self.body[:limit]
    def close(self): self.closed = True


class SourcesTests(unittest.TestCase):
    def test_config_validation_defaults_and_filesystem_rules(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); missing = root / "missing.json"
            self.assertEqual(load_source_configs(missing), [])
            good = root / "sources.json"
            good.write_text(json.dumps({"version": 1, "sources": [{"name": "feed", "url": "https://example.com/feed"}]}))
            cfg = load_source_configs(good)[0]
            self.assertEqual((cfg.kind, cfg.interval_seconds, cfg.max_items, cfg.enabled), ("auto", 3600, 25, True))
            for bad in (
                {"version": 1, "sources": [{"name": "feed", "url": "https://x", "extra": 1}]},
                {"version": 1, "sources": [{"name": "feed", "url": "http://x"}]},
                {"version": 1, "sources": [{"name": "feed", "url": "https://x", "kind": "xml"}]},
                {"version": 1, "sources": [{"name": "feed", "url": "https://x", "interval_seconds": 59}]},
                {"version": 1, "sources": [{"name": "feed", "url": "https://x", "max_items": 0}]},
                {"version": 1, "sources": [{"name": "feed", "url": "https://x"}, {"name": "feed", "url": "https://y"}]},
            ):
                good.write_text(json.dumps(bad))
                with self.assertRaises(ValueError): load_source_configs(good)
            good.write_bytes(b"{" + b" " * MAX_BYTES + b"}")
            with self.assertRaises(ValueError): load_source_configs(good)
            target = root / "target"; target.write_text("{}")
            link = root / "link"; link.symlink_to(target)
            with self.assertRaises(ValueError): load_source_configs(link)

    def test_parsers_are_bounded_and_do_not_return_content(self):
        rss = b"<rss><channel><item><title>A</title><link>/a</link><description>secret</description></item><item><title>A</title><link>https://example.com/a</link></item></channel></rss>"
        atom = b'<feed xmlns="x"><entry><title>B</title><link href="/b"/></entry></feed>'
        feed = b'{"version":"https://jsonfeed.org/version/1","items":[{"title":"C","url":"/c","content_text":"secret"}]}'
        html = b'<a href="/d">D</a><a href="/d">duplicate</a><a href="javascript:x">bad</a>'
        self.assertEqual(parse_source(rss, kind="rss", base_url="https://example.com/feed"), [("https://example.com/a", "A")])
        self.assertEqual(parse_source(atom, kind="atom", base_url="https://example.com/feed"), [("https://example.com/b", "B")])
        self.assertEqual(parse_source(feed, kind="json_feed", base_url="https://example.com/feed"), [("https://example.com/c", "C")])
        self.assertEqual(parse_source(html, kind="html", base_url="https://example.com/feed"), [("https://example.com/d", "D")])
        self.assertEqual(parse_source(b"<!DOCTYPE x [<!ENTITY y 'z'>]><rss/>", kind="rss"), [])
        self.assertEqual(parse_source(b"x" * (MAX_BYTES + 1)), [])
        self.assertNotIn("secret", repr(parse_source(feed, kind="json_feed")))

    def test_canonical_and_github_matrix(self):
        self.assertEqual(canonicalize_url("HTTPS://GitHub.com/Owner/Repo.git/"), "https://github.com/Owner/Repo")
        self.assertEqual(canonicalize_url("https://github.com/Owner/Repo.git"), "https://github.com/Owner/Repo")
        self.assertIsNone(canonicalize_url("http://example.com/x"))
        for value in ("https://u:p@example.com/x", "https://example.com/x#f", "not url"):
            self.assertIsNone(canonicalize_url(value))
        self.assertIsNotNone(canonicalize_url("https://github.com/o/r?tab=x"))

    def test_web_client_conditional_cap_304_and_close(self):
        response = Response(b"body", headers={"ETag": "e"})
        opener = Mock(); opener.open.return_value = response
        result = WebSourceClient(opener=opener).fetch("https://example.com/feed", etag="old", last_modified="date")
        self.assertTrue(result["ok"]); self.assertTrue(response.closed)
        req = opener.open.call_args.args[0]
        self.assertEqual(req.get_header("If-none-match"), "old")
        self.assertEqual(req.get_header("If-modified-since"), "date")
        small = Response(b"12345"); opener.open.return_value = small
        WebSourceClient(opener=opener).fetch("https://example.com/feed")
        self.assertTrue(small.closed)
        cached = Response(b"", status=304); opener.open.return_value = cached
        self.assertTrue(WebSourceClient(opener=opener).fetch("https://example.com/feed")["not_modified"])
        self.assertTrue(cached.closed)

    def test_poll_persists_leads_without_crawling_and_github_observation(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t)); web = Mock(); web.fetch.return_value = {"ok": True, "body": b'<a href="https://example.com/item">Item</a>', "headers": {}, "health": {"status": 200}}
            gh = Mock(); gh.get_json.return_value = {"ok": False, "payload": {}}
            web.fetch.return_value["headers"] = {"content-type": "text/html"}
            result = poll_configured_sources(store, [SourceConfig("feed", "https://example.com/feed", interval_seconds=60)], web, gh, now="2026-01-01T00:00:00Z")
            self.assertEqual(result["lead_count"], 1); self.assertEqual(len(store.list_leads()), 1); self.assertEqual(gh.get_json.call_count, 0)
            self.assertEqual(web.fetch.call_count, 1)

    def test_github_only_public_normalized_payload_promotes_and_saves_observation(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t)); web = Mock(); web.fetch.return_value = {"ok": True, "body": b'<a href="https://github.com/o/r.git/">R</a>', "headers": {"content-type": "text/html"}, "health": {}}
            gh = Mock(); gh.get_json.return_value = {"ok": True, "payload": {"id": 7, "owner": {"login": "o"}, "name": "r", "private": False, "visibility": "public", "stargazers_count": 3}}
            poll_configured_sources(store, [SourceConfig("feed", "https://example.com/feed")], web, gh, now="2026-01-01T00:00:00Z")
            self.assertEqual(store.list_leads()[0]["status"], "verified"); self.assertEqual(store.list_observations(7)[0]["stars"], 3)
            gh.get_json.return_value = {"ok": True, "payload": {"id": 8, "owner": {"login": "../bad"}, "name": "r", "private": False, "visibility": "public"}}
            web.fetch.return_value["body"] = b'<a href="https://github.com/../bad/r">bad</a>'
            poll_configured_sources(store, [SourceConfig("other", "https://example.com/other")], web, gh, now="2026-01-01T02:00:00Z")
            self.assertEqual(gh.get_json.call_count, 1)

    def test_same_url_keeps_one_lead_per_source(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t)); web = Mock()
            web.fetch.return_value = {"ok": True, "body": b'<a href="https://example.com/item">Item</a>', "headers": {"content-type": "text/html"}, "health": {}}
            poll_configured_sources(store, [SourceConfig("first", "https://example.com/feed"), SourceConfig("second", "https://example.com/other")], web, Mock(), now="2026-01-01T00:00:00Z")
            rows = store.list_leads()
            self.assertEqual(len(rows), 2)
            self.assertEqual({row["source"] for row in rows}, {"first", "second"})
            self.assertEqual({row["url_hash"] for row in rows}, {rows[0]["url_hash"]})

    def test_transient_github_failure_does_not_downgrade_verified_lead(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t)); web = Mock(); gh = Mock()
            web.fetch.return_value = {"ok": True, "body": b'<a href="https://github.com/o/r">R</a>', "headers": {"content-type": "text/html"}, "health": {}}
            gh.get_json.return_value = {"ok": True, "payload": {"id": 7, "owner": {"login": "o"}, "name": "r", "private": False, "visibility": "public"}}
            cfg = SourceConfig("feed", "https://example.com/feed")
            poll_configured_sources(store, [cfg], web, gh, now="2026-01-01T00:00:00Z")
            gh.get_json.return_value = {"ok": False, "payload": {}}
            poll_configured_sources(store, [cfg], web, gh, now="2026-01-01T02:00:00Z")
            row = store.list_leads()[0]
            self.assertEqual((row["status"], row["github_id"]), ("verified", 7))

    def test_interval_disabled_and_bounds(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t)); web = Mock(); web.fetch.return_value = {"ok": True, "body": b"", "headers": {}, "health": {}}
            cfg = SourceConfig("feed", "https://example.com/feed", interval_seconds=3600, max_items=1)
            poll_configured_sources(store, [cfg, SourceConfig("off", "https://example.com/off", enabled=False)], web, Mock(), now="2026-01-01T00:00:00Z")
            poll_configured_sources(store, [cfg], web, Mock(), now="2026-01-01T00:30:00Z")
            self.assertEqual(web.fetch.call_count, 1)

    def test_cache_key_is_opaque_and_no_raw_body(self):
        with tempfile.TemporaryDirectory() as t:
            store = RadarStore(Path(t))
            with self.assertRaises(ValueError): store.save_source_cache("web:bad", {"body": "secret"})
            store.save_source_cache("web:" + "a" * 64, {"items": [("https://example.com", "x")]})
            self.assertNotIn("secret", json.dumps(store.get_source_cache("web:" + "a" * 64)))

    def test_source_module_has_no_agent_invocation(self):
        source = Path(__file__).parents[1].joinpath("tinkertom/ecosystem_sources.py").read_text()
        for forbidden in ("agent_call", "model.invoke", "agents."):
            self.assertNotIn(forbidden, source)

    def test_schema_v5_to_v7_preserves_lead_and_adds_source_identity(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t); store = RadarStore(root)
            store.upsert_lead("legacy", "https://example.com/item", "Item", status="verified", github_id=None)
            with store.transaction() as c:
                c.execute("CREATE TABLE leads_legacy(url_hash TEXT PRIMARY KEY,source TEXT NOT NULL,canonical_url TEXT NOT NULL,title TEXT NOT NULL,status TEXT NOT NULL,github_id INTEGER,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL)")
                c.execute("INSERT INTO leads_legacy SELECT * FROM leads")
                c.execute("DROP TABLE leads")
                c.execute("ALTER TABLE leads_legacy RENAME TO leads")
                c.execute("UPDATE meta SET value='5' WHERE key='schema_version'")
            migrated = RadarStore(root)
            with migrated._connect() as c:
                self.assertEqual(c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "7")
                self.assertEqual(c.execute("SELECT COUNT(*) FROM leads").fetchone()[0], 1)
                self.assertEqual(tuple(row[1] for row in sorted(c.execute("PRAGMA table_info(leads)"), key=lambda row: row[5]) if row[5]), ("url_hash", "source"))
            migrated.upsert_lead("new", "https://example.com/item", "Item", status="unverified")
            self.assertEqual(len(migrated.list_leads()), 2)


if __name__ == "__main__":
    unittest.main()
