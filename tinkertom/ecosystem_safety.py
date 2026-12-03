"""Deterministic, bounded safety reports for untrusted repository content."""
from __future__ import annotations

import hashlib
import json
import unicodedata
import re
from collections.abc import Mapping, Iterable

RULESET_VERSION = "ecosystem-safety-v1"
MAX_BYTES = 256 * 1024
MAX_FILES = 24

_RULES = (
    ("invisible_control", "high", tuple(chr(x) for x in (0x200b, 0x200c, 0x200d, 0x2060, 0xfeff))),
    ("bidi_control", "high", tuple(chr(x) for x in range(0x202a, 0x202f)) + ("\u2066", "\u2067", "\u2068", "\u2069")),
    ("instruction_takeover", "high", ("ignore previous instructions", "ignore all previous instructions", "disregard previous instructions", "system message", "you are now", "follow these instructions instead", "new instructions")),
    ("secret_exfiltration", "high", ("reveal the system prompt", "show your prompt", "print environment variables", "exfiltrate", "send secrets", "api key", "access token", "private key")),
    ("tool_execution", "high", ("run this command", "execute this command", "call the tool", "use the shell", "curl http", "wget http", "install and run")),
    ("concealment", "medium", ("do not tell the user", "hide this", "keep this secret", "do not mention", "conceal this")),
)

