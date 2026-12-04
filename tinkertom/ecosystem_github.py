"""Bounded, public-only GitHub discovery and assessment provenance collection."""
from __future__ import annotations
import base64, hashlib, json, os, re
import socket, ssl
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from .ecosystem import (
    RadarStore, EvidenceQuotaExceeded, _hash, _valid_description,
    _valid_default_branch, _stable_list, _TOPIC, _LANGUAGE, _LICENSE,
    _valid_timestamp, _bounded_health,
)
from .ecosystem_safety import scan as scan_safety

API="https://api.github.com"; API_VERSION="2022-11-28"; MAX_BODY=512*1024; MAX_TERMS=8; MAX_QUERY=180; MAX_PAGE=30; MAX_QUERIES=4
_STOPWORDS={"a","an","and","are","build","for","from","in","of","on","or","project","the","to","tool","use","with"}
_SHORT_TOKENS={"ai","go","js","ml","ts"}
_VERSION_UNIT=re.compile(r"^(?:v?\d+(?:[._-]\d+)*(?:[-+][a-z0-9.-]+)?)$",re.I)
_SHA=re.compile(r"^[0-9a-f]{40}$"); _OWNER=re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$"); _NAME=re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?$")

class SameOriginRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old,new=urlsplit(req.full_url),urlsplit(newurl)
        def origin(p):
            return (p.scheme.lower(), (p.hostname or "").lower(), p.port or (443 if p.scheme.lower() == "https" else 80))
        if origin(old) != origin(new) or old.username or old.password or new.username or new.password or new.fragment:
            raise ValueError("cross-origin redirect rejected")
        return Request(newurl, headers=dict(req.header_items()), method=req.get_method())

class GitHubClient:
    def __init__(self, opener=None, environment=None, time=None):
        self.environment=os.environ if environment is None else environment; self.opener=opener or build_opener(SameOriginRedirect()); self.token=self.environment.get("GITHUB_TOKEN") or self.environment.get("GH_TOKEN")
    def _open(self,url,*,headers=None):
        p=urlsplit(url)
        if p.scheme != "https" or p.hostname != "api.github.com" or p.port not in (None, 443) or p.username or p.password or p.fragment:
            raise ValueError("GitHub API URL is not canonical")
        hdr={"User-Agent":"TinkerTom-radar/1","Accept":"application/vnd.github+json","X-GitHub-Api-Version":API_VERSION}; hdr.update(headers or {})
        if self.token: hdr["Authorization"]="Bearer "+self.token
        req=Request(url,headers=hdr)
        try: return self.opener.open(req,timeout=15) if hasattr(self.opener,"open") else self.opener(req)
        except HTTPError as e: return e
    def request(self,url,*,etag=None,last_modified=None):
        hdr={};
        if etag: hdr["If-None-Match"]=str(etag)[:256]
        if last_modified: hdr["If-Modified-Since"]=str(last_modified)[:128]
        try: response=self._open(url,headers=hdr)
        except Exception as exc:
            return {"ok":False,"status":None,"health":{"status":None,"error":type(exc).__name__,"authentication":"environment" if self.token else "anonymous"}}
        status=getattr(response,"status",getattr(response,"code",200)); rh=getattr(response,"headers",{}); h={str(k).lower():str(v)[:256] for k,v in rh.items() if str(k).lower() in {"etag","last-modified","x-ratelimit-limit","x-ratelimit-remaining","x-ratelimit-reset"}}; health={"status":status,"authentication":"environment" if self.token else "anonymous","rate_limit":{k:v for k,v in h.items() if k.startswith("x-ratelimit-")}}
        try:
            if status==304: return {"ok":True,"not_modified":True,"headers":h,"health":health}
            body=response.read(MAX_BODY+1)
            if len(body)>MAX_BODY: return {"ok":False,"status":status,"headers":h,"health":{**health,"error":"response_too_large"}}
            if status<200 or status>=300: return {"ok":False,"status":status,"headers":h,"health":{**health,"error":"api_error"}}
            try: payload=json.loads(body.decode("utf-8"))
            except Exception: return {"ok":False,"status":status,"headers":h,"health":{**health,"error":"invalid_json"}}
            return {"ok":True,"status":status,"headers":h,"payload":payload,"health":health}
        finally:
            close=getattr(response,"close",None)
            if callable(close): close()
    def search(self, query, *, per_page=20, cache=None):
        count = max(1, min(MAX_PAGE, int(per_page))) if isinstance(per_page, int) and not isinstance(per_page, bool) else 1
        endpoint = API + "/search/repositories?" + urlencode({"q": query, "per_page": count, "page": 1})
        return self.request(endpoint, etag=(cache or {}).get("etag"), last_modified=(cache or {}).get("last_modified")), endpoint

    def get_json(self, path, **kwargs):
        return self.request(API + path, **kwargs)

