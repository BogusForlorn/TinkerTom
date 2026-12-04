"""Provider-neutral, bounded project capability radar primitives."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import secrets
import unicodedata
from urllib.parse import quote, urlparse
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 7
MATCHER_VERSION = "3"
REVIEW_PROMPT_SCHEMA = "ecosystem-deep-review-v2"
REVIEW_CURRENCY_VERSION = "1"
MAX_FILE = 256 * 1024
MAX_STRING = 160
MAX_ITEMS = 128
_IDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SKILL_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_GITHUB_OWNER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_GITHUB_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?$")
_TOPIC = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,49}[a-z0-9])?$")
_LANGUAGE = re.compile(r"^[A-Za-z][A-Za-z0-9 #+.-]{0,63}$")
_PLATFORM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}$")
_LICENSE = re.compile(r"^[A-Za-z0-9.+()-]+(?:\s+(?:AND|OR|WITH)\s+[A-Za-z0-9.+()-]+)*$")
_DEFAULT_BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")
_DESCRIPTION_UNSAFE = re.compile(
    r"(?:\b(?:https?|ftp|ssh|git|file|mailto|data|javascript|urn):\S+|https?://|www\.|\b[a-z0-9.-]+\.(?:com|org|net|io|dev|ai)(?:/\S*)?|<[^>]*>|\b(?:password|passwd|secret|token|api[_ -]?key|credential)\b\s*[:=]|\bbearer\s+\S+)",
    re.IGNORECASE,
)
_EVIDENCE_DIGEST = re.compile(r"^(?:[0-9a-f]{64})?$")
_CANDIDATE_STATES = {"new", "discovered", "reviewing", "accepted", "rejected", "dismissed"}
_VERSION_CONSTRAINT = re.compile(r"^[0-9A-Za-z.*+<>=!~^|(),\s-]{1,80}$")
_VERSION_PART = re.compile(r"^(?:~=|===|==|!=|<=|>=|<|>|\^|~)?\s*(?:\*|\d+(?:\.(?:\d+|\*))*(?:(?:[.-]?)(?:a|b|rc|alpha|beta|pre|preview|dev|post|rev|r)\d*)?(?:\+(?:[0-9A-Za-z]+(?:[-_.][0-9A-Za-z]+)*))?)$", re.IGNORECASE)
_SEMVER = re.compile(r"^(?:[~^<>=*]|\d|[xX])[^\s]{0,47}(?:\s+[^\s]{1,48})*$")
_NPM_CONSTRAINT = re.compile(r"^(?:workspace:)?(?:[~^<>=*]|\d|[xX])[^\s]{0,47}(?:\s+[^\s]{1,48})*$")
_GO_MOD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~-]*(?:/[A-Za-z0-9][A-Za-z0-9._~-]*){0,15}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_EVIDENCE_KINDS = {"readme", "license", "security", "release", "instruction"}
_EVIDENCE_MEDIA = {"text/plain", "text/markdown", "text/x-markdown", "application/json"}
_API_ORIGIN = "https://api.github.com"
_PROJECT_MARKER = ".project-id"
_MARKER_RE = re.compile(r"^[0-9a-f]{64}$")

def _instruction_path_allowed(path):
    p = path.strip("/").casefold()
    base = p.rsplit("/", 1)[-1]
    return (base in {"agent.md", "agents.md", "agents.override.md", "claude.md", "gemini.md", "skill.md", "conventions.md"} or base.startswith(".aider") or p == ".github/copilot-instructions.md" or p.startswith(".github/instructions/") or p.startswith(".github/prompts/") or p.startswith(".github/chatmodes/") or p.startswith(".github/agents/") or p.startswith(".cursor/rules/") or p == ".cursor/mcp.json" or p == ".cursorrules" or p.startswith(".claude/") or p == ".windsurfrules" or p.startswith(".windsurf/rules/") or p == ".clinerules" or p.startswith(".roo/") or p.startswith(".kiro/steering/") or p.startswith(".amazonq/rules/") or p.startswith(".junie/") or p.startswith(".codex/") or p.startswith(".continue/") or p == ".goosehints" or p.startswith(".goose/") or p == "opencode.json" or p.startswith(".opencode/") or p in {".mcp.json", ".vscode/settings.json", ".vscode/mcp.json", ".gemini/settings.json"})

class EvidenceQuotaExceeded(ValueError):
    """The requested evidence would exceed an explicitly configured quota."""

def _utc(now: Any = None) -> str:
    if now is None: dt = datetime.now(timezone.utc)
    elif isinstance(now, datetime): dt = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    elif isinstance(now, str):
        dt = datetime.fromisoformat(now.replace("Z", "+00:00")); dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    else: dt = datetime.fromtimestamp(float(now), timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

def _bounded_utc(now: Any = None) -> str:
    """Return a valid UTC timestamp, falling back for malformed snapshots."""
    try:
        return _utc(now)
    except (TypeError, ValueError, OverflowError, OSError):
        return _utc()

def _json(value: Any) -> str: return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
def _hash(value: bytes) -> str: return hashlib.sha256(value).hexdigest()

def _safe_text(value: Any, limit: int = MAX_STRING) -> str | None:
    if not isinstance(value, str) or _unsafe_text_controls(value): return None
    value = " ".join(value.split())
    return value[:limit] or None

def _strings(value: Any) -> list[str]:
    if not isinstance(value, list): return []
    out = []
    for item in value[:MAX_ITEMS]:
        item = _safe_text(item)
        if item and item not in out: out.append(item)
    return out


def _stable_list(value: Any, pattern: re.Pattern, *, lowercase: bool = False) -> list[str]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:MAX_ITEMS]:
        if not isinstance(item, str):
            continue
        item = item.strip()
        candidate = item.lower() if lowercase else item
        if len(candidate) <= MAX_STRING and pattern.fullmatch(candidate) and candidate not in out:
            out.append(candidate)
    return out


def _valid_description(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_STRING:
        return False
    if _unsafe_text_controls(value) or _DESCRIPTION_UNSAFE.search(value):
        return False
    return True

_BIDI_CONTROLS = frozenset(chr(code) for code in (0x061C, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069, 0x206A, 0x206B, 0x206C, 0x206D, 0x206E, 0x206F))

def _unsafe_text_controls(value: str) -> bool:
    return any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F or char in _BIDI_CONTROLS or unicodedata.category(char) == "Cf" for char in value)


def _valid_default_branch(value: Any) -> bool:
    if not isinstance(value, str) or not _DEFAULT_BRANCH.fullmatch(value):
        return False
    if value.startswith((".", "/")) or value.endswith((".", "/")):
        return False
    return ".." not in value and "//" not in value and "@{" not in value

def _valid_version_constraint(value: Any) -> bool:
    if not isinstance(value, str) or not _VERSION_CONSTRAINT.fullmatch(value.strip()):
        return False
    return all(_VERSION_PART.fullmatch(part.strip()) for part in value.split(","))

def radar_home(environment=None, platform_name=None, home=None) -> Path:
    env = os.environ if environment is None else environment
    if env.get("TINKERTOM_RADAR_HOME"): return Path(env["TINKERTOM_RADAR_HOME"]).expanduser().resolve()
    platform_name = sys.platform if platform_name is None else platform_name
    if env.get("XDG_STATE_HOME"): return Path(env["XDG_STATE_HOME"]).expanduser() / "tinkertom" / "radar"
    base = Path(home).expanduser() if home is not None else Path.home()
    return base / ("Library/Application Support/TinkerTom/radar" if platform_name == "darwin" else ".local/state/tinkertom/radar")

class RadarStore:
    def __init__(self, root: Path, evidence_quota_bytes: int = 64 * 1024 * 1024):
        if isinstance(evidence_quota_bytes, bool) or not isinstance(evidence_quota_bytes, int) or evidence_quota_bytes <= 0:
            raise ValueError("evidence quota must be a positive integer")
        self.evidence_quota_bytes = evidence_quota_bytes
        self.root = Path(root).expanduser().resolve(); self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try: os.chmod(self.root, 0o700)
        except OSError: pass
        self.db_path = self.root / "radar.sqlite3"; self._init_db()
        try: os.chmod(self.db_path, 0o600)
        except OSError: pass

    def _connect(self):
        c = sqlite3.connect(self.db_path, timeout=30); c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON"); c.execute("PRAGMA busy_timeout=30000"); c.execute("PRAGMA journal_mode=WAL"); return c

    def _init_db(self):
        c = self._connect()
        try:
            c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            row = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row and int(row[0]) > SCHEMA_VERSION: raise RuntimeError("unsupported newer radar database schema")
            legacy_schema_version = int(row[0]) if row else None
            if row and int(row[0]) == 1:
                c.execute("DROP TABLE IF EXISTS assessments")
            c.executescript("""
            CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,host_path TEXT UNIQUE NOT NULL,annotations TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS candidates(github_id INTEGER PRIMARY KEY,owner TEXT NOT NULL,name TEXT NOT NULL,canonical_url TEXT NOT NULL,public INTEGER NOT NULL,stable_metadata TEXT NOT NULL,evidence_digest TEXT NOT NULL,state TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS observations(id INTEGER PRIMARY KEY,github_id INTEGER NOT NULL REFERENCES candidates(github_id),stars INTEGER,forks INTEGER,watchers INTEGER,issues INTEGER,pushed_at TEXT,observed_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS evidence(id INTEGER PRIMARY KEY,github_id INTEGER REFERENCES candidates(github_id),kind TEXT NOT NULL,digest TEXT NOT NULL,data BLOB NOT NULL,sha256 TEXT NOT NULL,media TEXT NOT NULL,source TEXT NOT NULL,evaluated_commit TEXT,collected_at TEXT NOT NULL,UNIQUE(github_id,kind,digest));
            CREATE TABLE IF NOT EXISTS assessments(github_id INTEGER NOT NULL REFERENCES candidates(github_id),manifest_digest TEXT NOT NULL,evidence_digest TEXT NOT NULL,matcher_version TEXT NOT NULL,data TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(github_id,manifest_digest,evidence_digest,matcher_version));
            CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY,project_id TEXT REFERENCES projects(id),github_id INTEGER REFERENCES candidates(github_id),manifest_digest TEXT NOT NULL,evidence_digest TEXT NOT NULL,assessment_key TEXT,attempt TEXT NOT NULL,status TEXT NOT NULL,provider TEXT,model TEXT,profile TEXT,prompt_schema TEXT,verdict TEXT,report TEXT,error TEXT,raw_response_hash TEXT,owner_pid INTEGER,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,cache_key TEXT);
            CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY,project_id TEXT REFERENCES projects(id),github_id INTEGER REFERENCES candidates(github_id),action TEXT NOT NULL,reason TEXT,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY,advisory_id TEXT UNIQUE NOT NULL,project_id TEXT REFERENCES projects(id),github_id INTEGER REFERENCES candidates(github_id),review_ids TEXT,status TEXT NOT NULL,data TEXT,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS source_runs(id INTEGER PRIMARY KEY,source TEXT NOT NULL,started_at TEXT NOT NULL,status TEXT,data TEXT);
            CREATE TABLE IF NOT EXISTS source_cache(source TEXT PRIMARY KEY,etag TEXT,last_modified TEXT,data TEXT,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS leads(url_hash TEXT NOT NULL,source TEXT NOT NULL,canonical_url TEXT NOT NULL,title TEXT NOT NULL,status TEXT NOT NULL,github_id INTEGER REFERENCES candidates(github_id),first_seen TEXT NOT NULL,last_seen TEXT NOT NULL,PRIMARY KEY(url_hash,source));
            CREATE INDEX IF NOT EXISTS leads_source_last_seen ON leads(source,last_seen);
            CREATE TABLE IF NOT EXISTS safety_reports(candidate_id INTEGER NOT NULL REFERENCES candidates(github_id),evidence_digest TEXT NOT NULL,ruleset_version TEXT NOT NULL,report_digest TEXT NOT NULL,report TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(candidate_id,evidence_digest,ruleset_version));
            CREATE TABLE IF NOT EXISTS project_snapshots(id INTEGER PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),manifest_digest TEXT NOT NULL,sbom_digest TEXT NOT NULL,manifest TEXT NOT NULL,sbom TEXT NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS scheduler_leases(name TEXT PRIMARY KEY,owner TEXT NOT NULL,expires_at TEXT NOT NULL,updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS scheduler_runs(id INTEGER PRIMARY KEY,started_at TEXT NOT NULL,finished_at TEXT NOT NULL,status TEXT NOT NULL,summary TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS project_snapshots_project_created ON project_snapshots(project_id,created_at,id);
            """)
            # Versions 2 and 3 used the same tables but did not have every
            # column added later. Keep their rows and add only missing,
            # nullable/defaulted columns; this is deliberately additive.
            c.execute("BEGIN")
            additions = {
                "projects": {"annotations": "TEXT NOT NULL DEFAULT '{}'"},
                "assessments": {"github_id": "INTEGER", "manifest_digest": "TEXT", "evidence_digest": "TEXT",
                                "matcher_version": "TEXT NOT NULL DEFAULT '1'", "data": "TEXT NOT NULL DEFAULT '{}'",
                                "created_at": "TEXT NOT NULL DEFAULT ''"},
                "reviews": {"project_id": "TEXT", "github_id": "INTEGER", "manifest_digest": "TEXT",
                            "evidence_digest": "TEXT", "assessment_key": "TEXT", "attempt": "TEXT NOT NULL DEFAULT ''",
                            "status": "TEXT NOT NULL DEFAULT 'error'", "created_at": "TEXT NOT NULL DEFAULT ''",
                            "provider": "TEXT", "model": "TEXT", "profile": "TEXT", "prompt_schema": "TEXT",
                            "verdict": "TEXT", "report": "TEXT", "error": "TEXT", "raw_response_hash": "TEXT",
                            "owner_pid": "INTEGER", "updated_at": "TEXT NOT NULL DEFAULT ''", "cache_key": "TEXT"},
                "deliveries": {"advisory_id": "TEXT", "project_id": "TEXT", "github_id": "INTEGER",
                               "review_ids": "TEXT", "status": "TEXT NOT NULL DEFAULT 'queued'",
                               "data": "TEXT", "created_at": "TEXT NOT NULL DEFAULT ''"},
                "safety_reports": {"candidate_id": "INTEGER", "evidence_digest": "TEXT",
                                    "ruleset_version": "TEXT", "report_digest": "TEXT NOT NULL DEFAULT ''",
                                    "report": "TEXT NOT NULL DEFAULT '{}'", "created_at": "TEXT NOT NULL DEFAULT ''"},
            }
            for table, columns in additions.items():
                present = {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in present:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            # Older v2/v3 databases created these tables without their cache
            # key constraints. Rebuild only those tables, in-place and in the
            # same transaction, so existing rows gain the current uniqueness
            # semantics without being discarded.
            current_keys = {
                "assessments": ("github_id", "manifest_digest", "evidence_digest", "matcher_version"),
                "safety_reports": ("candidate_id", "evidence_digest", "ruleset_version"),
            }
            table_sql = {
                "assessments": "CREATE TABLE {name}(github_id INTEGER NOT NULL REFERENCES candidates(github_id),manifest_digest TEXT NOT NULL,evidence_digest TEXT NOT NULL,matcher_version TEXT NOT NULL,data TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(github_id,manifest_digest,evidence_digest,matcher_version))",
                "safety_reports": "CREATE TABLE {name}(candidate_id INTEGER NOT NULL REFERENCES candidates(github_id),evidence_digest TEXT NOT NULL,ruleset_version TEXT NOT NULL,report_digest TEXT NOT NULL,report TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(candidate_id,evidence_digest,ruleset_version))",
            }
            for table, key_columns in current_keys.items():
                pk = tuple(row[1] for row in sorted(c.execute(f"PRAGMA table_info({table})"), key=lambda row: row[5]) if row[5])
                if pk != key_columns:
                    old_columns = {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
                    columns = ",".join(key_columns + tuple(
                        column for column in ("data", "created_at") if column in old_columns
                    )) if table == "assessments" else ",".join(("candidate_id", "evidence_digest", "ruleset_version", "report_digest", "report", "created_at"))
                    new_table = f"{table}__migrated"
                    c.execute(f"DROP TABLE IF EXISTS {new_table}")
                    c.execute(table_sql[table].format(name=new_table))
                    c.execute(f"INSERT INTO {new_table}({columns}) SELECT {columns} FROM {table}")
                    c.execute(f"DROP TABLE {table}")
                    c.execute(f"ALTER TABLE {new_table} RENAME TO {table}")
            lead_pk = tuple(row[1] for row in sorted(c.execute("PRAGMA table_info(leads)"), key=lambda row: row[5]) if row[5])
            if lead_pk != ("url_hash", "source"):
                c.execute("DROP TABLE IF EXISTS leads__migrated")
                c.execute("CREATE TABLE leads__migrated(url_hash TEXT NOT NULL,source TEXT NOT NULL,canonical_url TEXT NOT NULL,title TEXT NOT NULL,status TEXT NOT NULL,github_id INTEGER REFERENCES candidates(github_id),first_seen TEXT NOT NULL,last_seen TEXT NOT NULL,PRIMARY KEY(url_hash,source))")
                c.execute("INSERT INTO leads__migrated(url_hash,source,canonical_url,title,status,github_id,first_seen,last_seen) SELECT url_hash,source,canonical_url,title,status,github_id,first_seen,last_seen FROM leads")
                c.execute("DROP TABLE leads")
                c.execute("ALTER TABLE leads__migrated RENAME TO leads")
                c.execute("CREATE INDEX IF NOT EXISTS leads_source_last_seen ON leads(source,last_seen)")
            # Every successful migration, including the old v1-v6 layouts,
            # is now a v7 database.  Leaving a legacy marker here causes the
            # next process to repeat migrations and hides the scheduler tables.
            c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),)); c.commit()
        finally: c.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        c = self._connect()
        try: c.execute("BEGIN"); yield c; c.commit()
        except Exception: c.rollback(); raise
        finally: c.close()

    def add_project(self, path, name=None, annotations=None):
        p = Path(path).expanduser()
        if not p.is_dir() or p.is_symlink(): raise ValueError("project path must be a directory")
        p = p.resolve(); now = _utc()
        state = p / ".tinkertom"
        if state.is_symlink() or (state.exists() and not state.is_dir()): raise ValueError("project state must be a non-symlink directory")
        marker = state / _PROJECT_MARKER
        if marker.exists() or marker.is_symlink():
            if marker.is_symlink(): raise ValueError("project marker must not be a symlink")
            try: value = marker.read_text(encoding="ascii").strip()
            except (OSError, UnicodeError): raise ValueError("invalid project marker")
            if not _MARKER_RE.fullmatch(value): raise ValueError("invalid project marker")
            pid = value
        else:
            with self.transaction() as c:
                old = c.execute("SELECT id FROM projects WHERE host_path=?", (str(p),)).fetchone()
            pid = old[0] if old else secrets.token_hex(32)
            try:
                state.mkdir(mode=0o700, parents=False, exist_ok=True)
                os.chmod(state, 0o700)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                nofollow = getattr(os, "O_NOFOLLOW", None)
                if nofollow is not None:
                    flags |= nofollow
                fd = os.open(marker, flags, 0o600)
                try: os.write(fd, pid.encode("ascii"))
                finally: os.close(fd)
            except FileExistsError:
                if marker.is_symlink(): raise ValueError("project marker must not be a symlink")
                value = marker.read_text(encoding="ascii").strip()
                if not _MARKER_RE.fullmatch(value): raise ValueError("invalid project marker")
                pid = value
            except OSError as exc:
                raise ValueError("unable to create project marker") from exc
        with self.transaction() as c:
            existing = c.execute("SELECT id FROM projects WHERE id=?", (pid,)).fetchone()
            c.execute("INSERT INTO projects VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,host_path=excluded.host_path,annotations=excluded.annotations,updated_at=excluded.updated_at", (pid, _safe_text(name) or p.name, str(p), _json(normalize_annotations(annotations)), now, now))
        return pid

    def list_projects(self):
        c = self._connect()
        try:
            return [{**dict(r), "annotations": json.loads(r["annotations"])} for r in c.execute("SELECT * FROM projects ORDER BY name")]
        finally:
            c.close()

    def acquire_scheduler_lease(self, owner, *, now=None, duration_seconds=300, name="radar"):
        if not isinstance(owner, str) or not owner or len(owner) > 128: raise ValueError("invalid lease owner")
        if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int) or duration_seconds < 1: raise ValueError("invalid lease duration")
        from datetime import timedelta
        current = _utc(now); expires = _utc(datetime.fromisoformat(current.replace("Z", "+00:00")) + timedelta(seconds=duration_seconds))
        c = self._connect()
        try:
            # BEGIN IMMEDIATE serializes the read/conditional-write pair
            # across processes.  A deferred transaction permits two owners
            # to observe the same absent/expired row before either writes.
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT owner,expires_at FROM scheduler_leases WHERE name=?", (name,)).fetchone()
            if row and row["expires_at"] > current and row["owner"] != owner:
                c.rollback(); return False
            c.execute("INSERT INTO scheduler_leases(name,owner,expires_at,updated_at) VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE SET owner=excluded.owner,expires_at=excluded.expires_at,updated_at=excluded.updated_at", (name, owner, expires, current))
            c.commit(); return True
        except Exception:
            c.rollback(); raise
        finally:
            c.close()

    def release_scheduler_lease(self, owner, *, name="radar", now=None):
        if not isinstance(owner, str) or not owner: return False
        with self.transaction() as c:
            return c.execute("DELETE FROM scheduler_leases WHERE name=? AND owner=?", (name, owner)).rowcount == 1

    def record_scheduler_run(self, started_at, finished_at, status, summary):
        with self.transaction() as c:
            cur = c.execute("INSERT INTO scheduler_runs(started_at,finished_at,status,summary) VALUES(?,?,?,?)", (_bounded_utc(started_at), _bounded_utc(finished_at), str(status)[:32], _json(_bounded_json(summary, 8192))))
            return cur.lastrowid

    def list_scheduler_runs(self, *, limit=32, latest=False):
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 128:
            raise ValueError("limit must be between 1 and 128")
        c = self._connect()
        try:
            rows = c.execute("SELECT id,started_at,finished_at,status,summary FROM scheduler_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            out = []
            for row in rows:
                try: summary = json.loads(row["summary"])
                except (TypeError, ValueError): summary = {}
                out.append({"id": row["id"], "started_at": row["started_at"], "finished_at": row["finished_at"], "status": row["status"], "summary": summary})
            return out[0] if latest and out else (None if latest else out)
        finally: c.close()

    get_scheduler_runs = list_scheduler_runs

    def get_latest_scheduler_run(self):
        return self.list_scheduler_runs(latest=True)

    def update_project_annotations(self, project_id, annotations):
        with self.transaction() as c:
            if c.execute("UPDATE projects SET annotations=?,updated_at=? WHERE id=?", (_json(normalize_annotations(annotations)), _utc(), project_id)).rowcount != 1: raise KeyError(project_id)

    def save_manifest(self, project_id, manifest):
        digest = semantic_manifest_digest(manifest)
        sbom = build_sbom(manifest); sbom_digest = _hash(_json(sbom).encode())
        with self.transaction() as c:
            old = c.execute("SELECT manifest_digest,sbom_digest FROM project_snapshots WHERE project_id=? ORDER BY id DESC LIMIT 1", (project_id,)).fetchone()
            c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (f"manifest:{project_id}", _json({"digest": digest, "manifest": manifest})))
            if not old or old[0] != digest or old[1] != sbom_digest:
                c.execute("INSERT INTO project_snapshots(project_id,manifest_digest,sbom_digest,manifest,sbom,created_at) VALUES(?,?,?,?,?,?)", (project_id,digest,sbom_digest,_json(manifest),_json(sbom),_bounded_utc(manifest.get("generated_at"))))
                c.execute("DELETE FROM project_snapshots WHERE project_id=? AND id NOT IN (SELECT id FROM project_snapshots WHERE project_id=? ORDER BY id DESC LIMIT 64)", (project_id, project_id))
        return digest

    def list_snapshots(self, project_id):
        c = self._connect()
        try:
            return [{**dict(r), "manifest": json.loads(r["manifest"]), "sbom": json.loads(r["sbom"])} for r in c.execute("SELECT * FROM project_snapshots WHERE project_id=? ORDER BY id DESC", (project_id,))]
        finally: c.close()

    def get_sbom_summary(self, project_id):
        row = self.list_snapshots(project_id)
        if not row: return None
        snap = row[0]; sbom = snap["sbom"]; components = sbom.get("components", [])
        props = [p for c in components for p in c.get("properties", []) if isinstance(p, dict)]
        unresolved = sum(1 for p in props if p.get("name") == "tinkertom:resolved" and str(p.get("value")).lower() == "false")
        ecosystems = {p.get("value") for p in props if p.get("name") == "tinkertom:ecosystem" and isinstance(p.get("value"), str)}
        return {"generated_at": snap["created_at"], "manifest_digest": snap["manifest_digest"], "sbom_digest": snap["sbom_digest"], "component_count": len(components), "ecosystems": sorted(ecosystems), "unresolved_count": unresolved}

    def list_project_snapshots(self, project_id):
        return self.list_snapshots(project_id)

    def get_latest_sbom_summary(self, project_id):
        return self.get_sbom_summary(project_id)

    def get_manifest(self, project_id):
        c = self._connect()
        try:
            row = c.execute("SELECT value FROM meta WHERE key=?", (f"manifest:{project_id}",)).fetchone()
            return json.loads(row[0])["manifest"] if row else None
        finally:
            c.close()

    def upsert_candidate(self, candidate):
        cid = candidate.get("github_id")
        owner = candidate.get("owner")
        name = candidate.get("name")
        if isinstance(cid, bool) or not isinstance(cid, int) or cid <= 0:
            raise ValueError("candidate must have a positive integer GitHub id")
        if not isinstance(owner, str) or not _GITHUB_OWNER.fullmatch(owner):
            raise ValueError("candidate owner is invalid")
        if not isinstance(name, str) or not _GITHUB_NAME.fullmatch(name):
            raise ValueError("candidate name is invalid")
        if candidate.get("public") is not True or candidate.get("private") is not False or candidate.get("visibility") != "public":
            raise ValueError("candidate must be explicitly public")
        cid = int(cid)
        canonical_url = f"https://github.com/{owner}/{name}"
        stable_keys = {"description", "topics", "languages", "platforms", "license", "archived", "fork", "default_branch", "size_kb"}
        stable = {"github_id": cid, "owner": owner, "name": name, "canonical_url": canonical_url}
        for key in stable_keys:
            if key == "topics":
                values = _stable_list(candidate.get(key), _TOPIC, lowercase=True)
                if values:
                    stable[key] = values
            elif key == "languages":
                values = _stable_list(candidate.get(key), _LANGUAGE)
                if values:
                    stable[key] = values
            elif key == "platforms":
                values = _stable_list(candidate.get(key), _PLATFORM)
                if values:
                    stable[key] = values
            elif key == "license":
                value = candidate.get(key)
                if isinstance(value, str) and len(value) <= MAX_STRING and _LICENSE.fullmatch(value.strip()):
                    stable[key] = value.strip()
            elif key == "default_branch":
                value = candidate.get(key)
                if _valid_default_branch(value):
                    stable[key] = value
            elif key == "description":
                value = candidate.get(key)
                if _valid_description(value):
                    stable[key] = " ".join(value.split())[:MAX_STRING]
            elif key == "size_kb":
                value = candidate.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2_147_483_647:
                    stable[key] = value
            elif isinstance(candidate.get(key), bool):
                stable[key] = candidate[key]
        evidence_digest = candidate.get("evidence_digest", "")
        if not isinstance(evidence_digest, str) or not _EVIDENCE_DIGEST.fullmatch(evidence_digest):
            evidence_digest = ""
        supplied_state = candidate.get("state")
        explicit_state = isinstance(supplied_state, str) and supplied_state in _CANDIDATE_STATES
        state = supplied_state if explicit_state else "new"
        now = _utc()
        with self.transaction() as c:
            existing = c.execute("SELECT evidence_digest,state FROM candidates WHERE github_id=?", (cid,)).fetchone()
            # Discovery/reverification metadata is intentionally partial. Do not
            # turn an omitted/empty digest or absent state into destructive data.
            if existing:
                if not evidence_digest:
                    evidence_digest = existing["evidence_digest"]
                if not explicit_state:
                    state = existing["state"]
            c.execute(
                "INSERT INTO candidates VALUES(?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(github_id) DO UPDATE SET owner=excluded.owner,name=excluded.name,"
                "canonical_url=excluded.canonical_url,public=excluded.public,"
                "stable_metadata=excluded.stable_metadata,evidence_digest=excluded.evidence_digest,"
                "state=excluded.state,updated_at=excluded.updated_at",
                (cid, owner, name, canonical_url, 1, _json(stable), evidence_digest, state, now, now),
            )

    def add_observation(self, github_id, observed_at=None, **values):
        if isinstance(github_id, bool) or not isinstance(github_id, int) or github_id <= 0:
            raise ValueError("candidate identity must be positive")
        nums = []
        for key in ("stars", "forks", "watchers", "issues"):
            value = values.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise ValueError(f"{key} must be a nonnegative integer or null")
            nums.append(value)
        pushed = values.get("pushed_at")
        if pushed is not None and not _valid_timestamp(pushed):
            raise ValueError("pushed_at must be a bounded timestamp string")
        stamp = _utc(observed_at)
        with self.transaction() as c:
            if not c.execute("SELECT 1 FROM candidates WHERE github_id=?", (github_id,)).fetchone():
                raise ValueError("unknown candidate")
            c.execute("INSERT INTO observations(github_id,stars,forks,watchers,issues,pushed_at,observed_at) VALUES(?,?,?,?,?,?,?)", (github_id, *nums, pushed, stamp))

    def list_observations(self, github_id=None):
        c = self._connect()
        try:
            rows = c.execute("SELECT * FROM observations WHERE github_id=? ORDER BY id" if github_id is not None else "SELECT * FROM observations ORDER BY id", (github_id,) if github_id is not None else ()).fetchall()
            return [dict(r) for r in rows]
        finally:
            c.close()

    def observation_trend(self, github_id, *, max_samples=64):
        if isinstance(github_id, bool) or not isinstance(github_id, int) or github_id <= 0:
            raise ValueError("candidate identity must be positive")
        if isinstance(max_samples, bool) or not isinstance(max_samples, int) or not 1 <= max_samples <= 256:
            raise ValueError("max_samples must be bounded")
        rows = self.list_observations(github_id)
        parsed = []
        for index, row in enumerate(rows):
            try:
                stamp = datetime.fromisoformat(row["observed_at"].replace("Z", "+00:00"))
            except (AttributeError, TypeError, ValueError, OverflowError):
                continue
            parsed.append((stamp, index, row))
        rows = [row for _, _, row in sorted(parsed, key=lambda item: (item[0], item[1]))[-max_samples:]]
        out = {"sample_count": len(rows), "latest_stars": None, "latest_forks": None, "deltas_per_day": {}, "stars_per_day": None, "forks_per_day": None}
        if not rows:
            return out
        latest = rows[-1]
        out["latest_stars"], out["latest_forks"] = latest["stars"], latest["forks"]
        if len(rows) < 2:
            return out
        try:
            first_dt = datetime.fromisoformat(rows[0]["observed_at"].replace("Z", "+00:00"))
            last_dt = datetime.fromisoformat(rows[-1]["observed_at"].replace("Z", "+00:00"))
            days = (last_dt - first_dt).total_seconds() / 86400.0
        except (AttributeError, TypeError, ValueError, OverflowError):
            days = 0
        if days <= 0 or days > 36500:
            return out
        for key in ("stars", "forks"):
            a, b = rows[0].get(key), rows[-1].get(key)
            if isinstance(a, int) and isinstance(b, int):
                value = (b - a) / days
                if abs(value) <= 10**9:
                    out["deltas_per_day"][key] = round(value, 6)
        out["stars_per_day"] = out["deltas_per_day"].get("stars")
        out["forks_per_day"] = out["deltas_per_day"].get("forks")
        return out

    get_observation_trend = observation_trend

    def mark_candidate_unavailable(self, github_id):
        if isinstance(github_id, bool) or not isinstance(github_id, int) or github_id <= 0:
            raise ValueError("candidate identity must be positive")
        with self.transaction() as c:
            if c.execute("UPDATE candidates SET public=0,updated_at=? WHERE github_id=?", (_utc(), github_id)).rowcount != 1:
                raise KeyError(github_id)

    set_candidate_unavailable = mark_candidate_unavailable

    def start_source_run(self, source, *, started_at=None, data=None):
        source = _bounded_json(source, 120)
        payload = _bounded_health(data)
        with self.transaction() as c:
            cur = c.execute("INSERT INTO source_runs(source,started_at,status,data) VALUES(?,?,?,?)", (source, _utc(started_at), "running", _json(payload)))
            return cur.lastrowid

    def finish_source_run(self, run_id, status, data=None):
        if status not in {"success", "partial", "error"}: raise ValueError("invalid source run status")
        with self.transaction() as c:
            if c.execute("UPDATE source_runs SET status=?,data=? WHERE id=?", (status, _json(_bounded_health(data)), run_id)).rowcount != 1: raise KeyError(run_id)

    def list_source_runs(self, source=None):
        c = self._connect()
        try:
            rows = c.execute("SELECT * FROM source_runs WHERE source=? ORDER BY id" if source is not None else "SELECT * FROM source_runs ORDER BY id", (source,) if source is not None else ()).fetchall()
            return [{**dict(r), "data": json.loads(r["data"] or "{}")} for r in rows]
        finally:
            c.close()

    def get_source_cache(self, source):
        if not isinstance(source, str) or not re.fullmatch(r"(?:github|web):[0-9a-f]{64}", source):
            raise ValueError("invalid source cache key")
        c = self._connect()
        try:
            row = c.execute("SELECT * FROM source_cache WHERE source=?", (source,)).fetchone()
            if not row: return None
            return {**dict(row), "data": json.loads(row["data"] or "{}")} 
        finally:
            c.close()

    def save_source_cache(self, source, data, *, etag=None, last_modified=None):
        if not isinstance(source, str) or not re.fullmatch(r"(?:github|web):[0-9a-f]{64}", source):
            raise ValueError("invalid source cache key")
        payload = _bounded_json(data, 512 * 1024)
        etag = _safe_text(etag, 256); last_modified = _safe_text(last_modified, 128)
        with self.transaction() as c: c.execute("INSERT INTO source_cache(source,etag,last_modified,data,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET etag=excluded.etag,last_modified=excluded.last_modified,data=excluded.data,updated_at=excluded.updated_at", (source, etag, last_modified, _json(payload), _utc()))

    def upsert_lead(self, source, canonical_url, title, *, status="unverified", github_id=None, now=None):
        if not isinstance(source, str) or not _IDENT.fullmatch(source): raise ValueError("invalid lead source")
        if not isinstance(canonical_url, str) or not canonical_url.startswith("https://"): raise ValueError("invalid lead URL")
        title = _safe_text(title, 200) or "Untitled"
        if status not in {"unverified", "verified"}: raise ValueError("invalid lead status")
        if github_id is not None and (isinstance(github_id, bool) or not isinstance(github_id, int) or github_id <= 0): raise ValueError("invalid lead GitHub id")
        stamp = _bounded_utc(now); identity = _hash(canonical_url.encode("utf-8"))
        with self.transaction() as c:
            c.execute("INSERT INTO leads(url_hash,source,canonical_url,title,status,github_id,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(url_hash,source) DO UPDATE SET canonical_url=excluded.canonical_url,title=excluded.title,status=CASE WHEN leads.status='verified' AND excluded.status='unverified' THEN leads.status ELSE excluded.status END,github_id=CASE WHEN leads.status='verified' AND excluded.status='unverified' THEN leads.github_id ELSE excluded.github_id END,last_seen=excluded.last_seen", (identity, source, canonical_url, title, status, github_id, stamp, stamp))
        return identity

    def list_leads(self, source=None):
        c = self._connect()
        try:
            rows = c.execute("SELECT * FROM leads WHERE source=? ORDER BY last_seen DESC,url_hash" if source is not None else "SELECT * FROM leads ORDER BY last_seen DESC,url_hash", (source,) if source is not None else ()).fetchall()
            return [dict(row) for row in rows]
        finally: c.close()

    def save_evidence(self, github_id, *, kind, data, media, source, evaluated_commit=None, collected_at=None):
        if not isinstance(github_id, int) or isinstance(github_id, bool) or github_id <= 0: raise ValueError("candidate identity must be positive")
        valid_media = {
            "readme": {"text/plain", "text/markdown", "text/x-markdown"},
            "security": {"text/plain", "text/markdown", "text/x-markdown"},
            "license": {"text/plain", "text/markdown", "text/x-markdown"},
            "release": {"application/json"},
            "instruction": {"text/plain", "text/markdown", "text/x-markdown", "application/json"},
        }
        if kind not in _EVIDENCE_KINDS or media not in valid_media.get(kind, set()):
            raise ValueError("unsupported evidence kind or media")
        if not isinstance(data, (bytes, bytearray)) or len(data) > 64 * 1024: raise ValueError("evidence item exceeds 64 KiB")
        parsed = urlparse(source)
        if parsed.scheme != "https" or parsed.hostname != "api.github.com" or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.fragment: raise ValueError("source must be a canonical public GitHub API URL")
        if evaluated_commit is not None and (not isinstance(evaluated_commit, str) or not _COMMIT.fullmatch(evaluated_commit)): raise ValueError("evaluated commit must be a SHA")
        blob = bytes(data); sha = _hash(blob)
        with self.transaction() as c:
            candidate = c.execute("SELECT owner,name FROM candidates WHERE github_id=?", (github_id,)).fetchone()
            if not candidate: raise ValueError("unknown candidate")
            owner, name = candidate["owner"], candidate["name"]
            expected = f"/repos/{owner}/{name}"
            parts = parsed.path.split("/")
            query = __import__("urllib.parse", fromlist=["parse_qsl"]).parse_qsl(parsed.query, keep_blank_values=True)
            if any(ch in parsed.path + parsed.query for ch in ("%", "\\")) or ".." in parts or parsed.params:
                raise ValueError("ambiguous evidence source")
            if kind in {"readme", "license"}:
                allowed_path, allowed_query = expected + "/" + kind, [("ref", evaluated_commit)]
                if evaluated_commit is None: raise ValueError("commit required")
            elif kind == "security":
                allowed_path = None
                if evaluated_commit is None: raise ValueError("commit required")
                allowed_query = [("ref", evaluated_commit)]
                if not (parsed.path.startswith(expected + "/contents/") and parsed.path[len(expected + "/contents/"):] in {"SECURITY.md", ".github/SECURITY.md", "docs/SECURITY.md"}):
                    raise ValueError("invalid security source")
            elif kind == "instruction":
                if evaluated_commit is None: raise ValueError("commit required")
                item_path = parsed.path[len(expected + "/contents/"):] if parsed.path.startswith(expected + "/contents/") else ""
                if not _instruction_path_allowed(item_path) or query != [("ref", evaluated_commit)]: raise ValueError("invalid instruction source")
                allowed_path, allowed_query = parsed.path, [("ref", evaluated_commit)]
            else:
                if evaluated_commit is not None:
                    raise ValueError("release cannot be bound to a commit")
                allowed_path, allowed_query = expected + "/releases/latest", []
            if allowed_path is not None and parsed.path != allowed_path: raise ValueError("invalid evidence source")
            if query != allowed_query: raise ValueError("invalid evidence query")
            identity = evaluated_commit or "release:latest"
            digest = _hash((kind + "\0" + sha + "\0" + identity).encode())
            duplicate = c.execute("SELECT id FROM evidence WHERE github_id=? AND kind=? AND digest=?", (github_id, kind, digest)).fetchone()
            if duplicate: return duplicate[0]
            used = c.execute("SELECT COALESCE(SUM(length(data)),0) FROM evidence").fetchone()[0]
            candidate_used = c.execute("SELECT COALESCE(SUM(length(data)),0) FROM evidence WHERE github_id=?", (github_id,)).fetchone()[0]
            if len(blob) + candidate_used > 256 * 1024 or len(blob) + used > self.evidence_quota_bytes: raise EvidenceQuotaExceeded("evidence quota exceeded")
            cur = c.execute("INSERT INTO evidence(github_id,kind,digest,data,sha256,media,source,evaluated_commit,collected_at) VALUES(?,?,?,?,?,?,?,?,?)", (github_id, kind, digest, blob, sha, media, source, evaluated_commit, _utc(collected_at)))
            return cur.lastrowid

    def list_evidence(self, github_id=None):
        c = self._connect()
        try:
            rows = c.execute("SELECT id,github_id,kind,digest,data,sha256,media,source,evaluated_commit,collected_at FROM evidence WHERE github_id=? ORDER BY kind,digest" if github_id is not None else "SELECT id,github_id,kind,digest,data,sha256,media,source,evaluated_commit,collected_at FROM evidence ORDER BY github_id,kind,digest", (github_id,) if github_id is not None else ()).fetchall()
            return [dict(r) for r in rows]
        finally:
            c.close()

    def save_safety_report(self, candidate_id, evidence_digest, report):
        from .ecosystem_safety import validate_report
        if isinstance(candidate_id, bool) or not isinstance(candidate_id, int) or candidate_id <= 0: raise ValueError("candidate identity must be positive")
        if not isinstance(evidence_digest, str) or not _SHA256.fullmatch(evidence_digest): raise ValueError("invalid evidence digest")
        checked = validate_report(report)
        if checked["evidence_digest"] != evidence_digest: raise ValueError("report evidence digest mismatch")
        with self.transaction() as c:
            if not c.execute("SELECT 1 FROM candidates WHERE github_id=?", (candidate_id,)).fetchone(): raise ValueError("unknown candidate")
            c.execute("INSERT OR REPLACE INTO safety_reports(candidate_id,evidence_digest,ruleset_version,report_digest,report,created_at) VALUES(?,?,?,?,?,?)", (candidate_id, evidence_digest, checked["ruleset_version"], checked["report_digest"], _json(checked), _utc()))
        return checked["report_digest"]

    def get_safety_report(self, candidate_id, evidence_digest=None, ruleset_version=None):
        from .ecosystem_safety import validate_report
        c = self._connect()
        try:
            sql = "SELECT report FROM safety_reports WHERE candidate_id=?"; args = [candidate_id]
            if evidence_digest is not None: sql += " AND evidence_digest=?"; args.append(evidence_digest)
            if ruleset_version is not None: sql += " AND ruleset_version=?"; args.append(ruleset_version)
            sql += " ORDER BY created_at DESC LIMIT 1"
            row = c.execute(sql, args).fetchone()
            return validate_report(json.loads(row[0])) if row else None
        finally: c.close()

    def update_candidate_evidence_digest(self, github_id, digest):
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest): raise ValueError("evidence digest must be lowercase SHA-256")
        with self.transaction() as c:
            if c.execute("UPDATE candidates SET evidence_digest=?,updated_at=? WHERE github_id=?", (digest, _utc(), github_id)).rowcount != 1: raise KeyError(github_id)

    def save_assessment(self, github_id, manifest_digest, evidence_digest, assessment):
        if isinstance(github_id, bool) or not isinstance(github_id, int) or github_id <= 0:
            raise ValueError("candidate identity must be positive")
        with self.transaction() as c: c.execute("INSERT OR REPLACE INTO assessments VALUES(?,?,?,?,?,?)", (github_id, manifest_digest, evidence_digest, MATCHER_VERSION, _json(assessment), _utc()))

    def list_candidates(self):
        c = self._connect()
        try:
            return [{**dict(r), "stable_metadata": json.loads(r["stable_metadata"])} for r in c.execute("SELECT * FROM candidates ORDER BY name")]
        finally:
            c.close()

    def get_project(self, project_id):
        c = self._connect()
        try:
            row = c.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            return {**dict(row), "annotations": json.loads(row["annotations"])} if row else None
        finally: c.close()

    def get_candidate(self, github_id):
        c = self._connect()
        try:
            row = c.execute("SELECT * FROM candidates WHERE github_id=?", (github_id,)).fetchone()
            return {**dict(row), "stable_metadata": json.loads(row["stable_metadata"])} if row else None
        finally: c.close()

    def get_assessment(self, github_id, manifest_digest, evidence_digest):
        c = self._connect()
        try:
            row = c.execute("SELECT * FROM assessments WHERE github_id=? AND manifest_digest=? AND evidence_digest=? AND matcher_version=?", (github_id, manifest_digest, evidence_digest, MATCHER_VERSION)).fetchone()
            return {**dict(row), "data": json.loads(row["data"])} if row else None
        finally: c.close()

    def evidence_group(self, github_id, evaluated_commit=None):
        c = self._connect()
        try:
            sql = "SELECT id,github_id,kind,digest,data,sha256,media,source,evaluated_commit,collected_at FROM evidence WHERE github_id=?"
            args = [github_id]
            if evaluated_commit is not None: sql += " AND evaluated_commit=?"; args.append(evaluated_commit)
            rows = c.execute(sql + " ORDER BY kind,sha256", args).fetchall()
            return [dict(r) for r in rows]
        finally: c.close()

    def get_review(self, review_id):
        c = self._connect()
        try:
            row = c.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
            return dict(row) if row else None
        finally: c.close()

    def find_review_cache(self, cache_key):
        c = self._connect()
        try:
            row = c.execute("SELECT * FROM reviews WHERE cache_key=? AND status='reviewed' ORDER BY id DESC LIMIT 1", (cache_key,)).fetchone()
            return dict(row) if row else None
        finally: c.close()

    def finish_review(self, review_id, **values):
        if "status" in values and values["status"] not in {"pending", "running", "reviewed", "blocked", "cancelled", "abandoned", "error"}:
            raise ValueError("invalid review status")
        allowed = {"status", "provider", "model", "profile", "verdict", "report", "error", "raw_response_hash", "owner_pid", "cache_key", "attempt"}
        values = {k: v for k, v in values.items() if k in allowed}
        values["updated_at"] = _utc()
        with self.transaction() as c:
            assignments = ",".join(f"{k}=?" for k in values)
            if c.execute(f"UPDATE reviews SET {assignments} WHERE id=?", tuple(values.values()) + (review_id,)).rowcount != 1: raise KeyError(review_id)

    def create_review(self, **values):
        fields = "project_id github_id manifest_digest evidence_digest assessment_key attempt status provider model profile prompt_schema verdict report error raw_response_hash owner_pid created_at updated_at cache_key".split()
        data = {k: values.get(k) for k in fields}; data["attempt"] = data["attempt"] or _hash(os.urandom(16))[:16]; data["status"] = data["status"] or "pending"
        if data["status"] not in {"pending", "running", "reviewed", "blocked", "cancelled", "abandoned", "error"}:
            raise ValueError("invalid review status")
        data["created_at"] = data["created_at"] or _utc(); data["updated_at"] = data["updated_at"] or data["created_at"]
        with self.transaction() as c:
            cur = c.execute("INSERT INTO reviews(%s) VALUES(%s)" % (",".join(fields), ",".join("?" for _ in fields)), tuple(data[k] for k in fields)); return cur.lastrowid

    def add_decision(self, action, reason=None, project_id=None, github_id=None):
        with self.transaction() as c:
            cur = c.execute("INSERT INTO decisions(project_id,github_id,action,reason,created_at) VALUES(?,?,?,?,?)", (project_id, github_id, _safe_text(action) or "", _safe_text(reason), _utc())); return cur.lastrowid

    def list_decisions(self, *, project_id=None, github_id=None):
        c = self._connect()
        try:
            sql = "SELECT * FROM decisions"; args = []; where = []
            if project_id is not None: where.append("project_id=?"); args.append(project_id)
            if github_id is not None: where.append("github_id=?"); args.append(github_id)
            if where: sql += " WHERE " + " AND ".join(where)
            return [dict(r) for r in c.execute(sql + " ORDER BY id", args)]
        finally: c.close()

    def reserve_delivery(self, advisory_id, project_id, github_id, review_ids=None, data=None):
        if not isinstance(advisory_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", advisory_id):
            raise ValueError("invalid advisory id")
        if not isinstance(project_id, str) or not _IDENT.fullmatch(project_id):
            raise ValueError("invalid delivery project")
        if isinstance(github_id, bool) or not isinstance(github_id, int) or github_id <= 0:
            raise ValueError("invalid delivery candidate")
        payload = _bounded_json(data, 64 * 1024) if data is not None else None
        reviews = [int(x) for x in (review_ids or []) if isinstance(x, int) and not isinstance(x, bool) and x > 0][:16]
        with self.transaction() as c:
            row = c.execute("SELECT * FROM deliveries WHERE advisory_id=?", (advisory_id,)).fetchone()
            if row:
                if row["project_id"] != project_id or row["github_id"] != github_id:
                    raise ValueError("advisory identity conflicts with existing delivery")
                return dict(row)
            cur = c.execute("INSERT INTO deliveries(advisory_id,project_id,github_id,review_ids,status,data,created_at) VALUES(?,?,?,?,?,?,?)",
                             (advisory_id, project_id, github_id, _json(reviews), "queued", _json(payload) if payload is not None else None, _utc()))
            return dict(c.execute("SELECT * FROM deliveries WHERE id=?", (cur.lastrowid,)).fetchone())

    def get_delivery(self, advisory_id):
        c = self._connect()
        try:
            row = c.execute("SELECT * FROM deliveries WHERE advisory_id=?", (advisory_id,)).fetchone()
            if not row: return None
            result = dict(row)
            try: result["review_ids"] = json.loads(result["review_ids"] or "[]")
            except (TypeError, ValueError): result["review_ids"] = []
            try: result["data"] = json.loads(result["data"]) if result["data"] else None
            except (TypeError, ValueError): result["data"] = None
            return result
        finally: c.close()

    def list_deliveries(self, *, project_id=None, status=None):
        c = self._connect()
        try:
            where=[]; args=[]
            if project_id is not None: where.append("project_id=?"); args.append(project_id)
            if status is not None: where.append("status=?"); args.append(status)
            sql = "SELECT * FROM deliveries" + ((" WHERE " + " AND ".join(where)) if where else "") + " ORDER BY id"
            out=[]
            for row in c.execute(sql, args):
                item=dict(row)
                try: item["review_ids"] = json.loads(item["review_ids"] or "[]")
                except (TypeError, ValueError): item["review_ids"] = []
                try: item["data"] = json.loads(item["data"]) if item["data"] else None
                except (TypeError, ValueError): item["data"] = None
                out.append(item)
            return out
        finally: c.close()

    def update_delivery(self, advisory_id, status, *, data=None):
        if not isinstance(advisory_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", advisory_id): raise ValueError("invalid advisory id")
        if status not in {"queued", "delivered", "error", "acknowledged"}: raise ValueError("invalid delivery status")
        with self.transaction() as c:
            current = c.execute("SELECT status FROM deliveries WHERE advisory_id=?", (advisory_id,)).fetchone()
            if not current: raise KeyError(advisory_id)
            allowed = {"queued": {"queued", "delivered", "error"}, "error": {"queued", "delivered", "error"}, "delivered": {"delivered", "acknowledged"}, "acknowledged": {"acknowledged"}}
            if status not in allowed.get(current["status"], set()): raise ValueError("invalid delivery status transition")
            values = [status]
            sql = "UPDATE deliveries SET status=?"
            if data is not None: sql += ",data=?"; values.append(_json(_bounded_json(data, 64 * 1024)))
            sql += " WHERE advisory_id=?"; values.append(advisory_id)
            if c.execute(sql, values).rowcount != 1: raise KeyError(advisory_id)

    def complete_delivery(self, advisory_id, project_id, github_id, *, data=None, audit=False):
        """Atomically finalize a file delivery and its optional decision audit."""
        if not isinstance(advisory_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", advisory_id): raise ValueError("invalid advisory id")
        if not isinstance(project_id, str) or not _IDENT.fullmatch(project_id): raise ValueError("invalid delivery project")
        if isinstance(github_id, bool) or not isinstance(github_id, int) or github_id <= 0: raise ValueError("invalid delivery candidate")
        bounded = _bounded_json(data, 64 * 1024) if data is not None else None
        with self.transaction() as c:
            row = c.execute("SELECT project_id,github_id,status FROM deliveries WHERE advisory_id=?", (advisory_id,)).fetchone()
            if not row: raise KeyError(advisory_id)
            if row["project_id"] != project_id or row["github_id"] != github_id: raise ValueError("advisory identity conflicts with existing delivery")
            if row["status"] not in {"queued", "error", "delivered"}: raise ValueError("invalid delivery status transition")
            values = ["delivered"]
            sql = "UPDATE deliveries SET status=?"
            if data is not None: sql += ",data=?"; values.append(_json(bounded))
            sql += " WHERE advisory_id=?"; values.append(advisory_id)
            if c.execute(sql, values).rowcount != 1: raise KeyError(advisory_id)
            if audit:
                reason = f"explicit advisory delivery: {advisory_id}"
                if not c.execute("SELECT 1 FROM decisions WHERE project_id=? AND github_id=? AND action=? AND reason=? LIMIT 1", (project_id, github_id, "send_to_project", reason)).fetchone():
                    c.execute("INSERT INTO decisions(project_id,github_id,action,reason,created_at) VALUES(?,?,?,?,?)", (project_id, github_id, "send_to_project", reason, _utc()))

    def list_reviews(self, *, reconcile=True):
        """List reviews, optionally reconciling dead running owners.

        Reconciliation remains the default for existing deep-review callers.
        Read-only service status/list requests pass ``reconcile=False`` so
        observing the radar cannot mutate review state.
        """
        if not reconcile:
            c = self._connect()
            try:
                return [dict(r) for r in c.execute("SELECT * FROM reviews ORDER BY id")]
            finally:
                c.close()
        with self.transaction() as c:
            rows = c.execute("SELECT * FROM reviews ORDER BY id").fetchall()
            for row in rows:
                if row["status"] == "running" and row["owner_pid"] and not _pid_alive(row["owner_pid"]): c.execute("UPDATE reviews SET status='abandoned',updated_at=?,error=? WHERE id=?", (_utc(), "owner process is no longer alive", row["id"]))
            return [dict(r) for r in c.execute("SELECT * FROM reviews ORDER BY id")]

def _pid_alive(pid):
    try: os.kill(int(pid), 0); return True
    except (OSError, ValueError): return False

def _valid_timestamp(value):
    if not isinstance(value, str) or len(value) > 40 or any(ord(c) < 32 for c in value): return False
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.tzinfo is not None and 1970 <= dt.year <= 2100
    except (TypeError, ValueError): return False

def _bounded_json(value, limit=8192):
    if isinstance(value, str):
        value = _safe_text(value, limit) or ""
    try: raw = _json(value)
    except Exception: return {}
    if len(raw.encode()) > limit: return {}
    def clean(v, depth=0):
        if depth > 5: return None
        if isinstance(v, dict): return {str(k)[:80]: clean(x, depth + 1) for k, x in list(v.items())[:64] if isinstance(k, str)}
        if isinstance(v, list): return [clean(x, depth + 1) for x in v[:64]]
        if isinstance(v, (str, int, float, bool)) or v is None: return v if not isinstance(v, str) else (_safe_text(v, 512) or "")
        return None
    result = clean(value)
    try: return result if len(_json(result).encode()) <= limit else {}
    except Exception: return {}

def _bounded_health(value):
    result = _bounded_json(value, 4096)
    if not isinstance(result, dict): return {}
    # Health is a deliberately tiny schema, never a transport/debug dump.
    allowed = {"status", "error", "authentication", "rate_limit"}
    result = {k: v for k, v in result.items() if k in allowed}
    if isinstance(result.get("rate_limit"), dict):
        result["rate_limit"] = {k: v for k, v in result["rate_limit"].items() if k in {"x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset"}}
    return result

def normalize_annotations(annotations):
    annotations = annotations if isinstance(annotations, dict) else {}; out = {}
    for key in ("purpose", "interests", "ignored_categories", "supported_platforms", "constraints", "deliberate_exclusions"):
        value = _safe_text(annotations.get(key), 500) if key == "purpose" else _strings(annotations.get(key))
        if value or key != "purpose": out[key] = value
    return out

def _read(path):
    try:
        st = os.lstat(path)
        if os.path.islink(path) or not os.path.isfile(path) or st.st_size > MAX_FILE: return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0); fd = os.open(path, flags)
        try:
            fst = os.fstat(fd)
            if not (fst.st_mode & 0o170000) == 0o100000: return None
            chunks = []; total = 0
            while total <= MAX_FILE:
                chunk = os.read(fd, min(65536, MAX_FILE + 1 - total))
                if not chunk: return b"".join(chunks)
                chunks.append(chunk); total += len(chunk)
                if total > MAX_FILE: return None
        finally:
            try: os.close(fd)
            except Exception: pass
    except OSError: return None

def _source(path, category, data): return {"path": path, "category": category, "sha256": _hash(data)}
def _dep(name, constraint, ecosystem):
    name = _safe_text(name, 128); constraint = _safe_text(constraint, 80) or ""
    if not name or not constraint or any(x in constraint for x in ("/", "\\", "@", "://")): return None
    return {"name": name, "constraint": constraint, "ecosystem": ecosystem}

def _python_dep(value):
    if not isinstance(value, str): return None
    if any(x in value.lower() for x in (" @ ", "http:", "https:", "git+", "file:", "/", "\\")): return None
    m = re.fullmatch(r"\s*([A-Za-z0-9][A-Za-z0-9_.-]{0,127})(?:\s*(.*))?", value)
    return _dep(m.group(1), m.group(2) or "*", "python") if m else None

def _npm_dep(name, value):
    if not isinstance(name, str) or not isinstance(value, str) or not re.fullmatch(r"(?:@[A-Za-z0-9_.-]+/)?[A-Za-z0-9_.-]+", name): return None
    if any(x in value.lower() for x in ("file:", "git", "http:", "https:", "\\", "/", "@")) or not _NPM_CONSTRAINT.fullmatch(value.strip()): return None
    return _dep(name, value, "javascript")

def _cargo_dep(name, value):
    version = value if isinstance(value, str) else value.get("version") if isinstance(value, dict) else None
    if isinstance(value, dict) and set(value) - {"version"}: return None
    return _dep(name, version, "rust") if isinstance(version, str) and _SEMVER.fullmatch(version.strip()) else None

def _parse_toml(path, data, kind):
    import tomllib
    try: obj = tomllib.loads(data.decode("utf-8"))
    except Exception: return {}, ["malformed structured file"]
    out = {}
    if kind == "pyproject":
        p = obj.get("project", {})
        if isinstance(p.get("name"), str) and _IDENT.fullmatch(p["name"]): out["name"] = p["name"]
        if _valid_version_constraint(p.get("requires-python")): out["requires-python"] = p["requires-python"].strip()
        out["dependencies"] = [d for x in p.get("dependencies", []) if (d := _python_dep(x))][:MAX_ITEMS]
    elif kind == "cargo":
        p = obj.get("package", {})
        if isinstance(p.get("name"), str) and _IDENT.fullmatch(p["name"]): out["name"] = p["name"]
        if _valid_version_constraint(p.get("rust-version")): out["rust-version"] = p["rust-version"].strip()
        out["dependencies"] = [d for n,v in obj.get("dependencies", {}).items() if (d := _cargo_dep(n,v))][:MAX_ITEMS]
    elif kind == "tinkertom":
        for key in ("provider", "rubber_duck_profile"):
            if isinstance(obj.get(key), str) and _IDENT.fullmatch(obj[key]): out[key] = obj[key]
        for key in ("beads", "delegate_coding", "rubber_duck"):
            if isinstance(obj.get(key), bool): out[key] = obj[key]
        for key,value in obj.items():
            if key.endswith("_model") and isinstance(value, str) and _IDENT.fullmatch(value): out[key] = value
    return out, []

def _package(data):
    try: obj = json.loads(data)
    except Exception: return {}, ["malformed structured file"]
    out = {"name": obj["name"]} if isinstance(obj.get("name"), str) and _IDENT.fullmatch(obj["name"]) else {}; deps=[]
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        values = obj.get(section, {})
        if isinstance(values, dict): deps.extend(d for n,v in values.items() if (d := _npm_dep(n,v)))
    out["dependencies"] = deps[:MAX_ITEMS]; return out, []

def _gomod(data):
    out = {}; lines = data.decode("utf-8", "replace").splitlines(); in_require = False
    for line in lines:
        s = line.split("//", 1)[0].strip()
        if not s or s.startswith("replace ") or s.startswith("replace ("):
            continue
        m = re.match(r"module\s+([^\s]+)$", s)
        if m and _GO_MOD.fullmatch(m.group(1)):
            out["module"] = m.group(1)
        if s == "require (":
            in_require = True
            continue
        if in_require and s == ")":
            in_require = False
            continue
        declaration = s[8:].strip() if s.startswith("require ") else s if in_require else ""
        bits = declaration.split()
        if len(bits) >= 2 and _GO_MOD.fullmatch(bits[0]) and not any(x in bits[1] for x in ("/", "\\", "://", "@")):
            if (d := _dep(bits[0], bits[1], "go")):
                out.setdefault("dependencies", []).append(d)
    return out, []

def _requirements(data):
    deps=[]
    for line in data.decode("utf-8", "replace").splitlines():
        line=line.split("#",1)[0].strip()
        if not line or line.startswith(("-", "http://", "https://", "git+", ".", "/")): continue
        if (d:=_python_dep(line)): deps.append(d)
    return {"dependencies":deps[:MAX_ITEMS]}, []

def _mcp(data):
    try: obj=json.loads(data); servers=obj.get("mcpServers",obj.get("servers",{})); result=[]
    except Exception: return {}, ["malformed structured file"]
    for name,value in servers.items() if isinstance(servers,dict) else []:
        if isinstance(name,str) and _IDENT.fullmatch(name): result.append({"name":name,"transport":"stdio" if isinstance(value,dict) and "command" in value else "http" if isinstance(value,dict) and ("url" in value or "uri" in value) else "unknown"})
    return {"servers":result[:MAX_ITEMS]}, []

def _ordinary(path): return path.is_file() and not path.is_symlink()
def _skills(root):
    out=[]
    for base in (root/".codex"/"skills", root/".claude"/"skills"):
        if base.is_dir() and not base.is_symlink():
            for d in base.iterdir():
                p=d/"SKILL.md"
                if d.is_dir() and not d.is_symlink() and _SKILL_NAME.fullmatch(d.name) and _ordinary(p) and (data := _read(p)) is not None: out.append({"name": d.name, "sha256": _hash(data)})
    return out[:MAX_ITEMS]

def _remote(root):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        match = re.search(
            r"github\.com[/:]([^/ :]+?)/([^/#]+?)(?:\.git)?$",
            result.stdout.strip(),
            re.IGNORECASE,
        )
        if not match:
            return None
        owner, name = match.groups()
        if not _GITHUB_OWNER.fullmatch(owner) or not _GITHUB_NAME.fullmatch(name):
            return None
        return {"host": "github.com", "owner": owner, "name": name}
    except Exception:
        return None

def collect_manifest(project_path, annotations, *, now=None):
    root = Path(project_path).expanduser()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("project path must be a non-symlink directory")
    root = root.resolve(); warnings=[]; detected={"dependencies":[],"files":{}}; sources=[]
    def add(name, category, parser):
        path=root/name; data=_read(path)
        if data is None:
            if path.exists() and not path.is_symlink(): warnings.append(f"unreadable or oversized {name}")
            return
        value,parser_warnings=parser(data); warnings.extend(f"{name}: {w}" for w in parser_warnings); detected["files"][name]=value; detected["dependencies"].extend(value.get("dependencies",[]) if isinstance(value,dict) else []); sources.append(_source(name,category,data))
    add("pyproject.toml","python",lambda b:_parse_toml("pyproject.toml",b,"pyproject")); add("Cargo.toml","rust",lambda b:_parse_toml("Cargo.toml",b,"cargo")); add("tinkertom.toml","config",lambda b:_parse_toml("tinkertom.toml",b,"tinkertom")); add("package.json","javascript",_package); add("go.mod","go",_gomod)
    for path in sorted(root.glob("requirements*.txt")):
        if path.parent==root and _ordinary(path): add(path.name,"python",_requirements)
    add(".mcp.json","mcp",_mcp); add("mcp.json","mcp",_mcp)
    unique={}
    for d in detected["dependencies"]:
        key=(d.get("ecosystem"),d.get("name"))
        if key and key not in unique: unique[key]={"name":d["name"],"ecosystem":d["ecosystem"],"constraint":d.get("constraint", "*")}
        elif key and d.get("constraint") and d.get("constraint") != unique[key].get("constraint"):
            unique[key]["constraint"] = ", ".join(sorted({unique[key].get("constraint", "*"), d["constraint"]}))[:80]
    detected["dependencies"]=sorted(unique.values(),key=lambda d:(d["ecosystem"],d["name"])); detected["skills"]=_skills(root)
    identity={"name":_safe_text(root.name) or "project"}; remote=_remote(root)
    if remote: identity["repository"]=remote
    return {"schema":"tinkertom.project-capabilities","version":1,"generated_at":_bounded_utc(now),"project":identity,"annotations":normalize_annotations(annotations),"detected":detected,"sources":sources,"warnings":warnings}

def semantic_manifest_view(manifest):
    detected = manifest.get("detected", {}) if isinstance(manifest, dict) else {}
    files = detected.get("files", {}) if isinstance(detected, dict) else {}
    deps = detected.get("dependencies", []) if isinstance(detected, dict) else []
    skills = detected.get("skills", []) if isinstance(detected, dict) else []
    families = []
    for family, filenames in {"python": ("pyproject.toml",), "javascript": ("package.json",), "rust": ("Cargo.toml",), "go": ("go.mod",)}.items():
        if any(name in files for name in filenames) or family == "python" and any(name.startswith("requirements") and name.endswith(".txt") for name in files):
            families.append(family)
    config = files.get("tinkertom.toml", {})
    config_keys = {"provider", "rubber_duck_profile", "permissions", "rtk", "headroom", "claude_hook", "delegate_coding", "rubber_duck"}
    config_view = {key: value for key, value in config.items() if key in config_keys or key.endswith("_model")} if isinstance(config, dict) else {}
    mcp_servers = []
    for filename in (".mcp.json", "mcp.json"):
        data = files.get(filename, {})
        if isinstance(data, dict):
            mcp_servers.extend({"name": server.get("name"), "transport": server.get("transport")} for server in data.get("servers", []) if isinstance(server, dict))
    project = manifest.get("project", {}) if isinstance(manifest.get("project", {}), dict) else {}
    identity = {k: project.get(k) for k in ("name", "repository") if project.get(k) is not None}
    return {"project": identity, "annotations": normalize_annotations(manifest.get("annotations", {})),
            "dependencies": sorted([{k: d.get(k) for k in ("name", "ecosystem", "constraint")} for d in deps if isinstance(d, dict) and d.get("name") and d.get("ecosystem")], key=lambda d: (d["ecosystem"], d["name"], d.get("constraint") or "")),
            "skills": sorted([{k: s.get(k) for k in ("name", "sha256")} for s in skills if isinstance(s, dict) and s.get("name")], key=lambda s: s["name"]),
            "families": sorted(families), "config": config_view,
            "mcp_servers": sorted(mcp_servers, key=lambda s: (s["name"], s["transport"]))}


def semantic_manifest_digest(manifest):
    return _hash(_json(semantic_manifest_view(manifest)).encode())

def build_sbom(manifest):
    deps = (manifest.get("detected", {}) or {}).get("dependencies", []) if isinstance(manifest, dict) else []
    types = {"python":"pypi", "javascript":"npm", "rust":"cargo", "go":"golang"}; components=[]
    for dep in deps[:MAX_ITEMS]:
        if not isinstance(dep, dict) or not isinstance(dep.get("name"), str): continue
        name, eco = dep["name"], dep.get("ecosystem"); typ=types.get(eco)
        if not typ: continue
        constraint=str(dep.get("constraint") or "*")[:80]
        version = constraint.strip()
        exact_match = re.fullmatch(r"v?(?:\d+)(?:\.\d+){0,3}(?:[-+][0-9A-Za-z.-]+)?", version)
        exact = bool(exact_match)
        normalized_version = version[1:] if exact and version.startswith("v") else version
        # The ref is intentionally opaque: names and constraints can contain
        # sensitive/arbitrary text and must never become identifiers.
        ref = "tinkertom:" + _hash(_json({"ecosystem": eco, "name": name, "constraint": constraint}).encode())[:32]
        comp={"type":"library","bom-ref":ref,"name":name,"scope":"required",
              "properties":[{"name":"tinkertom:ecosystem","value":str(eco)}]}
        if exact:
            comp["version"] = normalized_version
            # Keep namespace/path separators structural, but encode reserved
            # package-name characters (notably npm's scoped-name @).
            comp["purl"] = f"pkg:{typ}/{quote(name, safe='/._~-')}@{quote(normalized_version, safe='.-_~')}"
            comp["properties"].append({"name":"tinkertom:resolved","value":"true"})
        else:
            comp["properties"].extend([{"name":"tinkertom:constraint","value":constraint}, {"name":"tinkertom:resolved","value":"false"}])
        components.append(comp)
    components.sort(key=lambda c:(c["type"],c["name"],c.get("version", ""),c["bom-ref"])); unique=[]; seen=set()
    for component in components:
        key=_json(component)
        if key not in seen: seen.add(key); unique.append(component)
    return {"bomFormat":"CycloneDX","specVersion":"1.6","version":1,"components":unique}

def _tokens(value):
    raw = set(re.findall(r"[a-z0-9][a-z0-9_.+#/-]{0,40}", str(value).lower()))
    return raw | {part for token in raw for part in re.split(r"[-_]", token) if part}
_MATCH_STOPWORDS = frozenset("a an and application are build for from in of on or project the to tool tools use with".split())

def _meaningful_tokens(value):
    return {token for token in _tokens(value) if token not in _MATCH_STOPWORDS}

def _normalized_phrase(value):
    if not isinstance(value, str): return ""
    return " ".join(re.sub(r"[-_]", " ", value.casefold()).split())

def _deliberate_exclusion_data(values):
    phrases = []
    for value in values if isinstance(values, list) else [values]:
        phrase = _normalized_phrase(value)
        if phrase and phrase not in phrases and _meaningful_tokens(phrase): phrases.append(phrase)
    return phrases
_LANGUAGE_ALIASES = {"py": "python", "python3": "python", "js": "javascript", "node": "javascript", "nodejs": "javascript", "ts": "typescript", "golang": "go", "rs": "rust", "csharp": "c#", "cs": "c#", "cplusplus": "c++", "cpp": "c++"}
_LANGUAGE_FAMILIES = {"r", "c", "python", "javascript", "typescript", "rust", "go", "java", "kotlin", "c#", "c++", "ruby", "php", "swift", "scala", "elixir", "dart", "shell"}

def _normalized_languages(*values):
    out = []
    for value in values:
        items = value if isinstance(value, list) else [value]
        for item in items[:MAX_ITEMS]:
            if not isinstance(item, str): continue
            item = " ".join(item.split()).strip().casefold()
            if not item or not _LANGUAGE.fullmatch(item): continue
            item = _LANGUAGE_ALIASES.get(item, item)
            if item not in out: out.append(item)
    return sorted(out)

def _project_languages(manifest):
    detected = manifest.get("detected", {}) if isinstance(manifest, dict) else {}
    languages = list(semantic_manifest_view(manifest).get("families", []))
    explicit = detected.get("families", []) if isinstance(detected, dict) else []
    if isinstance(explicit, list):
        languages.extend(value for value in explicit[:MAX_ITEMS] if isinstance(value, str) and _LANGUAGE_ALIASES.get(value.casefold(), value.casefold()) in _LANGUAGE_FAMILIES)
    for dependency in detected.get("dependencies", []) if isinstance(detected, dict) else []:
        if isinstance(dependency, dict) and dependency.get("ecosystem") in {"python", "javascript", "rust", "go"}: languages.append(dependency["ecosystem"])
    return _normalized_languages(languages)

def deterministic_match(manifest,candidate,evidence_summary=None):
    a=manifest.get("annotations",{})
    terms=_meaningful_tokens([a.get("purpose",""),a.get("interests",[]),manifest.get("detected",{}).get("dependencies",[])])
    ct=_tokens([candidate.get("name",""),candidate.get("description",""),candidate.get("topics",[]),candidate.get("language",""),candidate.get("platforms",[])])
    if isinstance(evidence_summary, dict):
        ct |= _tokens([evidence_summary.get("topics",[]), evidence_summary.get("languages",[]), evidence_summary.get("platforms",[])])
    matched=sorted((terms&ct) - _MATCH_STOPWORDS)
    deliberate=_deliberate_exclusion_data(a.get("deliberate_exclusions",[]))
    ignored=_meaningful_tokens(a.get("ignored_categories",[])) | {phrase for phrase in deliberate if len(_meaningful_tokens(phrase)) == 1}
    candidate_text=_normalized_phrase(" ".join(str(value) for value in [candidate.get("name",""), candidate.get("description",""), candidate.get("topics",[]), candidate.get("language",""), candidate.get("platforms",[])]))
    candidate_meaningful=_meaningful_tokens(candidate_text)
    suppressed=sorted(ignored & candidate_meaningful)
    for phrase in deliberate:
        phrase_tokens=_meaningful_tokens(phrase)
        phrase_present = re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", candidate_text) is not None
        if phrase_present or len(phrase_tokens & candidate_meaningful) >= 2: suppressed.append(phrase)
    suppressed=sorted(set(suppressed))
    wanted = {value.lower() for value in _strings(a.get("supported_platforms"))}
    got = {value.lower() for value in _strings(candidate.get("platforms"))}
    platform_conflict = bool(wanted and got and wanted.isdisjoint(got))
    project_languages = _project_languages(manifest)
    candidate_languages = _normalized_languages(candidate.get("language"), candidate.get("languages"))
    language_overlap = sorted(set(project_languages) & set(candidate_languages))
    language_mismatch = bool(project_languages and candidate_languages and not language_overlap)
    unknown_platform = not wanted or not got
    unknown_license = not _safe_text(candidate.get("license"))
    license_conflict = bool(not unknown_license and _meaningful_tokens(candidate.get("license")) & ignored)
    conflicts = sorted(set(suppressed) | ({"platform"} if platform_conflict else set()) | ({"license"} if license_conflict else set()))
    missing = (["license"] if unknown_license else []) + (["platform"] if unknown_platform else [])
    score = min(1.0, len(matched) / max(3, len(terms))) if terms else 0.0
    blocked = bool(suppressed or platform_conflict or license_conflict)
    reasons = [f"matched interest term: {term}" for term in matched]
    if platform_conflict:
        reasons.append("candidate platforms do not overlap supported platforms")
    if license_conflict:
        reasons.append("license conflicts with exclusions")
    if unknown_platform:
        reasons.append("platform context is incomplete")
    if unknown_license:
        reasons.append("license context is missing")
    if language_mismatch:
        reasons.append("candidate languages differ; consider a separate service/CLI boundary or architecture-only inspiration")
    suppression_reasons = []
    if suppressed:
        suppression_reasons.append("ignored category or deliberate exclusion")
    if platform_conflict:
        suppression_reasons.append("platform conflict")
    if license_conflict:
        suppression_reasons.append("license exclusion collision")
    language_flags = ["gap"] if language_mismatch else ["compatible"] if language_overlap else ["unknown"]
    integration_guidance = ["separate service/CLI boundary or architecture-only inspiration"] if language_mismatch else []
    return {"matcher_version": MATCHER_VERSION, "relevance_score": 0.0 if blocked else round(score, 4), "matched_terms": matched, "likely_benefits": matched[:8], "likely_risks": conflicts + (["language_integration"] if language_mismatch else []) + missing, "reasons": reasons, "overlap": matched, "conflicts": conflicts, "missing_context": missing, "platform_flags": ["conflict"] if platform_conflict else (["unknown"] if unknown_platform else sorted(got)), "license_flags": ["conflict"] if license_conflict else (["unknown"] if unknown_license else [_safe_text(candidate.get("license")).lower()]), "language_flags": language_flags, "project_languages": project_languages, "candidate_languages": candidate_languages, "language_overlap": language_overlap, "integration_guidance": integration_guidance, "confidence": "high" if matched and not (missing or blocked) else "medium" if matched else "low", "suppressed": bool(suppressed), "suppression_reasons": suppression_reasons}

def assessment_cache_key(github_id, manifest_digest=None, evidence_digest=None):
    # Keep the historical two-argument formatter readable for old persisted
    # callers; all database access uses the identity-bearing form below.
    if evidence_digest is None:
        return f"{MATCHER_VERSION}:{github_id}:{manifest_digest}"
    if isinstance(github_id, bool) or not isinstance(github_id, int) or github_id <= 0:
        raise ValueError("candidate identity must be positive")
    return f"{MATCHER_VERSION}:{github_id}:{manifest_digest}:{evidence_digest}"

def review_currency_key(assessment, manifest_digest, evidence_digest, safety_identity, prompt_schema=REVIEW_PROMPT_SCHEMA):
    """Return the route- and time-independent identity of a review assessment."""
    if not isinstance(assessment, dict) or len(assessment) > MAX_ITEMS:
        raise ValueError("assessment must be a bounded object")
    if not isinstance(manifest_digest, str) or not _SHA256.fullmatch(manifest_digest):
        raise ValueError("invalid manifest digest")
    if not isinstance(evidence_digest, str) or not _EVIDENCE_DIGEST.fullmatch(evidence_digest):
        raise ValueError("invalid evidence digest")
    if not isinstance(prompt_schema, str) or not prompt_schema or len(prompt_schema) > 128:
        raise ValueError("invalid prompt schema")
    if not isinstance(safety_identity, dict) or set(safety_identity) != {"ruleset_version", "report_digest"}:
        raise ValueError("invalid safety identity")
    ruleset = safety_identity["ruleset_version"]
    report_digest = safety_identity["report_digest"]
    if not isinstance(ruleset, str) or not ruleset or len(ruleset) > 128:
        raise ValueError("invalid safety ruleset")
    if not isinstance(report_digest, str) or not (report_digest == "" or _SHA256.fullmatch(report_digest)):
        raise ValueError("invalid safety report digest")
    payload = {"assessment": assessment, "evidence_digest": evidence_digest,
               "manifest_digest": manifest_digest, "matcher_version": MATCHER_VERSION,
               "prompt_schema": prompt_schema, "safety": {"report_digest": report_digest, "ruleset_version": ruleset}}
    return f"review-currency-v{REVIEW_CURRENCY_VERSION}:{_hash(_json(payload).encode())}"
