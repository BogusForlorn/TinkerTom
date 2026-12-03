"""Bounded, deterministic ingestion of public web links for the local radar."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET
from datetime import datetime

from .ecosystem import RadarStore, _bounded_utc
from .ecosystem_github import normalize_candidate

MAX_SOURCES = 32
MAX_ITEMS = 100
MAX_TOTAL = 250
MAX_BYTES = 1024 * 1024
MAX_TITLE = 200
_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_GITHUB_OWNER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_GITHUB_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?$")


def canonicalize_url(value):
    if not isinstance(value, str) or len(value) > 4096: return None
    try:
        p = urlsplit(value.strip())
        if p.scheme.lower() != "https" or not p.hostname or p.username or p.password or p.fragment or p.port not in (None, 443): return None
        host = p.hostname.lower().rstrip(".")
        if not host or any(ord(c) < 33 for c in host): return None
        path = re.sub(r"/{2,}", "/", p.path or "/")
        if not path.startswith("/"): path = "/" + path
        if path != "/": path = path.rstrip("/")
        if host == "github.com" and not p.query:
            parts = [x for x in path.split("/") if x]
            if len(parts) == 2 and parts[1].endswith(".git"):
                path = "/" + parts[0] + "/" + parts[1][:-4]
        return urlunsplit(("https", host, path, p.query, ""))
    except (ValueError, UnicodeError): return None


def _title(value):
    if not isinstance(value, str): return "Untitled"
    value = " ".join(value.split())
    value = "".join(c for c in value if ord(c) >= 32 and ord(c) != 127)
    return value[:MAX_TITLE] or "Untitled"


@dataclass(frozen=True)
class SourceConfig:
    name: str
    url: str
    kind: str = "auto"
    interval_seconds: int = 3600
    max_items: int = 25
    enabled: bool = True


def load_source_configs(path=None, *, radar_home=None):
    path = Path(path) if path is not None else (Path(radar_home) / "sources.json" if radar_home is not None else None)
    if path is None:
        from .ecosystem import radar_home as _home
        path = _home() / "sources.json"
    if not path.exists(): return []
    if path.is_symlink() or not path.is_file(): raise ValueError("invalid sources configuration")
    try:
        if path.stat().st_size > MAX_BYTES: raise ValueError("invalid sources configuration")
    except OSError as exc: raise ValueError("invalid sources configuration") from exc
    try: raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc: raise ValueError("invalid sources configuration") from exc
    if not isinstance(raw, dict) or set(raw) != {"version", "sources"} or raw.get("version") != 1 or not isinstance(raw.get("sources"), list) or len(raw["sources"]) > MAX_SOURCES: raise ValueError("invalid sources configuration")
    out=[]; names=set()
    for item in raw["sources"]:
        allowed={"name","url","kind","interval_seconds","max_items","enabled"}
        if not isinstance(item, dict) or not set(item).issubset(allowed) or not isinstance(item.get("name"), str) or not _NAME.fullmatch(item["name"]) or item["name"] in names: raise ValueError("invalid source name")
        url=canonicalize_url(item.get("url")); kind=item.get("kind", "auto")
        if url is None or kind not in {"auto","rss","atom","json_feed","html"}: raise ValueError("invalid source URL or kind")
        interval=item.get("interval_seconds", 3600); limit=item.get("max_items", 25); enabled=item.get("enabled", True)
        if isinstance(interval,bool) or not isinstance(interval,int) or not 60 <= interval <= 7*24*3600 or isinstance(limit,bool) or not isinstance(limit,int) or not 1 <= limit <= MAX_ITEMS or not isinstance(enabled,bool): raise ValueError("invalid source bounds")
        names.add(item["name"]); out.append(SourceConfig(item["name"],url,kind,interval,limit,enabled))
    return out


class _Anchors(HTMLParser):
    def __init__(self): super().__init__(convert_charrefs=True); self.items=[]; self.href=None; self.text=[]
    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a" and self.href is None:
            self.href = dict(attrs).get("href"); self.text=[]
    def handle_data(self, data):
        if self.href is not None: self.text.append(data)
    def handle_endtag(self, tag):
        if tag.lower() == "a" and self.href is not None:
            self.items.append((self.href, _title(" ".join(self.text)))); self.href=None


def _xml_items(body):
    # ElementTree is not an XML security boundary for untrusted feeds.
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", body, re.IGNORECASE):
        raise ValueError("XML declarations are not allowed")
    root=ET.fromstring(body)
    atom = root.tag.rsplit("}",1)[-1].lower() == "feed"
    out=[]
    for item in root.iter():
        tag=item.tag.rsplit("}",1)[-1].lower()
        if tag not in ({"entry"} if atom else {"item"}): continue
        link=None
        for child in item:
            ct=child.tag.rsplit("}",1)[-1].lower()
            if ct == "link":
                href=child.attrib.get("href")
                if href and (child.attrib.get("rel","alternate") == "alternate" or link is None): link=href
                elif child.text and link is None: link=child.text.strip()
            elif ct in {"guid","id","link"} and child.text and link is None: link=child.text.strip()
        title=next((c.text for c in item if c.tag.rsplit("}",1)[-1].lower()=="title"), "Untitled")
        if link: out.append((link,_title(title)))
    return out


def parse_source(body, *, kind="auto", content_type="", base_url="", max_items=25):
    if not isinstance(body,(bytes,bytearray)) or len(body)>MAX_BYTES: return []
    text=bytes(body).decode("utf-8", "replace"); ct=content_type.lower()
    if kind == "auto":
        stripped = text.lstrip().lower()
        kind = "json_feed" if "json" in ct or stripped.startswith("{") else ("html" if "html" in ct or stripped.startswith(("<html", "<!doctype", "<a ")) else ("atom" if "<feed" in text[:1000].lower() else "rss"))
    try:
        if kind in {"rss","atom"}: items=_xml_items(text)
        elif kind == "json_feed":
            data=json.loads(text); items=[(x.get("url") or x.get("external_url"),_title(x.get("title"))) for x in data.get("items",[]) if isinstance(x,dict)] if isinstance(data,dict) and isinstance(data.get("items"),list) else []
        elif kind == "html":
            p=_Anchors(); p.feed(text); items=p.items
        else: return []
    except (ValueError, ET.ParseError, UnicodeError): return []
    out=[]; seen=set()
    for href,title in items[:max_items]:
        url=canonicalize_url(urljoin(base_url, href)) if isinstance(href,str) else None
        if url and url not in seen: seen.add(url); out.append((url,_title(title)))
    return out[:max_items]


class SameOriginRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a,b=urlsplit(req.full_url),urlsplit(newurl)
        if canonicalize_url(newurl) is None or (a.hostname or '').lower() != (b.hostname or '').lower(): raise ValueError("redirect rejected")
        return Request(newurl, headers=dict(req.header_items()), method=req.get_method())


class WebSourceClient:
    def __init__(self, opener=None, timeout=15, max_bytes=MAX_BYTES): self.opener=opener or build_opener(SameOriginRedirect()); self.timeout=max(1,min(60,int(timeout))); self.max_bytes=max(1024,min(MAX_BYTES,int(max_bytes)))
    def fetch(self, url, *, etag=None, last_modified=None):
        if canonicalize_url(url) != url: return {"ok":False,"health":{"status":None,"error":"invalid_url"}}
        headers={"User-Agent":"TinkerTom-radar/1","Accept":"application/rss+xml, application/atom+xml, application/feed+json, text/html;q=0.8, application/json;q=0.7"}
        if etag: headers["If-None-Match"]=str(etag)[:256]
        if last_modified: headers["If-Modified-Since"]=str(last_modified)[:128]
        try:
            req=Request(url,headers=headers); response=self.opener.open(req,timeout=self.timeout) if hasattr(self.opener,"open") else self.opener(req)
            status=getattr(response,"status",getattr(response,"code",200)); hdr={str(k).lower():str(v)[:256] for k,v in getattr(response,"headers",{}).items() if str(k).lower() in {"etag","last-modified","content-type"}}
            if status == 304: return {"ok":True,"not_modified":True,"headers":hdr,"health":{"status":304}}
            body=response.read(self.max_bytes+1)
            if len(body)>self.max_bytes: return {"ok":False,"health":{"status":status,"error":"response_too_large"},"headers":hdr}
            return {"ok":200<=status<300,"status":status,"body":body if 200<=status<300 else b"","headers":hdr,"health":{"status":status}}
        except Exception: return {"ok":False,"health":{"status":None,"error":"request_failed"}}
        finally:
            close=getattr(locals().get("response"),"close",None)
            if callable(close):
                try: close()
                except Exception: pass


def _github_path(url):
    p=urlsplit(url)
    if p.scheme != "https" or (p.hostname or "").lower() != "github.com" or p.query or p.fragment or p.username or p.password or p.port not in (None, 443): return None
    parts=[x for x in p.path.split("/") if x]
    if len(parts) not in (2,): return None
    owner,name=parts
    if name.endswith(".git"): name=name[:-4]
    if not _GITHUB_OWNER.fullmatch(owner) or not _GITHUB_NAME.fullmatch(name): return None
    return owner,name


def poll_configured_sources(store, configs, web_client, github_client, now=None):
    """Fetch each enabled source once and persist bounded lead metadata only."""
    configs=list(configs or [])[:MAX_SOURCES]; results=[]; total=0; verifications=0
    for cfg in configs:
        if isinstance(cfg,dict): cfg=SourceConfig(**cfg)
        if not isinstance(cfg,SourceConfig) or not cfg.enabled: continue
        latest = store.list_source_runs(cfg.name)
        if latest:
            try:
                previous = datetime.fromisoformat(latest[-1]["started_at"].replace("Z", "+00:00"))
                current = datetime.fromisoformat(_bounded_utc(now).replace("Z", "+00:00"))
                if current < previous:
                    current = previous
                if (current - previous).total_seconds() < cfg.interval_seconds:
                    results.append({"source": cfg.name, "status": "not_due", "count": 0, "errors": []})
                    continue
            except (KeyError, TypeError, ValueError):
                pass
        key="web:"+hashlib.sha256(cfg.url.encode()).hexdigest(); cached=store.get_source_cache(key) or {}
        run=store.start_source_run(cfg.name,started_at=now,data={}); response=web_client.fetch(cfg.url,etag=cached.get("etag"),last_modified=cached.get("last_modified")); health=response.get("health",{})
        if response.get("not_modified"):
            payload=cached.get("data",{}); items=payload.get("items",[]) if isinstance(payload,dict) else []
        elif response.get("ok"):
            items=parse_source(response.get("body",b""),kind=cfg.kind,content_type=response.get("headers",{}).get("content-type",""),base_url=cfg.url,max_items=cfg.max_items)
            store.save_source_cache(key,{"items":items},etag=response.get("headers",{}).get("etag"),last_modified=response.get("headers",{}).get("last-modified"))
        else: items=[]
        saved=[]; errors=[]
        for url,title in items[:cfg.max_items]:
            if total >= MAX_TOTAL: break
            status="unverified"; gid=None; gh=_github_path(url)
            if gh and verifications < MAX_TOTAL:
                verifications += 1
                result=github_client.get_json("/repos/"+quote(gh[0], safe="")+"/"+quote(gh[1], safe=""))
                candidate=normalize_candidate(result.get("payload")) if isinstance(result,dict) and result.get("ok") else None
                if candidate:
                    try:
                        store.upsert_candidate(candidate); store.add_observation(candidate["github_id"], **candidate.get("observations", {}))
                    except ValueError:
                        candidate = None
                    if candidate:
                        gid=candidate["github_id"]; status="verified"
            try:
                store.upsert_lead(cfg.name,url,title,status=status,github_id=gid,now=now); saved.append(url); total += 1
            except ValueError: errors.append("invalid_lead")
        run_status="success" if response.get("ok") or response.get("not_modified") else "error"
        if errors: run_status="partial"
        store.finish_source_run(run,run_status,health); results.append({"source":cfg.name,"status":run_status,"count":len(saved),"errors":errors})
    return {"status":"success" if not any(x["status"]=="error" for x in results) else "partial","sources":results,"lead_count":total}