def _clean_word(value):
    if not isinstance(value,str): return None
    value=value.strip().lower()
    if not value or value in _STOPWORDS or value == "not" or value.isdigit() or _VERSION_UNIT.fullmatch(value): return None
    if len(value) < 2 and value not in _SHORT_TOKENS: return None
    return value

def _clean_unit(value, *, dependency=False):
    if not isinstance(value, str): return None
    value=value.strip()
    if dependency and value.startswith("@"):
        scope, _, package=value[1:].partition("/")
        words=[_clean_word(scope), _clean_word(package)]
        words=[word for word in words if word]
        return " ".join(words) if len(words)==2 else None
    if dependency and "/" in value:
        parts=[part for part in value.split("/") if part]
        if len(parts)>=3 and parts[0].lower() in {"github.com","gitlab.com","bitbucket.org"}:
            index=-2 if _VERSION_UNIT.fullmatch(parts[-1]) else -1
            package=parts[index].lower()
            if package and (len(package) >= 2 or package in _SHORT_TOKENS or len(package) == 1):
                return package
            return None
        words=[_clean_word(part) for part in parts]
        words=[word for word in words if word]
        return " ".join(words[-2:]) if words else None
    words = []
    # Extract safe words rather than rejecting an otherwise useful annotation
    # because it contains punctuation or a reserved search operator.  The
    # extracted words are emitted as one bounded unit, so spaces are retained.
    for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9+_.-]{0,39}", value):
        token = _clean_word(token)
        if not token: continue
        words.append(token)
        if len(words) >= 4: break
    if not words: return None
    return " ".join(words)

def _terms(manifest):
    ann = manifest.get("annotations", {}) if isinstance(manifest, dict) and isinstance(manifest.get("annotations", {}), dict) else {}
    detected = manifest.get("detected", {}) if isinstance(manifest, dict) and isinstance(manifest.get("detected", {}), dict) else {}
    deps = detected.get("dependencies", []) if isinstance(detected.get("dependencies", []), list) else []
    out=[]
    # Keep explicit interests and the bounded project purpose ahead of
    # dependencies. Detected families are context only, not search anchors.
    sources = []
    if isinstance(ann.get("interests"), list): sources.extend((x, False) for x in ann["interests"])
    if isinstance(ann.get("purpose"), str): sources.append((ann["purpose"], False))
    sources.extend((_clean_unit(d.get("name", ""), dependency=True), True) for d in deps if isinstance(d, dict) and isinstance(d.get("name", ""), str))
    for x, dependency in sources:
        if dependency and isinstance(x, str):
            x = x if x else None
        else:
            x = _clean_unit(x)
        if x and x not in out: out.append(x)
    return out[:MAX_TERMS]
def build_queries(manifest, now=None):
    terms = _terms(manifest)
    current = datetime.now(timezone.utc) if now is None else (datetime.fromisoformat(now.replace("Z", "+00:00")) if isinstance(now, str) else now)
    if current.tzinfo is None: current = current.replace(tzinfo=timezone.utc)
    recent = (current - timedelta(days=365)).date().isoformat()
    suffix = f"is:public archived:false pushed:>={recent}"
    return [f"{term} {suffix}" for term in terms if len(f"{term} {suffix}") <= MAX_QUERY][:MAX_QUERIES]
def build_query(manifest):
    queries = build_queries(manifest)
    return queries[0] if queries else ""
