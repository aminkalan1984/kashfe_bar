"""Source access audit (spec §3-1, §14-5, §19-1 step 1).

Probe every registry URL from the node that runs this process and record what a crawler will
really meet: DNS, TLS, HTTP status, robots.txt, a geo-block or an unreachable host, captcha,
JavaScript-only pages, conditional-request support, rate-limit headers and the terms link.

The result decides which node collects a source: a URL that is unreachable from here but is
registered with `node: inside` must be collected on an Iranian server, not retried here.

  python -m freightmvp source-audit [--node outside] [--source codal ...]
  python -m freightmvp source-access [--node outside]
"""
from __future__ import annotations

import json
import re
import socket
import time
from urllib import robotparser
from urllib.parse import urlparse

import requests
import yaml

from .store import Store, utcnow

UA = "FreightSignalBot/0.1 (+mailto:ops@example.com)"

# a 403 page that says "outside Iran" is a geo-block, not a permissions problem
GEO_MARKERS = ("خارج از کشور", "خارج از ایران", "ip شما", "دسترسی شما مسدود", "geo-block", "geoblock",
               "not available in your country", "not available from your region",
               "access from outside", "blocked in your region", "country is not allowed")
CAPTCHA_MARKERS = ("g-recaptcha", "h-captcha", "hcaptcha", "cf-turnstile", "captcha", "کد امنیتی",
                   "attention required", "just a moment", "checking your browser")
JS_MARKERS = ("<div id=\"app\"", "id=\"app\"", "app-root", "ng-app", "__next_data__", "window.__nush",
              "data-reactroot", "react-dom", "<noscript>", "please enable javascript", "لطفا جاوا اسکریپت")


def load_registry(path) -> dict:
    data = yaml.safe_load(open(path, encoding="utf-8"))
    return {"node": data.get("node", "outside"), "sources": data.get("sources") or []}


def _robots(session, url: str, ua: str, timeout: float) -> tuple[str, str | None]:
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    try:
        r = session.get(base + "/robots.txt", timeout=timeout, headers={"User-Agent": ua})
    except requests.RequestException as e:
        return "error", str(e)[:120]
    if r.status_code in (401, 403):
        return "missing", f"HTTP {r.status_code}"
    if r.status_code != 200 or "html" in (r.headers.get("Content-Type") or "").lower():
        return "missing", f"HTTP {r.status_code}"
    rp = robotparser.RobotFileParser()
    rp.parse((r.text or "").splitlines())
    return ("allowed" if rp.can_fetch(ua, url) else "disallowed"), (r.text or "")[:200]


