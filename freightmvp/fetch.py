"""Polite HTTP fetcher: per-host delay, robots.txt, conditional GET, back-off, snapshots."""
from __future__ import annotations

import hashlib
import time
from urllib import robotparser
from urllib.parse import urlparse

import requests

from .store import Store


class RateLimited(Exception):
    pass


class Fetcher:
    def __init__(self, store: Store, cfg: dict):
        self.store, self.cfg = store, cfg
        self.delay = float(cfg.get("min_delay_s", 3.0))
        self.timeout = float(cfg.get("timeout_s", 25))
        self.retries = int(cfg.get("retries", 3))
        self.session = requests.Session()
        self.ua = f"FreightSignalBot/0.1 (+mailto:{cfg.get('contact', 'ops@example.com')})"
        self.session.headers.update({"User-Agent": self.ua, "Accept-Language": "fa-IR,fa;q=0.9,en;q=0.6"})
        if cfg.get("proxy"):
            self.session.proxies = {"http": cfg["proxy"], "https": cfg["proxy"]}
        self._last: dict = {}
        self._paused_until: dict = {}
        self._robots: dict = {}

    def _allowed(self, url: str) -> bool:
        if not self.cfg.get("respect_robots", True):
            return True
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = robotparser.RobotFileParser()
            try:
                r = self.session.get(base + "/robots.txt", timeout=self.timeout)
                rp.parse(r.text.splitlines() if r.status_code == 200 and "html" not in r.headers.get("Content-Type", "") else [])
                if r.status_code in (401, 403):
                    rp.disallow_all = True
            except requests.RequestException:
                rp.parse([])
            self._robots[base] = rp
        return self._robots[base].can_fetch(self.ua, url)

    def _wait(self, host: str) -> None:
        until = self._paused_until.get(host, 0)
        if time.monotonic() < until:
            raise RateLimited(f"{host} paused for {until - time.monotonic():.0f}s more")
        last = self._last.get(host)
        if last is not None:
            gap = self.delay - (time.monotonic() - last)
            if gap > 0:
                time.sleep(gap)
        self._last[host] = time.monotonic()

    def get(self, source_id: str, url: str, *, params: dict | None = None, ext: str = "html",
            method: str = "GET", data: dict | None = None) -> int | None:
        """Fetch and archive. Returns the new snapshot id, or None when the content did not change."""
        full_url = requests.Request(method, url, params=params).prepare().url
        if not self._allowed(full_url):
            self.store.audit("fetcher", "robots_disallowed", {"url": full_url})
            return None
        host = urlparse(url).netloc
        etag, lm, last_sha = self.store.last_validators(full_url)
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if lm:
            headers["If-Modified-Since"] = lm
        err = None
        for attempt in range(self.retries):
            self._wait(host)
            try:
                r = self.session.request(method, url, params=params, data=data, headers=headers, timeout=self.timeout)
            except requests.RequestException as e:
                err = e
                time.sleep(min(60, 2 ** attempt * 5))
                continue
            if r.status_code == 304:
                self.store.log_visit(full_url, source_id, False, 304)
                return None
            if r.status_code == 429:
                wait = float(r.headers.get("Retry-After", "") or 0) or self.cfg.get("pause_on_429_s", 3600)
                self._paused_until[host] = time.monotonic() + wait
                self.store.audit("fetcher", "rate_limited", {"url": url, "pause_s": wait})
                raise RateLimited(f"{host} returned 429; paused {wait:.0f}s")
            if r.status_code >= 500:
                err = RuntimeError(f"HTTP {r.status_code}")
                time.sleep(min(60, 2 ** attempt * 5))
                continue
            changed = hashlib.sha256(r.content).hexdigest() != last_sha
            self.store.log_visit(full_url, source_id, changed, r.status_code)
            if not changed:
                return None
            return self.store.save_snapshot(source_id, full_url, r.content, http_status=r.status_code,
                                            content_type=r.headers.get("Content-Type"), etag=r.headers.get("ETag"),
                                            last_modified=r.headers.get("Last-Modified"), ext=ext)
        self.store.audit("fetcher", "fetch_failed", {"url": url, "error": str(err)[:200]})
        return None