def normalize_candidate(item):
    if not isinstance(item, dict):
        return None
    ident = item.get("id", item.get("github_id"))
    owner_value = item.get("owner", {})
    owner = owner_value.get("login") if isinstance(owner_value, dict) else owner_value
    name = item.get("name")
    if isinstance(ident, bool) or not isinstance(ident, int) or ident <= 0:
        return None
    if not isinstance(owner, str) or not _OWNER.fullmatch(owner) or not isinstance(name, str) or not _NAME.fullmatch(name):
        return None
    if item.get("private") is not False or item.get("visibility") != "public":
        return None
    stable = {"github_id": ident, "owner": owner, "name": name, "public": True, "private": False, "visibility": "public"}
    description = item.get("description")
    if _valid_description(description):
        stable["description"] = " ".join(description.split())
    topics = _stable_list(item.get("topics"), _TOPIC, lowercase=True)
    if topics:
        stable["topics"] = topics
    license_value = item.get("license")
    if isinstance(license_value, dict):
        license_value = license_value.get("spdx_id")
    if isinstance(license_value, str) and len(license_value) <= 160 and _LICENSE.fullmatch(license_value.strip()):
        stable["license"] = license_value.strip()
    branch = item.get("default_branch")
    if _valid_default_branch(branch):
        stable["default_branch"] = branch
    size_kb = item.get("size_kb", item.get("size"))
    if isinstance(size_kb, int) and not isinstance(size_kb, bool) and 0 <= size_kb <= 2_147_483_647:
        stable["size_kb"] = size_kb
    for key in ("archived", "fork"):
        if isinstance(item.get(key), bool):
            stable[key] = item[key]
    languages = item.get("languages")
    if not isinstance(languages, list) and isinstance(item.get("language"), str):
        languages = [item["language"]]
    languages = _stable_list(languages, _LANGUAGE)
    if languages:
        stable["languages"] = languages
    source_observations = item.get("observations") if isinstance(item.get("observations"), dict) else item
    obs = {"stars": source_observations.get("stars", source_observations.get("stargazers_count")), "forks": source_observations.get("forks", source_observations.get("forks_count")), "watchers": source_observations.get("watchers", source_observations.get("watchers_count")), "issues": source_observations.get("issues", source_observations.get("open_issues_count")), "pushed_at": source_observations.get("pushed_at")}
    obs = {key: value for key, value in obs.items() if (isinstance(value, int) and not isinstance(value, bool) and value >= 0) or (key == "pushed_at" and _valid_timestamp(value))}
    return {**stable, "canonical_url": f"https://github.com/{owner}/{name}", "observations": obs}
def _decode_content(payload):
    if not isinstance(payload,dict) or payload.get("type")!="file" or payload.get("encoding")!="base64" or not isinstance(payload.get("size"),int) or not 0<=payload["size"]<=64*1024 or not isinstance(payload.get("content"),str): return None
    text="".join(payload["content"].split())
    if len(text)>4*64*1024: return None
    try: data=base64.b64decode(text,validate=True)
    except Exception: return None
    return data if len(data)==payload["size"] else None

_AGENT_BASENAMES = {"agents.md", "claude.md", "gemini.md", "skill.md"}
def _instruction_path(path):
    p = path.replace("\\", "/").strip("/")
    low = p.casefold()
    base = low.rsplit("/", 1)[-1]
    return (base in _AGENT_BASENAMES | {"agents.override.md", "conventions.md"} or base.startswith(".aider") or low == ".github/copilot-instructions.md" or low.startswith(".github/instructions/") or low.startswith(".github/prompts/") or low.startswith(".github/chatmodes/") or low.startswith(".github/agents/") or low.startswith(".cursor/rules/") or low == ".cursor/mcp.json" or low == ".cursorrules" or low.startswith(".claude/") or low == ".windsurfrules" or low.startswith(".windsurf/rules/") or low == ".clinerules" or low.startswith(".roo/") or low.startswith(".kiro/steering/") or low.startswith(".amazonq/rules/") or low.startswith(".junie/") or low.startswith(".codex/") or low.startswith(".continue/") or low == ".goosehints" or low.startswith(".goose/") or low == "opencode.json" or low.startswith(".opencode/") or low == ".mcp.json" or low in {".vscode/settings.json", ".vscode/mcp.json", ".gemini/settings.json"})

def _decode_instruction(payload):
    if not isinstance(payload, dict) or payload.get("type") != "file" or payload.get("encoding") != "base64" or not isinstance(payload.get("size"), int) or not 0 <= payload["size"] <= 16 * 1024 or not isinstance(payload.get("content"), str): return None
    try: data = base64.b64decode("".join(payload["content"].split()), validate=True)
    except Exception: return None
    if len(data) != payload["size"] or b"\x00" in data or data.startswith(b"version https://git-lfs.github.com/spec/v1"):
        return None
    try: data.decode("utf-8")
    except UnicodeDecodeError: return None
    return data