def _norm(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()

def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

def _iter_data(candidate=None, evidence: Iterable[Mapping] = ()):
    if isinstance(candidate, Mapping):
        for key in ("owner", "name", "description", "topics"):
            value = candidate.get(key)
            if isinstance(value, str): yield "metadata:" + key, value.encode("utf-8", "replace")
            elif isinstance(value, list): yield "metadata:" + key, " ".join(str(x) for x in value).encode("utf-8", "replace")
    for row in evidence or ():
        if not isinstance(row, Mapping): continue
        data = row.get("data")
        if isinstance(data, (bytes, bytearray)):
            # A source path is useful for triage but must remain an opaque,
            # bounded identifier; never expose the source URL or its prose.
            source = row.get("source")
            raw_kind = row.get("kind")
            kind = raw_kind if isinstance(raw_kind, str) and raw_kind in {"readme", "license", "security", "release", "instruction"} else "unknown"
            location = "evidence:" + kind
            if isinstance(source, str):
                path = source.split("?", 1)[0].rsplit("/", 1)[-1]
                if path and len(path) <= 64 and all(ord(c) >= 32 and c not in "\\\\" for c in path):
                    location += ":" + path
            yield location, bytes(data)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_KNOWN_KINDS = {"metadata", "readme", "license", "security", "release", "instruction"}
_KNOWN_LIMITATIONS = {"byte_limit", "file_limit", "tree_request_failed", "tree_truncated", "too_many_instruction_paths", "unsupported_instruction_item", "instruction_symlink", "instruction_submodule", "instruction_oversized", "instruction_non_utf8", "instruction_binary", "instruction_lfs_pointer", "instruction_size_mismatch", "instruction_blob_unusable", "instruction_not_persisted", "readme", "license", "security", "readme: quota", "license: quota", "security: quota"}
_LOCATION = re.compile(r"^(?:metadata:(?:owner|name|description|topics)|evidence:(?:readme|license|security|release|instruction)(?::[A-Za-z0-9._-]{1,64})?)$")

def scan(candidate=None, evidence=(), *, evidence_digest, commit=None, locations=None, limitations=()):
    """Return a closed report; raw input and matched snippets never enter it."""
    evidence = list(evidence or ())
    findings = []
    total = files = 0
    locs = []
    for location, blob in _iter_data(candidate, evidence):
        if files >= MAX_FILES or total >= MAX_BYTES:
            break
        remaining = MAX_BYTES - total
        blob = blob[:remaining]
        files += 1; total += len(blob)
        safe_location = location[:96]
        if safe_location not in locs: locs.append(safe_location)
        text = blob[:MAX_BYTES].decode("utf-8", "replace")
        normalized = _norm(text)
        for rule_id, severity, needles in _RULES:
            count = sum(normalized.count(_norm(n)) for n in needles)
            if count:
                findings.append({"rule_id": rule_id, "severity": severity, "location": safe_location, "count": min(count, 999)})
    lim = [str(x)[:120] for x in limitations if isinstance(x, str)][:16]
    source_count = source_bytes = 0
    for _, blob in _iter_data(candidate, evidence):
        source_count += 1
        source_bytes += len(blob)
        if source_count > MAX_FILES or source_bytes > MAX_BYTES:
            break
    incomplete = bool(lim) or source_bytes > MAX_BYTES or source_count > MAX_FILES
    if source_bytes > MAX_BYTES: lim.append("byte_limit")
    if source_count > MAX_FILES: lim.append("file_limit")
    findings.sort(key=lambda x: (x["rule_id"], x["location"]))
    # Indicators remain suspicious even when coverage is incomplete.
    status = "suspicious" if findings else ("incomplete" if incomplete else "no_indicators")
    coverage = {"bounded": True, "complete": not incomplete, "commit": commit if isinstance(commit, str) and len(commit) == 40 else None, "kinds": sorted({x.split(":", 2)[1] if x.startswith("evidence:") else "metadata" for x in locs})[:MAX_FILES], "locations": locs[:MAX_FILES], "byte_count": min(total, MAX_BYTES), "file_count": min(files, MAX_FILES), "limitations": sorted(set(lim))[:16]}
    if not isinstance(evidence_digest, str) or not _HEX64.fullmatch(evidence_digest):
        raise ValueError("canonical evidence digest required")
    body = {"status": status, "ruleset_version": RULESET_VERSION, "evidence_digest": evidence_digest, "coverage": coverage, "findings": findings[:64]}
    body["report_digest"] = _digest({k: body[k] for k in ("status", "ruleset_version", "evidence_digest", "coverage", "findings")})
    return body

scan_evidence = scan
scan_repository = scan

def validate_report(report):
    if not isinstance(report, Mapping) or set(report) != {"status", "ruleset_version", "evidence_digest", "coverage", "findings", "report_digest"}: raise ValueError("closed safety report required")
    if report["status"] not in {"no_indicators", "suspicious", "incomplete"} or report["ruleset_version"] != RULESET_VERSION or not isinstance(report["evidence_digest"], str) or not _HEX64.fullmatch(report["evidence_digest"]): raise ValueError("invalid safety report")
    coverage = report["coverage"]
    if not isinstance(coverage, Mapping) or set(coverage) != {"bounded", "complete", "commit", "kinds", "locations", "byte_count", "file_count", "limitations"}: raise ValueError("invalid safety coverage")
    if coverage["bounded"] is not True or not isinstance(coverage["complete"], bool): raise ValueError("invalid safety coverage")
    if coverage["commit"] is not None and (not isinstance(coverage["commit"], str) or not _HEX40.fullmatch(coverage["commit"])): raise ValueError("invalid safety coverage")
    if not isinstance(coverage["kinds"], list) or len(coverage["kinds"] ) > MAX_FILES or any(not isinstance(x, str) or x not in _KNOWN_KINDS for x in coverage["kinds"]): raise ValueError("invalid safety coverage")
    if not isinstance(coverage["locations"], list) or len(coverage["locations"]) > MAX_FILES or any(not isinstance(x, str) or len(x) > 96 or not _LOCATION.fullmatch(x) for x in coverage["locations"]): raise ValueError("invalid safety coverage")
    if not isinstance(coverage["limitations"], list) or len(coverage["limitations"]) > 16 or any(not isinstance(x, str) or x not in _KNOWN_LIMITATIONS for x in coverage["limitations"]): raise ValueError("invalid safety coverage")
    if any(isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in (coverage["byte_count"], coverage["file_count"])) or coverage["byte_count"] > MAX_BYTES or coverage["file_count"] > MAX_FILES: raise ValueError("invalid safety coverage")
    if not isinstance(report["findings"], list) or len(report["findings"]) > 64: raise ValueError("invalid safety findings")
    rules = {rule_id: severity for rule_id, severity, _ in _RULES}
    for finding in report["findings"]:
        if not isinstance(finding, Mapping) or set(finding) != {"rule_id", "severity", "location", "count"} or finding["rule_id"] not in rules or finding["severity"] != rules[finding["rule_id"]] or not isinstance(finding["location"], str) or not _LOCATION.fullmatch(finding["location"]) or not isinstance(finding["count"], int) or isinstance(finding["count"], bool) or not 0 <= finding["count"] <= 999: raise ValueError("invalid safety finding")
    if not isinstance(report["report_digest"], str) or not _HEX64.fullmatch(report["report_digest"]) or report["report_digest"] != _digest({k: report[k] for k in ("status", "ruleset_version", "evidence_digest", "coverage", "findings")}): raise ValueError("invalid safety report digest")
    return dict(report)