def check(session: requests.Session, url: str, ua: str = UA, timeout: float = 20.0) -> dict:
    """One real request. Never raises; returns a verdict the operator can act on."""
    out = {"url": url, "verdict": "error", "http_status": None, "ms": None, "tls_ok": None,
           "robots": None, "robots_note": None, "geo_blocked": False, "captcha": False, "js_only": False,
           "conditional": "none", "content_type": None, "charset": None, "final_url": None, "error": None,
           "detail": {}}
    host = urlparse(url).hostname or ""
    try:
        socket.getaddrinfo(host, 443 if url.startswith("https") else 80)
    except socket.gaierror as e:
        out.update(verdict="unreachable", error=f"DNS: {e}", tls_ok=False)
        return out
    t0 = time.monotonic()
    try:
        r = session.get(url, timeout=timeout, headers={"User-Agent": ua, "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.6"},
                        allow_redirects=True)
    except requests.exceptions.SSLError as e:
        out.update(verdict="error", tls_ok=False, ms=int((time.monotonic() - t0) * 1000), error=f"TLS: {e}"[:200])
        return out
    except (requests.ConnectionError, requests.Timeout) as e:
        out.update(verdict="unreachable", tls_ok=True, ms=int((time.monotonic() - t0) * 1000),
                   error=f"{type(e).__name__}: {e}"[:200])
        return out
    except requests.RequestException as e:
        out.update(verdict="error", ms=int((time.monotonic() - t0) * 1000), error=str(e)[:200])
        return out
    out["ms"] = int((time.monotonic() - t0) * 1000)
    out["tls_ok"] = bool(url.startswith("https"))
    out["http_status"] = r.status_code
    out["final_url"] = r.url
    out["content_type"] = (r.headers.get("Content-Type") or "").split(";")[0] or None
    m = re.search(r"charset=([\w-]+)", r.headers.get("Content-Type") or "", re.I)
    out["charset"] = m.group(1).lower() if m else None
    etag, lm = r.headers.get("ETag"), r.headers.get("Last-Modified")
    out["conditional"] = "etag+last-modified" if etag and lm else "etag" if etag else "last-modified" if lm else "none"
    body = r.content[:400_000]
    text = body.decode(out["charset"] or "utf-8", errors="replace") if out["content_type"] != "application/octet-stream" else ""
    low = text.lower()
    out["detail"] = {"server": r.headers.get("Server"), "retry_after": r.headers.get("Retry-After"),
                     "ratelimit": {k: v for k, v in r.headers.items() if "ratelimit" in k.lower()},
                     "bytes": len(r.content), "redirects": len(r.history)}
    if r.status_code in (301, 302, 303, 307, 308) and r.url == url:
        out["verdict"] = "redirect"
        return out
    if r.status_code in (401, 407):
        out["verdict"] = "login_required"
        return out
    if r.status_code == 429:
        out["verdict"] = "rate_limited"
        return out
    blocked = any(x in text for x in GEO_MARKERS)
    out["geo_blocked"] = bool(blocked or r.status_code == 451 or (r.status_code == 403 and len(r.content) < 5000))
    out["captcha"] = any(x in low for x in CAPTCHA_MARKERS)
    out["js_only"] = len(r.content) < 3000 and any(x in low for x in JS_MARKERS)
    if out["geo_blocked"]:
        out["verdict"] = "geo_blocked"
    elif out["captcha"]:
        out["verdict"] = "captcha"
    elif r.status_code >= 500:
        out["verdict"] = "error"
        out["error"] = f"HTTP {r.status_code}"
    elif r.status_code >= 400:
        out["verdict"] = "blocked"
        out["error"] = f"HTTP {r.status_code}"
    elif out["js_only"]:
        out["verdict"] = "js_only"
    else:
        out["verdict"] = "ok"
    if r.status_code < 400:
        # only worth a second request when the host really answers
        out["robots"], out["robots_note"] = _robots(session, url, ua, timeout)
    return out


def save(store: Store, rows: list[dict], node: str) -> None:
    for r in rows:
        store.db.execute(
            "INSERT INTO source_access(source_id, url, node, checked_at, verdict, http_status, ms, tls_ok, robots,"
            " geo_blocked, captcha, js_only, conditional, content_type, charset, final_url, error, detail_json)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r.get("source_id"), r["url"], node, utcnow(), r["verdict"], r["http_status"], r["ms"],
             1 if r["tls_ok"] else 0, r["robots"], 1 if r["geo_blocked"] else 0, 1 if r["captcha"] else 0,
             1 if r["js_only"] else 0, r["conditional"], r["content_type"], r["charset"], r["final_url"],
             r["error"], json.dumps(r.get("detail") or {}, ensure_ascii=False)))
    store.db.commit()
    store.audit("audit", "source_access", {"node": node, "n": len(rows),
                                           "verdicts": {v: sum(1 for x in rows if x["verdict"] == v)
                                                        for v in sorted({x["verdict"] for x in rows})}})


def audit(store: Store, registry: dict, node: str | None = None, ua: str = UA, timeout: float = 20.0,
          only: list[str] | None = None, proxy: str | None = None) -> list[dict]:
    node = node or registry.get("node", "outside")
    session = requests.Session()
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    rows = []
    want = {x.strip().lower() for x in only} if only else None
    for s in registry.get("sources") or []:
        if want and s["id"].lower() not in want:
            continue
        for u in s.get("urls") or []:
            r = check(session, u, ua, timeout)
            r.update(source_id=s["id"], tier=s.get("tier"), needs=s.get("node", "any"), name=s.get("name"))
            rows.append(r)
    return rows


def latest(store: Store, node: str | None = None) -> list[dict]:
    """The newest audit row for every URL."""
    sql = ("SELECT a.* FROM source_access a JOIN (SELECT url, MAX(id) AS mid FROM source_access {w}"
           " GROUP BY url) b ON a.id = b.mid ORDER BY a.source_id, a.url")
    args = ()
    if node:
        sql = sql.replace("{w}", "WHERE node=?")
        args = (node,)
    else:
        sql = sql.replace("{w}", "")
    return [dict(r) for r in store.db.execute(sql, args)]


def operational(store: Store, node: str) -> dict[str, dict]:
    """Latest verdict per URL for one node: what `crawl-due` may try from here."""
    return {r["url"]: r for r in latest(store, node)}