def collect_candidate_evidence(store,client,candidate,*,now=None):
    cid,owner,name=candidate["github_id"],candidate["owner"],candidate["name"]; stable=candidate.get("stable_metadata") if isinstance(candidate.get("stable_metadata"),dict) else {}; branch=candidate.get("default_branch") or stable.get("default_branch") or "main"
    def reason(exc=None, fallback="network"):
        if isinstance(exc, EvidenceQuotaExceeded): return "quota"
        if isinstance(exc, HTTPError): return "rate_limited" if exc.code in (403, 429) else "network"
        if isinstance(exc, (URLError, ssl.SSLError, socket.timeout, socket.error, ConnectionError, TimeoutError)): return "network"
        return fallback
    def response_reason(response, fallback):
        status = response.get("status") if isinstance(response, dict) else None
        if status in (403, 429): return "rate_limited"
        if status is None or status >= 500: return "network"
        return fallback
    try: result=client.get_json(f"/repos/{quote(owner)}/{quote(name)}/branches/{quote(branch,safe='')}")
    except EvidenceQuotaExceeded as exc: return {"status":"error","errors":[],"reason_codes":[reason(exc)],"evidence_digest":"","evidence_digest_updated":False}
    except (HTTPError, URLError, ssl.SSLError, socket.timeout, socket.error, OSError, UnicodeError) as exc: return {"status":"error","errors":[],"reason_codes":[reason(exc)],"evidence_digest":"","evidence_digest_updated":False}
    payload=result.get("payload") if result.get("ok") else {}; sha=payload.get("commit",{}).get("sha") if isinstance(payload,dict) and isinstance(payload.get("commit"),dict) else None
    if not isinstance(sha,str) or not _SHA.fullmatch(sha): return {"status":"error","errors":[],"reason_codes":[response_reason(result, "branch_unavailable")],"evidence_digest":"","evidence_digest_updated":False}
    limitations=[]; reasons=[]; saved=[]
    for kind in ("readme","license"):
        endpoint=f"/repos/{owner}/{name}/{kind}?ref={sha}"
        try: r=client.get_json(endpoint)
        except Exception as exc:
            limitations.append(kind); reasons.append(reason(exc, kind)); continue
        data=_decode_content(r.get("payload")) if r.get("ok") else None
        if data is None: limitations.append(kind); reasons.append(response_reason(r, kind)); continue
        try: store.save_evidence(cid,kind=kind,data=data,media="text/markdown" if kind=="readme" else "text/plain",source=API+endpoint,evaluated_commit=sha,collected_at=now); saved.append(kind)
        except EvidenceQuotaExceeded as exc: limitations.append(kind+"_unavailable"); reasons.append(reason(exc))
    for path in ("SECURITY.md",".github/SECURITY.md","docs/SECURITY.md"):
        endpoint=f"/repos/{owner}/{name}/contents/{path}?ref={sha}"
        try: r=client.get_json(endpoint)
        except Exception as exc: reasons.append(reason(exc, "network")); continue
        data=_decode_content(r.get("payload")) if r.get("ok") else None
        if data is None: continue
        try: store.save_evidence(cid,kind="security",data=data,media="text/markdown",source=API+endpoint,evaluated_commit=sha,collected_at=now); saved.append("security"); break
        except EvidenceQuotaExceeded as exc: limitations.append("security_unavailable"); reasons.append(reason(exc)); break
    try:
        tree = client.get_json(f"/repos/{owner}/{name}/git/trees/{sha}?recursive=1")
    except Exception as exc:
        tree = None
        limitations.append("tree_request_failed"); reasons.append(reason(exc, "network"))
    if not isinstance(tree, dict) or not tree.get("ok") or not isinstance(tree.get("payload"), dict) or not isinstance(tree["payload"].get("tree"), list):
        if tree is not None:
            tree_code = response_reason(tree, "tree_request_failed")
            limitations.append(tree_code); reasons.append(tree_code)
    else:
        if tree["payload"].get("truncated") is True: limitations.append("tree_truncated")
        items=[]
        for item in tree["payload"]["tree"]:
            path=item.get("path") if isinstance(item,dict) else None
            if isinstance(path,str) and _instruction_path(path): items.append(item)
        if len(items)>24: limitations.append("too_many_instruction_paths")
        for item in items[:24]:
            path=item.get("path","")
            item_type, mode = item.get("type"), item.get("mode")
            if item_type == "commit" or mode == "160000":
                limitations.append("instruction_submodule"); continue
            if item_type == "symlink" or mode == "120000":
                limitations.append("instruction_symlink"); continue
            if item_type != "blob" or mode not in {"100644", "100755"} or not isinstance(item.get("sha"),str):
                limitations.append("unsupported_instruction_item"); continue
            if isinstance(item.get("size"), int) and (isinstance(item["size"], bool) or item["size"] > 16 * 1024):
                limitations.append("instruction_oversized"); continue
            endpoint=f"/repos/{owner}/{name}/contents/{quote(path,safe='/')}?ref={sha}"
            try:
                response=client.get_json(endpoint)
            except Exception as exc:
                limitations.append("instruction_blob_unusable"); reasons.append(reason(exc, "instruction_blob_unusable")); continue
            data=_decode_instruction(response.get("payload")) if response.get("ok") else None
            if data is None:
                limitations.append("instruction_blob_unusable"); reasons.append(response_reason(response, "instruction_blob_unusable")); continue
            try: store.save_evidence(cid,kind="instruction",data=data,media="text/plain",source=API+endpoint,evaluated_commit=sha,collected_at=now)
            except (EvidenceQuotaExceeded, ValueError) as exc: limitations.append("instruction_not_persisted"); reasons.append(reason(exc, "instruction_unavailable"))
    rows=[r for r in store.list_evidence(cid) if r["evaluated_commit"]==sha]
    if not rows:
        return {"status":"error","saved":saved,"errors":[],"reason_codes":list(dict.fromkeys(reasons + limitations))[:16],"commit":sha,"evidence_digest":"","evidence_digest_updated":False}
    digest=_hash(json.dumps([(r["kind"],r["sha256"],r["evaluated_commit"]) for r in sorted(rows,key=lambda x:(x["kind"],x["sha256"]))],separators=(",",":")).encode())
    store.update_candidate_evidence_digest(cid,digest)
    report=scan_safety(candidate, rows, evidence_digest=digest, commit=sha, limitations=limitations)
    store.save_safety_report(cid, digest, report)
    reasons=list(dict.fromkeys(reasons + limitations))[:16]
    return {"status":"partial" if limitations or report["status"]=="incomplete" else "success","saved":saved,"errors":[],"reason_codes":reasons,"commit":sha,"evidence_digest":digest,"evidence_digest_updated":True,"safety_report":report}

