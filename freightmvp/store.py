"""SQLite storage, write-once raw snapshot archive, and a hash-chained audit log."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  source_id TEXT PRIMARY KEY, name TEXT, tier TEXT, adapter TEXT,
  alpha0 REAL, beta0 REAL, pos REAL DEFAULT 0, neg REAL DEFAULT 0, created_at TEXT);
CREATE TABLE IF NOT EXISTS publishers (
  publisher_key TEXT PRIMARY KEY, source_id TEXT, pos REAL DEFAULT 0, neg REAL DEFAULT 0,
  brokers REAL DEFAULT 0, first_seen TEXT);
CREATE TABLE IF NOT EXISTS snapshots (
  snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT, url TEXT, fetched_at TEXT,
  http_status INTEGER, content_type TEXT, etag TEXT, last_modified TEXT, sha256 TEXT, path TEXT, bytes INTEGER);
CREATE INDEX IF NOT EXISTS ix_snap_url ON snapshots(url);
CREATE TABLE IF NOT EXISTS evidence (
  evidence_id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT, tier TEXT, snapshot_id INTEGER,
  external_id TEXT, kind TEXT, url TEXT, published_at TEXT, publisher TEXT, forwarded_from TEXT,
  raw_text TEXT, norm_text TEXT, fields_json TEXT, dropped_fields TEXT, klass TEXT, class_conf REAL,
  class_reasons TEXT, tender_json TEXT, international INTEGER, intl_reason TEXT, simhash TEXT,
  text_hash TEXT, origin_key TEXT, opp_id TEXT, created_at TEXT,
  UNIQUE(source_id, external_id));
CREATE INDEX IF NOT EXISTS ix_ev_opp ON evidence(opp_id);
CREATE TABLE IF NOT EXISTS phones (phone TEXT PRIMARY KEY, first_seen TEXT, last_seen TEXT, n_ads INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS opportunities (
  opp_id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT, fields_json TEXT, n_evidence INTEGER,
  n_independent INTEGER, best_tier TEXT, r_source REAL, v_issuer REAL, completeness REAL, consistency REAL,
  risk_flags TEXT, compliance TEXT, compliance_hits TEXT, p_valid REAL, freshness REAL, value REAL,
  score REAL, route TEXT, explanation TEXT, model_version TEXT, weights_version TEXT, status TEXT DEFAULT 'open');
CREATE TABLE IF NOT EXISTS organizations (
  org_id INTEGER PRIMARY KEY AUTOINCREMENT, national_id TEXT UNIQUE, name TEXT, name_norm TEXT,
  listed_codal INTEGER DEFAULT 0, codal_symbol TEXT, official_phones TEXT, official_emails TEXT,
  official_domain TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS verifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT, opp_id TEXT, check_type TEXT, result TEXT, detail TEXT, checked_at TEXT);
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT, opp_id TEXT, label TEXT, reviewer TEXT, notes TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS events (
  event_id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT, snapshot_id INTEGER, dedup_key TEXT UNIQUE,
  entity_key TEXT, entity_name TEXT, event_type TEXT, ladder INTEGER, direction TEXT, mode TEXT,
  commodity TEXT, hs TEXT, quantity_t REAL, event_date TEXT, publish_date TEXT, intent_or_realized TEXT,
  url TEXT, detail_json TEXT);
CREATE TABLE IF NOT EXISTS propensity (
  entity_key TEXT PRIMARY KEY, entity_name TEXT, score REAL, n_events INTEGER, top_events TEXT,
  horizon TEXT, direction TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS sanctions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, list_name TEXT, name TEXT, name_norm TEXT, kind TEXT, ref TEXT,
  loaded_at TEXT);
CREATE TABLE IF NOT EXISTS audit_log (
  entry_id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, actor TEXT, action TEXT, payload_hash TEXT,
  prev_hash TEXT, hash TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS fetch_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT, source_id TEXT, visited_at TEXT, changed INTEGER DEFAULT 0,
  http_status INTEGER);
CREATE INDEX IF NOT EXISTS ix_fetch_url ON fetch_log(url, visited_at);
CREATE TABLE IF NOT EXISTS source_access (
  id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT, url TEXT, node TEXT, checked_at TEXT,
  verdict TEXT, http_status INTEGER, ms INTEGER, tls_ok INTEGER, robots TEXT, geo_blocked INTEGER,
  captcha INTEGER, js_only INTEGER, conditional TEXT, content_type TEXT, charset TEXT, final_url TEXT,
  error TEXT, detail_json TEXT);
CREATE INDEX IF NOT EXISTS ix_access_url ON source_access(url, checked_at);
CREATE TABLE IF NOT EXISTS alerts_sent (
  id INTEGER PRIMARY KEY AUTOINCREMENT, opp_id TEXT, channel TEXT, kind TEXT, status TEXT, sent_at TEXT,
  error TEXT, attempts INTEGER DEFAULT 1, UNIQUE(opp_id, channel, kind));
CREATE INDEX IF NOT EXISTS ix_alerts_opp ON alerts_sent(opp_id);
CREATE TABLE IF NOT EXISTS crawl_schedule (
  url TEXT PRIMARY KEY, source_id TEXT, node TEXT, lambda_hat REAL, interval_s REAL, priority REAL,
  n_visits INTEGER DEFAULT 0, n_changes INTEGER DEFAULT 0, last_visit TEXT, due_at TEXT,
  blocked TEXT, updated_at TEXT);
"""


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path: str | Path, raw_dir: str | Path):
        self.db_path, self.raw_dir = Path(db_path), Path(raw_dir)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.db_path), timeout=60)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        if not self.get_meta("created_at"):
            self.set_meta("created_at", utcnow())
            self.audit("system", "init", {"db": str(self.db_path)})

    # ---------------------------------------------------------------- meta
    def get_meta(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))
        self.db.commit()

    def system_age_days(self, now: dt.date) -> int:
        c = self.get_meta("created_at")
        return (now - dt.date.fromisoformat(c[:10])).days if c else 0

    # ---------------------------------------------------------------- audit chain
    def audit(self, actor: str, action: str, payload: dict) -> str:
        ph = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
        prev = self.db.execute("SELECT hash FROM audit_log ORDER BY entry_id DESC LIMIT 1").fetchone()
        prev_h = prev["hash"] if prev else "0" * 64
        ts = utcnow()
        h = hashlib.sha256("|".join([prev_h, ts, actor, action, ph]).encode()).hexdigest()
        self.db.execute("INSERT INTO audit_log(ts, actor, action, payload_hash, prev_hash, hash) VALUES(?,?,?,?,?,?)",
                        (ts, actor, action, ph, prev_h, h))
        self.db.commit()
        return h

    def verify_audit(self) -> tuple[bool, int, int | None]:
        """Recompute the chain. Returns (ok, entries_checked, first_bad_entry_id)."""
        prev_h, n = "0" * 64, 0
        for r in self.db.execute("SELECT * FROM audit_log ORDER BY entry_id"):
            h = hashlib.sha256("|".join([prev_h, r["ts"], r["actor"], r["action"], r["payload_hash"]]).encode()).hexdigest()
            if r["prev_hash"] != prev_h or r["hash"] != h:
                return False, n, r["entry_id"]
            prev_h, n = h, n + 1
        return True, n, None

    # ---------------------------------------------------------------- sources
    def upsert_source(self, sid: str, name: str, tier: str, adapter: str, alpha0: float, beta0: float) -> None:
        if self.db.execute("SELECT 1 FROM sources WHERE source_id=?", (sid,)).fetchone():
            self.db.execute("UPDATE sources SET name=?, tier=?, adapter=?, alpha0=?, beta0=? WHERE source_id=?",
                            (name, tier, adapter, alpha0, beta0, sid))
        else:
            self.db.execute("INSERT INTO sources VALUES(?,?,?,?,?,?,0,0,?)", (sid, name, tier, adapter, alpha0, beta0, utcnow()))
        self.db.commit()

    def source(self, sid: str):
        return self.db.execute("SELECT * FROM sources WHERE source_id=?", (sid,)).fetchone()

    # ---------------------------------------------------------------- raw snapshots
    def save_snapshot(self, source_id: str, url: str, body: bytes, *, http_status: int = 200,
                      content_type: str | None = None, etag: str | None = None,
                      last_modified: str | None = None, ext: str = "bin") -> int:
        sha = hashlib.sha256(body).hexdigest()
        path = self.raw_dir / sha[:2] / f"{sha}.{ext}"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            os.chmod(path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)  # write-once
        cur = self.db.execute(
            "INSERT INTO snapshots(source_id, url, fetched_at, http_status, content_type, etag, last_modified, sha256, path, bytes)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (source_id, url, utcnow(), http_status, content_type, etag, last_modified, sha, str(path), len(body)))
        self.db.commit()
        self.audit("fetcher", "snapshot", {"source": source_id, "url": url, "sha256": sha})
        return cur.lastrowid

    def snapshot(self, snapshot_id: int):
        return self.db.execute("SELECT * FROM snapshots WHERE snapshot_id=?", (snapshot_id,)).fetchone()

    def read_snapshot(self, snapshot_id: int) -> bytes:
        r = self.snapshot(snapshot_id)
        body = Path(r["path"]).read_bytes()
        if hashlib.sha256(body).hexdigest() != r["sha256"]:
            raise ValueError(f"snapshot {snapshot_id} hash mismatch: archive altered")
        return body

    # ---------------------------------------------------------------- fetch log (change rate)
    def log_visit(self, url: str, source_id: str, changed: bool, http_status: int | None = None) -> None:
        """Record that the URL was visited, whether the content changed (spec §4-1 estimates λ from this)."""
        self.db.execute("INSERT INTO fetch_log(url, source_id, visited_at, changed, http_status) VALUES(?,?,?,?,?)",
                        (url, source_id, utcnow(), 1 if changed else 0, http_status))

    def visit_stats(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for r in self.db.execute("SELECT url, MIN(visited_at) AS first, MAX(visited_at) AS last, COUNT(*) AS n,"
                                 " SUM(changed) AS x, MAX(source_id) AS source_id FROM fetch_log GROUP BY url"):
            out[r["url"]] = {"first": r["first"], "last": r["last"], "n": r["n"], "x": r["x"] or 0,
                             "source_id": r["source_id"]}
        return out

    def last_validators(self, url: str) -> tuple[str | None, str | None, str | None]:
        r = self.db.execute("SELECT etag, last_modified, sha256 FROM snapshots WHERE url=? ORDER BY snapshot_id DESC LIMIT 1",
                            (url,)).fetchone()
        return (r["etag"], r["last_modified"], r["sha256"]) if r else (None, None, None)

    # ---------------------------------------------------------------- phones / publishers
    def touch_phone(self, phone: str, seen: str) -> str:
        r = self.db.execute("SELECT first_seen FROM phones WHERE phone=?", (phone,)).fetchone()
        if r:
            self.db.execute("UPDATE phones SET last_seen=?, n_ads=n_ads+1 WHERE phone=?", (seen, phone))
            return r["first_seen"]
        self.db.execute("INSERT INTO phones VALUES(?,?,?,1)", (phone, seen, seen))
        return seen

    def touch_publisher(self, key: str, source_id: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO publishers(publisher_key, source_id, first_seen) VALUES(?,?,?)",
                        (key, source_id, utcnow()))

    def phone_first_seen(self) -> dict:
        return {r["phone"]: dt.date.fromisoformat(r["first_seen"][:10]) for r in self.db.execute("SELECT * FROM phones")}

    def org_lookup(self, national_id: str | None, name_norm: str | None):
        if national_id:
            r = self.db.execute("SELECT * FROM organizations WHERE national_id=?", (national_id,)).fetchone()
            if r:
                return dict(r)
        if name_norm:
            r = self.db.execute("SELECT * FROM organizations WHERE name_norm=?", (name_norm,)).fetchone()
            if r:
                return dict(r)
        return None

    def close(self) -> None:
        self.db.commit()
        self.db.close()