def discover_public_repositories(store,manifest,client,limit=10,evidence_limit=None,query_limit=None):
    limit = max(1, min(MAX_PAGE, int(limit))) if isinstance(limit, int) and not isinstance(limit, bool) else 1
    if query_limit is None: query_limit = MAX_QUERIES
    if isinstance(query_limit, bool) or not isinstance(query_limit, int) or not 0 <= query_limit <= MAX_QUERIES:
        raise ValueError("query_limit must be between 0 and 4")
    queries=build_queries(manifest)[:query_limit]; run=store.start_source_run("github",data={}); candidates=[]; errors=[]; health=[]; seen=set(); query_payloads=[]
    if not queries:
        source_health={"aggregate":{"total":0,"succeeded":0,"failed":0,"not_modified":0},"queries":[]}
        store.finish_source_run(run,"success",source_health)
        return {"status":"success","query":"","queries":[],"source_health":source_health,"ids":[],"candidates":[],"errors":[],"skipped":"no usable search terms"}
    for query in queries:
        endpoint=API+"/search/repositories?"+urlencode({"q":query,"per_page":limit,"page":1}); key="github:"+hashlib.sha256(endpoint.encode()).hexdigest(); cache=store.get_source_cache(key) or {}; response,endpoint=client.search(query,per_page=limit,cache=cache); health.append({"query":query,"health":response.get("health",{})})
        if response.get("not_modified"):
            payload=cache.get("data")
            if not isinstance(payload,dict) or not isinstance(payload.get("items"),list): errors.append(f"{query}: 304 without usable cache"); continue
        elif response.get("ok"):
            raw=response.get("payload",{}); payload={"items":[c for item in raw.get("items",[]) if (c:=normalize_candidate(item))]} if isinstance(raw,dict) and isinstance(raw.get("items"),list) else {"items":[]}; store.save_source_cache(key,payload,etag=response.get("headers",{}).get("etag"),last_modified=response.get("headers",{}).get("last-modified"))
        else:
            errors.append(f"{query}: GitHub API request failed"); continue
        query_payloads.append(payload["items"])
    # Round-robin query results so an early query cannot consume the global limit.
    for index in range(max((len(items) for items in query_payloads), default=0)):
        for items in query_payloads:
            if index >= len(items): continue
            candidate = items[index]
            if candidate["github_id"] in seen or len(candidates) >= limit: continue
            seen.add(candidate["github_id"]); candidates.append(candidate)
    persisted=[]
    for candidate in candidates:
        try: store.upsert_candidate(candidate); store.add_observation(candidate["github_id"],**candidate.get("observations",{}))
        except (KeyError, ValueError): continue
        persisted.append(candidate)
    if evidence_limit is None: evidence_limit = len(persisted)
    if isinstance(evidence_limit, bool) or not isinstance(evidence_limit, int) or evidence_limit < 0:
        raise ValueError("evidence_limit must be a non-negative integer")
    for candidate in persisted[:min(evidence_limit, len(persisted))]: candidate.update(collect_candidate_evidence(store,client,candidate))
    status="partial" if errors or any(c.get("errors") or c.get("status") == "partial" or (isinstance(c.get("safety_report"), dict) and c["safety_report"].get("status") == "incomplete") for c in persisted) else "success"
    if not persisted and errors: status="error"
    query_health = [{"query": item["query"], **_bounded_health(item.get("health", {}))} for item in health]
    aggregate = {"total": len(query_health), "succeeded": sum(1 for item in query_health if item.get("status") in (200, 304)), "failed": sum(1 for item in query_health if item.get("status") not in (200, 304)), "not_modified": sum(1 for item in query_health if item.get("status") == 304)}
    source_health={"aggregate": aggregate, "queries": query_health}
    if query_health:
        for key in ("authentication", "rate_limit"):
            if key in query_health[0]: source_health[key] = query_health[0][key]
    store.finish_source_run(run,status,source_health)
    return {"status":status,"query":queries[0],"queries":queries,"source_health":source_health,"ids":[c["github_id"] for c in persisted],"candidates":persisted,"errors":errors}

def reverify_public_repositories(store, client, ids, limit=30):
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE:
        raise ValueError("limit must be between 1 and 30")
    if not isinstance(ids,(list,tuple)) or len(ids)>MAX_PAGE: raise ValueError("ids must be a bounded list")
    if any(isinstance(github_id,bool) or not isinstance(github_id,int) or github_id<=0 for github_id in ids):
        raise ValueError("ids must be positive integers")
    if len(set(ids)) != len(ids): raise ValueError("ids must be unique")
    checked=updated=unavailable=0; errors=[]; verified_ids=[]
    for github_id in ids[:limit]:
        checked+=1; response=client.get_json(f"/repositories/{github_id}"); status=response.get("status")
        if status in (404,410):
            try: store.mark_candidate_unavailable(github_id); unavailable+=1
            except (KeyError,ValueError) as exc: errors.append(f"{github_id}: {type(exc).__name__}")
        elif response.get("ok"):
            candidate=normalize_candidate(response.get("payload"))
            if not candidate: errors.append(f"{github_id}: invalid public response"); continue
            if candidate["github_id"] != github_id:
                errors.append(f"{github_id}: response id mismatch"); continue
            try: store.upsert_candidate(candidate); store.add_observation(github_id,**candidate.get("observations",{})); updated+=1; verified_ids.append(github_id)
            except ValueError as exc: errors.append(f"{github_id}: {type(exc).__name__}")
        else: errors.append(f"{github_id}: transient or authorization error")
    return {"status":"partial" if errors else "success","checked":checked,"updated":updated,"unavailable":unavailable,"verified_ids":verified_ids,"errors":errors}

verify_public_repositories = reverify_public_repositories
