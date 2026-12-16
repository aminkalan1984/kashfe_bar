"""Telegram channel collector — سامانه کشف بار هوشمند.

Methods
  web   public web preview https://t.me/s/<username>. No account. Works for public CHANNELS whose
        preview is on. Does not work for groups, invite links or bots.
  api   Telegram client API (MTProto) via Telethon with the user's own account (api_id / api_hash
        from my.telegram.org). Works for public groups, channels without preview and, only if the
        user allows it, invite links (the account joins the chat). Needs `pip install telethon`.
  auto  web first; api for groups, invite links and channels without preview when a logged-in
        session exists.

Resumable state per channel
  hi_mark         every post from lo_mark up to hi_mark has been seen (no gap)
  lo_mark         oldest post reached; full extraction continues below it
  backfill_done   the first post of the channel was reached
  update = walk from the newest post down to hi_mark;  full = update + continue below lo_mark.

Telegram is filtered in Iran: run the collector on a machine with access to t.me (outside Iran,
or through the proxy setting). Codal/IME collection needs the opposite (an Iranian IP).
"""
from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import json
import random
import re
import sqlite3
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse

from .classify import classify_post, is_international, location_countries
from .extract import extract, validate_fields
from .normalize import fold, normalize_text

TG_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS tg_channels (
  ch_id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, username TEXT, invite_hash TEXT, link TEXT,
  kind TEXT, row_no INTEGER, section TEXT, name TEXT, declared_type TEXT, category TEXT, language TEXT,
  declared_members TEXT, discovery_source TEXT, note TEXT, enabled INTEGER DEFAULT 1,
  title TEXT, description TEXT, subscribers INTEGER, is_group INTEGER, method TEXT,
  status TEXT DEFAULT 'new', last_error TEXT, hi_mark INTEGER, lo_mark INTEGER, backfill_done INTEGER DEFAULT 0,
  n_posts INTEGER DEFAULT 0, n_freight INTEGER DEFAULT 0, min_id INTEGER, max_id INTEGER,
  first_post_at TEXT, last_post_at TEXT, last_full_at TEXT, last_update_at TEXT,
  last_run_id INTEGER, last_new INTEGER DEFAULT 0, added_at TEXT);
CREATE TABLE IF NOT EXISTS tg_posts (
  ch_id INTEGER, msg_id INTEGER, date TEXT, text TEXT, text_fold TEXT, media_type TEXT, media TEXT,
  views INTEGER, forwards INTEGER, replies INTEGER, author TEXT, sender_id TEXT, forwarded_from TEXT,
  reply_to INTEGER, edited INTEGER DEFAULT 0, edit_date TEXT, grouped_id TEXT, links TEXT, hashtags TEXT,
  url TEXT, method TEXT, fetched_at TEXT, updated_at TEXT, run_id INTEGER, ingested INTEGER DEFAULT 0,
  klass TEXT, class_conf REAL, fields TEXT, PRIMARY KEY (ch_id, msg_id));
CREATE INDEX IF NOT EXISTS ix_tgp_date ON tg_posts(date);
CREATE INDEX IF NOT EXISTS ix_tgp_run ON tg_posts(run_id);
CREATE INDEX IF NOT EXISTS ix_tgp_klass ON tg_posts(klass);
CREATE TABLE IF NOT EXISTS tg_post_versions (ch_id INTEGER, msg_id INTEGER, text TEXT, replaced_at TEXT);
CREATE TABLE IF NOT EXISTS tg_runs (
  run_id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT, method TEXT, trigger TEXT, started_at TEXT,
  finished_at TEXT, status TEXT, n_channels INTEGER, n_ok INTEGER DEFAULT 0, n_new INTEGER DEFAULT 0,
  n_updated INTEGER DEFAULT 0, n_errors INTEGER DEFAULT 0, export_file TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS tg_run_channels (
  run_id INTEGER, ch_id INTEGER, method TEXT, status TEXT, n_new INTEGER, n_updated INTEGER, pages INTEGER,
  error TEXT, started_at TEXT, finished_at TEXT);
"""

TG_DEFAULTS = {
    "method": "auto",                 # auto | web | api
    "delay_s": 2.0, "jitter_s": 1.0,  # pause between two requests to t.me
    "timeout_s": 30, "retries": 4,
    "max_posts_per_channel": 0,       # 0 = no limit (full history)
    "max_pages_per_run": 0,           # 0 = no limit; per channel per run (web method, 20 posts per page)
    "since_date": "",                 # full extraction stops at posts older than this (YYYY-MM-DD or 1405/01/01)
    "update_max_pages": 50,           # update walks at most this many pages down to the last seen post
    "update_first_pages": 3,          # update on a never-collected channel reads this many recent pages
    "recheck_posts": 20,              # api: newest posts re-read to catch edits
    "proxy": "",                      # http://host:port or socks5://host:port
    "user_agent": "",
    "respect_robots": True,
    "api_id": "", "api_hash": "", "session": "data/tg_session",
    "join_invites": False,            # api: let the account join invite links (changes your account!)
    "flood_max_wait_s": 900,
    "auto_update_min": 0,             # 0 = off; app runs an update of enabled channels every N minutes
    "auto_export": True,              # write an Excel file after every run
    "pipeline_ingest": True, "ingest_days": 14,
}
TG_METHODS = ("auto", "web", "api")
TG_STATUS_FA = {"new": "استخراج نشده", "running": "در حال استخراج", "ok": "موفق", "partial": "ناقص (ادامه دارد)",
                "no_preview": "بدون پیش‌نمایش وب", "needs_api": "نیاز به ورود تلگرام", "needs_join": "نیاز به عضویت",
                "not_found": "یافت نشد", "skipped": "قابل استخراج نیست", "error": "خطا", "cancelled": "لغو شد"}
TG_KIND_FA = {"public": "عمومی", "invite": "لینک دعوت", "bot": "ربات", "invalid": "نامعتبر"}
TG_ROLE_FA = {"primary": "کانال اصلی", "load_board": "تخته بار"}
# Load-board channels publish rolling lists of loads or trucks for drivers. They are useful,
# but they are not a shipper source, so they get their own label and rank below primary channels.
_LOAD_BOARD_WORDS = ("اعلام بار", "اعلام بارگیری", "بارهای قابل حمل", "لودبورد", "لود برد", "لودبرد",
                     "تخته بار", "load board", "loadboard", "available loads")


def tg_channel_role(ch: dict) -> str:
    """'load_board' for free ad boards, 'primary' for all other channels."""
    text = " ".join(str(ch.get(k) or "") for k in ("name", "title", "category", "note", "description")).replace("\u200c", " ").lower()
    return "load_board" if any(w in text for w in _LOAD_BOARD_WORDS) else "primary"


def tg_channel_rank_key(ch: dict) -> tuple:
    """Primary channels first, then load boards; inside a group: more freight ads first."""
    return (0 if tg_channel_role(ch) == "primary" else 1, -(ch.get("n_freight") or 0),
            ch.get("row_no") or 999999, ch.get("ch_id") or 0)
TG_CLASS_FA = {"DEMAND_SHIPPER": "تقاضای صاحب بار", "DEMAND_BROKER": "تقاضا از واسطه",
               "SUPPLY_OR_OTHER": "عرضه ناوگان / سایر", "NON_FA": "غیرفارسی", None: ""}
TG_MODE_FA = {"road": "جاده‌ای", "rail": "ریلی", "sea": "دریایی", "air": "هوایی", "multimodal": "چندوجهی"}


class TgError(Exception):
    status = "error"


class TgNoPreview(TgError):
    status = "no_preview"


class TgNotFound(TgError):
    status = "not_found"


class TgNeedsApi(TgError):
    status = "needs_api"


class TgNeedsJoin(TgError):
    status = "needs_join"


class TgCancelled(Exception):
    pass


def tg_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def tg_utc(value) -> str | None:
    """Any ISO string or datetime -> 'YYYY-MM-DD HH:MM:SS' in UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------ calendar
def tg_g2j(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = 355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400 + gd + g_d_m[gm - 1]
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        return jy, 1 + days // 31, 1 + days % 31
    return jy, 7 + (days - 186) // 30, 1 + (days - 186) % 30


def tg_tehran(utc_str: str | None) -> dt.datetime | None:
    if not utc_str:
        return None
    d = dt.datetime.strptime(utc_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return d.astimezone(ZoneInfo("Asia/Tehran"))
    except Exception:  # no tz database (Windows without tzdata): Iran has used +03:30 all year since 2022
        return d.astimezone(dt.timezone(dt.timedelta(hours=3, minutes=30)))


def tg_jalali_str(utc_str: str | None, with_time: bool = False) -> str:
    t = tg_tehran(utc_str)
    if t is None:
        return ""
    y, m, d = tg_g2j(t.year, t.month, t.day)
    return f"{y:04d}/{m:02d}/{d:02d}" + (f" {t:%H:%M}" if with_time else "")


def tg_parse_date(s: str | None) -> dt.date | None:
    """'2026-12-01' or Jalali '1405/09/10' (Persian or Latin digits) -> date."""
    if not s:
        return None
    s = s.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    m = re.fullmatch(r"(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})", s)
    if not m:
        raise ValueError(f"تاریخ نامعتبر: {s}")
    y, mo, d = map(int, m.groups())
    if y < 1700:
        from .normalize import jalali_to_gregorian
        return jalali_to_gregorian(y, mo, d)
    return dt.date(y, mo, d)


# ------------------------------------------------------------------ database
def tg_connect(db_path) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=60, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=60000")
    con.executescript(TG_SCHEMA)
    return con


def tg_settings(con) -> dict:
    s = dict(TG_DEFAULTS)
    r = con.execute("SELECT value FROM meta WHERE key='tg_settings'").fetchone()
    if r:
        s.update({k: v for k, v in json.loads(r["value"]).items() if k in TG_DEFAULTS})
    return s


def tg_save_settings(con, new: dict) -> dict:
    cur = tg_settings(con)
    for k, v in (new or {}).items():
        if k not in TG_DEFAULTS:
            continue
        d = TG_DEFAULTS[k]
        if k == "api_hash" and isinstance(v, str) and (not v or set(v) <= {"•", "*"}):
            continue                                   # masked value from the UI: keep the stored secret
        if isinstance(d, bool):
            v = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "on", "yes", "بله")
        elif isinstance(d, int):
            v = int(float(v or 0))
            if v < 0:
                raise ValueError(f"{k} نمی‌تواند منفی باشد")
        elif isinstance(d, float):
            v = float(v or 0)
            if v < 0:
                raise ValueError(f"{k} نمی‌تواند منفی باشد")
        else:
            v = "" if v is None else str(v).strip()
        if k == "method" and v not in TG_METHODS:
            raise ValueError("روش باید auto، web یا api باشد")
        if k == "since_date" and v:
            tg_parse_date(v)
        if k == "proxy" and v and not re.match(r"^(https?|socks5h?)://[^\s/]+:\d+/?$", v):
            raise ValueError("پراکسی باید به شکل http://host:port یا socks5://host:port باشد")
        cur[k] = v
    if cur["delay_s"] < 0.5:
        cur["delay_s"] = 0.5                           # never hammer t.me
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('tg_settings', ?)", (json.dumps(cur, ensure_ascii=False),))
    con.commit()
    return cur


def tg_public_settings(s: dict) -> dict:
    out = dict(s)
    out["api_hash"] = "••••••••" if s.get("api_hash") else ""
    return out


# ------------------------------------------------------------------ links and channel list
TG_HOSTS = {"t.me", "www.t.me", "telegram.me", "www.telegram.me", "telegram.dog"}


def tg_parse_link(link: str | None) -> dict:
    s = (link or "").strip()
    if not s:
        return {"kind": "invalid", "key": None}
    if s.startswith("@"):
        s = "https://t.me/" + s[1:]
    elif not re.match(r"^[a-z]+://", s, re.I):
        s = "https://" + s if "/" in s else "https://t.me/" + s
    u = urlparse(s)
    if u.netloc.lower() not in TG_HOSTS:
        return {"kind": "invalid", "key": None, "link": link}
    parts = [p for p in unquote(u.path).split("/") if p]
    if parts and parts[0] == "s":
        parts = parts[1:]
    if not parts:
        return {"kind": "invalid", "key": None, "link": link}
    if parts[0] == "joinchat" and len(parts) > 1:
        h = parts[1]
        return {"kind": "invite", "invite_hash": h, "key": "invite:" + h, "link": f"https://t.me/joinchat/{h}"}
    if parts[0].startswith("+") and len(parts[0]) > 1:
        h = parts[0][1:]
        return {"kind": "invite", "invite_hash": h, "key": "invite:" + h, "link": f"https://t.me/+{h}"}
    name = parts[0]
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", name):
        return {"kind": "invalid", "key": None, "link": link}
    kind = "bot" if name.lower().endswith("bot") else "public"
    return {"kind": kind, "username": name, "key": name.lower(), "link": f"https://t.me/{name}"}


TG_COLS = [("link", ("یوزرنیم", "لینک", "link", "username", "url", "آدرس")),
           ("row_no", ("ردیف", "row", "#")), ("section", ("بخش", "section")),
           ("name", ("نام", "name", "title", "عنوان")), ("declared_type", ("نوع", "type")),
           ("category", ("دسته", "category")), ("language", ("زبان", "language")),
           ("declared_members", ("اعضا", "members", "عضو")), ("discovery_source", ("منبع", "source")),
           ("note", ("یادداشت", "note", "توضیح"))]


def tg_read_channel_file(data: bytes, filename: str) -> list[dict]:
    """Channel list from .xlsx (header row with a link/username column, like the attached list),
    .csv, or .txt (one link per line). Returns raw rows; invalid links are kept and reported."""
    name = filename.lower()
    rows: list[list] = []
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        with_header, loose = [], []
        for ws in wb.worksheets:
            sheet = [list(r) for r in ws.iter_rows(values_only=True)]
            got, by_header = _tg_rows_from_table(sheet, with_flag=True)
            (with_header if by_header else loose).extend(got)
        wb.close()
        return with_header or loose           # sheets with a link column win; loose links only as fallback
    text = data.decode("utf-8-sig", errors="replace")
    if name.endswith(".csv"):
        rows = [r for r in csv.reader(io.StringIO(text))]
        got = _tg_rows_from_table(rows)
        if got:
            return got
    out = []
    for line in text.splitlines():
        m = re.search(r"(https?://\S+|@[A-Za-z]\w{2,31}|t\.me/\S+)", line)
        if m:
            out.append({"link": m.group(1).rstrip(",;"), "name": line.replace(m.group(1), "").strip(" ,;-\t") or None})
    return out


def _tg_rows_from_table(rows: list[list], with_flag: bool = False):
    for hi, header in enumerate(rows[:15]):
        cols: dict = {}
        for ci, h in enumerate(header):
            hf = fold(str(h or "")).lower()
            if not hf:
                continue
            for field, words in TG_COLS:
                if field not in cols and any(fold(w).lower() in hf for w in words):
                    cols[field] = ci
                    break
        if "link" in cols:
            out = []
            for r in rows[hi + 1:]:
                if not r or cols["link"] >= len(r) or not r[cols["link"]]:
                    continue
                rec = {f: (r[ci] if ci < len(r) else None) for f, ci in cols.items()}
                out.append({k: (str(v).strip() if v is not None else None) for k, v in rec.items()})
            if out:
                return (out, True) if with_flag else out
    out = []                                           # no header: any cell that looks like a t.me link
    for r in rows:
        for v in r or []:
            if isinstance(v, str) and re.search(r"t\.me/|telegram\.me/", v):
                out.append({"link": v.strip()})
    return (out, False) if with_flag else out


def tg_import_channels(con, rows: list[dict]) -> dict:
    stats = {"added": 0, "updated": 0, "invalid": [], "total": 0}
    for r in rows:
        p = tg_parse_link(r.get("link"))
        stats["total"] += 1
        if not p.get("key"):
            stats["invalid"].append(r.get("link"))
            continue
        row_no = r.get("row_no")
        try:
            row_no = int(float(row_no)) if row_no not in (None, "") else None
        except ValueError:
            row_no = None
        meta = {k: r.get(k) for k in ("section", "name", "declared_type", "category", "language",
                                      "declared_members", "discovery_source", "note")}
        old = con.execute("SELECT ch_id FROM tg_channels WHERE key=?", (p["key"],)).fetchone()
        if old:
            sets = {k: v for k, v in meta.items() if v not in (None, "")}
            if row_no is not None:
                sets["row_no"] = row_no
            if sets:
                con.execute(f"UPDATE tg_channels SET {', '.join(k + '=?' for k in sets)} WHERE ch_id=?",
                            (*sets.values(), old["ch_id"]))
            stats["updated"] += 1
        else:
            if row_no is None:
                row_no = (con.execute("SELECT MAX(row_no) m FROM tg_channels").fetchone()["m"] or 0) + 1
            con.execute("INSERT INTO tg_channels(key, username, invite_hash, link, kind, row_no, section, name, declared_type,"
                        " category, language, declared_members, discovery_source, note, status, added_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (p["key"], p.get("username"), p.get("invite_hash"), p["link"], p["kind"], row_no,
                         meta["section"], meta["name"], meta["declared_type"], meta["category"], meta["language"],
                         meta["declared_members"], meta["discovery_source"], meta["note"],
                         "skipped" if p["kind"] in ("bot", "invalid") else "new", tg_now()))
            stats["added"] += 1
    con.commit()
    return stats


def tg_channels(con, ch_ids=None, enabled_only=False) -> list[dict]:
    q, a = "SELECT * FROM tg_channels WHERE 1=1", []
    if ch_ids:
        q += f" AND ch_id IN ({','.join('?' * len(ch_ids))})"
        a += list(ch_ids)
    if enabled_only:
        q += " AND enabled=1"
    return [dict(r) for r in con.execute(q + " ORDER BY COALESCE(row_no, 999999), ch_id", a)]


# ------------------------------------------------------------------ tiny DOM for the web preview
TG_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


class TgNode:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.children, self.parent = tag, attrs, [], parent

    @property
    def classes(self) -> list:
        return (self.attrs.get("class") or "").split()

    def has(self, c: str) -> bool:
        return c in self.classes

    def walk(self):
        yield self
        for ch in self.children:
            if isinstance(ch, TgNode):
                yield from ch.walk()

    def all(self, cls: str | None = None, tag: str | None = None) -> list:
        return [n for n in self.walk() if n is not self and (cls is None or n.has(cls)) and (tag is None or n.tag == tag)]

    def first(self, cls: str | None = None, tag: str | None = None):
        for n in self.walk():
            if n is not self and (cls is None or n.has(cls)) and (tag is None or n.tag == tag):
                return n
        return None

    def inside(self, cls: str) -> bool:
        p = self.parent
        while p is not None:
            if p.has(cls):
                return True
            p = p.parent
        return False

    def text(self) -> str:
        out = []

        def rec(n):
            for ch in n.children:
                if isinstance(ch, str):
                    out.append(ch)
                elif ch.tag == "br":
                    out.append("\n")
                elif ch.tag in ("script", "style"):
                    continue
                else:
                    rec(ch)
                    if ch.tag in ("div", "p") and out and not out[-1].endswith("\n"):
                        out.append("\n")
        rec(self)
        return re.sub(r"[ \t\u00a0]+\n", "\n", "".join(out)).strip()


class _TgBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = TgNode("root", {}, None)
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        n = TgNode(tag, {k: (v or "") for k, v in attrs}, self.cur)
        self.cur.children.append(n)
        if tag not in TG_VOID:
            self.cur = n

    def handle_endtag(self, tag):
        x = self.cur
        while x is not self.root and x.tag != tag:
            x = x.parent
        if x is not self.root:
            self.cur = x.parent

    def handle_data(self, data):
        self.cur.children.append(data)


def tg_dom(html_text: str) -> TgNode:
    b = _TgBuilder()
    b.feed(html_text)
    b.close()
    return b.root


def tg_count(s: str | None) -> int | None:
    s = (s or "").replace("\u00a0", " ").strip()
    m = re.search(r"(\d[\d ,.]*\d|\d)\s*([KkMm])?(?![A-Za-z])", s)
    if not m:
        return None
    num = m.group(1).replace(" ", "").replace(",", "")
    try:
        v = float(num)
    except ValueError:
        return None
    mult = {"k": 1e3, "m": 1e6}.get((m.group(2) or "").lower(), 1)
    return int(round(v * mult))


def _tg_bg_url(style: str) -> str | None:
    m = re.search(r"background-image:\s*url\(['\"]?([^'\")]+)", style or "")
    return m.group(1) if m else None


def tg_parse_preview(html_text: str, username: str) -> dict:
    """Parse one t.me/s/<username> page. Returns info, posts (newest last as on the page), cursors."""
    root = tg_dom(html_text)
    info: dict = {}
    t = root.first("tgme_channel_info_header_title") or root.first("tgme_page_title")
    if t:
        info["title"] = t.text()
    d = root.first("tgme_channel_info_description") or root.first("tgme_page_description")
    if d:
        info["description"] = d.text()
    for c in root.all("tgme_channel_info_counter"):
        typ = (c.first("counter_type").text() if c.first("counter_type") else "").lower()
        val = tg_count(c.first("counter_value").text() if c.first("counter_value") else "")
        if typ.startswith(("subscriber", "member")):
            info["subscribers"] = val
            info["is_group"] = typ.startswith("member")
    extra = root.first("tgme_page_extra")
    if extra and "subscribers" not in info:
        et = extra.text().lower()
        info["subscribers"] = tg_count(et)
        info["is_group"] = "member" in et
    history = root.first("tgme_channel_history") is not None or root.first("tgme_widget_message") is not None
    posts = []
    for m in root.all("tgme_widget_message"):
        dp = m.attrs.get("data-post") or ""
        if "/" not in dp:
            continue
        try:
            mid = int(dp.rsplit("/", 1)[1])
        except ValueError:
            continue
        p = {"msg_id": mid, "text": "", "media_type": None, "media": [], "links": [], "views": None,
             "forwards": None, "replies": None, "author": None, "sender_id": None, "forwarded_from": None,
             "reply_to": None, "edited": 0, "edit_date": None, "grouped_id": None, "date": None,
             "url": f"https://t.me/{username}/{mid}"}
        if m.has("service_message"):
            p["media_type"] = "service"
        for tn in m.all("tgme_widget_message_text"):
            if tn.has("js-message_reply_text") or tn.inside("tgme_widget_message_reply") \
                    or tn.inside("tgme_widget_message_link_preview"):
                continue
            p["text"] = tn.text()
            p["links"] = [a.attrs.get("href") for a in tn.all(tag="a") if a.attrs.get("href", "").startswith("http")]
            break
        tm = m.first("tgme_widget_message_date")
        tnode = tm.first(tag="time") if tm else m.first(tag="time")
        if tnode is not None and tnode.attrs.get("datetime"):
            p["date"] = tg_utc(tnode.attrs["datetime"])
        v = m.first("tgme_widget_message_views")
        if v:
            p["views"] = tg_count(v.text())
        meta = m.first("tgme_widget_message_meta")
        if meta and any(isinstance(c, str) and "edited" in c.lower() for c in meta.children):
            p["edited"] = 1
        a = m.first("tgme_widget_message_from_author")
        if a:
            p["author"] = a.text()
        fw = m.first("tgme_widget_message_forwarded_from_name") or m.first("tgme_widget_message_forwarded_from")
        if fw:
            p["forwarded_from"] = re.sub(r"^Forwarded from\s*", "", fw.text()).strip()
            if fw.attrs.get("href"):
                p["forwarded_from"] += f" ({fw.attrs['href']})"
        rp = m.first("tgme_widget_message_reply")
        if rp is not None:
            mm = re.search(r"/(\d+)(?:\?|$)", rp.attrs.get("href", ""))
            p["reply_to"] = int(mm.group(1)) if mm else None
        media = []
        for ph in m.all("tgme_widget_message_photo_wrap"):
            media.append(("photo", _tg_bg_url(ph.attrs.get("style")) or ph.attrs.get("href")))
        for vd in m.all("tgme_widget_message_video_player"):
            src = vd.first(tag="video")
            dur = vd.first("message_video_duration")
            media.append(("video", ((src.attrs.get("src") if src else None) or vd.attrs.get("href") or "")
                          + (f" [{dur.text()}]" if dur else "")))
        for rv in m.all("tgme_widget_message_roundvideo_player"):
            media.append(("video_note", rv.attrs.get("href")))
        for vc in m.all("tgme_widget_message_voice_player"):
            media.append(("voice", (vc.first("tgme_widget_message_voice_duration").text()
                                    if vc.first("tgme_widget_message_voice_duration") else "")))
        for dc in m.all("tgme_widget_message_document_wrap"):
            title = dc.first("tgme_widget_message_document_title")
            ext = dc.first("tgme_widget_message_document_extra")
            media.append(("document", " ".join(x.text() for x in (title, ext) if x)))
        for st in m.all("tgme_widget_message_sticker_wrap"):
            media.append(("sticker", ""))
        poll = m.first("tgme_widget_message_poll")
        if poll:
            q = poll.first("tgme_widget_message_poll_question")
            opts = [o.text() for o in poll.all("tgme_widget_message_poll_option_text")]
            media.append(("poll", ((q.text() if q else "") + (" | " + " / ".join(opts) if opts else ""))))
        if m.first("tgme_widget_message_location_wrap") or m.first("tgme_widget_message_location"):
            media.append(("location", ""))
        lp = m.first("tgme_widget_message_link_preview")
        if lp:
            parts = [x.text() for x in (lp.first("link_preview_site_name"), lp.first("link_preview_title"),
                                        lp.first("link_preview_description")) if x]
            media.append(("link_preview", (lp.attrs.get("href") or "") + (" — " + " | ".join(parts) if parts else "")))
        ns = m.first("message_media_not_supported_label") or m.first("message_media_not_supported")
        if ns and not media:
            media.append(("unsupported", "فقط در اپ تلگرام قابل مشاهده"))
        if media:
            p["media_type"] = p["media_type"] or ",".join(sorted({k for k, _ in media}))
            p["media"] = [f"{k}: {v}" if v else k for k, v in media]
        if p["media_type"] is None:
            p["media_type"] = "text"
        p["hashtags"] = sorted(set(re.findall(r"#[\w\u0600-\u06FF]+", p["text"])))
        posts.append(p)
    before = None
    for more in root.all("tme_messages_more"):
        if (more.attrs.get("data-before") or "").isdigit():
            before = int(more.attrs["data-before"])
            break
    return {"info": info, "posts": posts, "has_history": history, "before": before}


# ------------------------------------------------------------------ classification (freight discovery)
_TG_ARABIC = re.compile(r"[\u0600-\u06FF]")
_TG_LETTER = re.compile(r"[^\W\d_]")


def tg_make_classifier(gaz):
    """Returns f(text, utc_date) -> {klass, class_conf, fields} using the phase-1 rule extractor."""
    def run(text: str, date: str | None) -> dict:
        if not text or not text.strip():
            return {"klass": None, "class_conf": None, "fields": None}
        letters = _TG_LETTER.findall(text)
        if letters and sum(1 for c in letters if _TG_ARABIC.match(c)) / len(letters) < 0.3:
            return {"klass": "NON_FA", "class_conf": None, "fields": None}
        norm, idx = normalize_text(text)
        pub = dt.date.fromisoformat(date[:10]) if date else None
        try:
            fields, _ = validate_fields(norm, idx, extract(norm, pub, gaz))
            c = classify_post(norm, fields, {})
            intl, _why = is_international(norm, fields, location_countries(fields, gaz))
        except Exception as e:  # a parser problem must never stop collection
            return {"klass": None, "class_conf": None, "fields": json.dumps({"error": str(e)[:200]})}

        def tx(k):
            v = fields.get(k)
            return v.get("text") if isinstance(v, dict) else None

        cont = (fields.get("containers") or {}).get("value") if isinstance(fields.get("containers"), dict) else None
        summary = {"origin": tx("origin"), "destination": tx("destination"), "commodity": tx("commodity"),
                   "quantity_t": (fields.get("quantity_t") or {}).get("value"),
                   "containers": cont.get("count") if isinstance(cont, dict) else None,
                   "mode": (fields.get("mode") or {}).get("value"),
                   "phones": [p.get("value") for p in fields.get("phones", [])],
                   "international": bool(intl)}
        return {"klass": c["class"], "class_conf": round(float(c["confidence"]), 3),
                "fields": json.dumps(summary, ensure_ascii=False)}
    return run


def tg_is_freight(klass: str | None) -> bool:
    return bool(klass) and klass.startswith("DEMAND")


# ------------------------------------------------------------------ saving posts
def tg_upsert_posts(con, ch_id: int, posts: list[dict], run_id: int | None, method: str, classify=None) -> tuple[int, int]:
    new = upd = 0
    now = tg_now()
    for p in posts:
        text = p.get("text") or ""
        media = p.get("media")
        media = "\n".join(media) if isinstance(media, list) else (media or "")
        links = p.get("links")
        links = "\n".join(links) if isinstance(links, list) else (links or "")
        tags = p.get("hashtags")
        tags = " ".join(tags) if isinstance(tags, list) else (tags or "")
        old = con.execute("SELECT text FROM tg_posts WHERE ch_id=? AND msg_id=?", (ch_id, p["msg_id"])).fetchone()
        if old is None:
            c = classify(text, p.get("date")) if classify else {"klass": None, "class_conf": None, "fields": None}
            con.execute(
                "INSERT INTO tg_posts(ch_id, msg_id, date, text, text_fold, media_type, media, views, forwards, replies,"
                " author, sender_id, forwarded_from, reply_to, edited, edit_date, grouped_id, links, hashtags, url,"
                " method, fetched_at, updated_at, run_id, klass, class_conf, fields)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ch_id, p["msg_id"], p.get("date"), text, fold(text), p.get("media_type"), media, p.get("views"),
                 p.get("forwards"), p.get("replies"), p.get("author"), p.get("sender_id"), p.get("forwarded_from"),
                 p.get("reply_to"), int(bool(p.get("edited"))), p.get("edit_date"), p.get("grouped_id"), links, tags,
                 p.get("url"), method, now, now, run_id, c["klass"], c["class_conf"], c["fields"]))
            new += 1
            continue
        changed = (old["text"] or "") != text and (text or not old["text"])
        if changed:
            con.execute("INSERT INTO tg_post_versions(ch_id, msg_id, text, replaced_at) VALUES(?,?,?,?)",
                        (ch_id, p["msg_id"], old["text"], now))
            c = classify(text, p.get("date")) if classify else {"klass": None, "class_conf": None, "fields": None}
            con.execute("UPDATE tg_posts SET text=?, text_fold=?, edited=1, klass=?, class_conf=?, fields=?, updated_at=?,"
                        " media_type=COALESCE(?, media_type), media=CASE WHEN ?<>'' THEN ? ELSE media END"
                        " WHERE ch_id=? AND msg_id=?",
                        (text, fold(text), c["klass"], c["class_conf"], c["fields"], now, p.get("media_type"),
                         media, media, ch_id, p["msg_id"]))
            upd += 1
        con.execute("UPDATE tg_posts SET views=COALESCE(?, views), forwards=COALESCE(?, forwards),"
                    " replies=COALESCE(?, replies), edited=MAX(edited, ?), edit_date=COALESCE(?, edit_date)"
                    " WHERE ch_id=? AND msg_id=?",
                    (p.get("views"), p.get("forwards"), p.get("replies"), int(bool(p.get("edited"))),
                     p.get("edit_date"), ch_id, p["msg_id"]))
    con.commit()
    return new, upd


def tg_refresh_counts(con, ch_id: int) -> None:
    r = con.execute("SELECT COUNT(*) n, MIN(msg_id) a, MAX(msg_id) b, MIN(date) d1, MAX(date) d2,"
                    " SUM(CASE WHEN klass LIKE 'DEMAND%' THEN 1 ELSE 0 END) f FROM tg_posts WHERE ch_id=?",
                    (ch_id,)).fetchone()
    con.execute("UPDATE tg_channels SET n_posts=?, min_id=?, max_id=?, first_post_at=?, last_post_at=?, n_freight=?"
                " WHERE ch_id=?", (r["n"], r["a"], r["b"], r["d1"], r["d2"], r["f"] or 0, ch_id))
    con.commit()


def tg_set(con, ch_id: int, **kw) -> None:
    if kw:
        con.execute(f"UPDATE tg_channels SET {', '.join(k + '=?' for k in kw)} WHERE ch_id=?", (*kw.values(), ch_id))
        con.commit()


def tg_update_info(con, ch_id: int, info: dict, method: str) -> None:
    kw = {k: info[k] for k in ("title", "description", "subscribers") if info.get(k) not in (None, "")}
    if "is_group" in info:
        kw["is_group"] = int(bool(info["is_group"]))
    kw["method"] = method
    tg_set(con, ch_id, **kw)


# ------------------------------------------------------------------ web method
class TgWebClient:
    """HTTP client for t.me with per-request delay + jitter, 429 Retry-After, back-off, cancel."""

    def __init__(self, settings: dict, cancel=None, log=print, session=None, sleep=time.sleep):
        self.s = settings
        self.cancel, self.log, self._sleep_fn = cancel, log, sleep
        if session is None:
            import requests
            session = requests.Session()
            if settings.get("proxy"):
                session.proxies = {"http": settings["proxy"], "https": settings["proxy"]}
        self.session = session
        self.ua = settings.get("user_agent") or \
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 SmartFreightDiscovery/1.0"
        self._last = 0.0
        self._robots = None
        self.requests = 0

    def sleep(self, sec: float) -> None:
        end = time.monotonic() + sec
        while True:
            if self.cancel is not None and self.cancel.is_set():
                raise TgCancelled()
            left = end - time.monotonic()
            if left <= 0:
                return
            self._sleep_fn(min(0.5, left))

    def robots_ok(self, path: str) -> bool:
        if not self.s.get("respect_robots", True):
            return True
        if self._robots is None:
            from urllib import robotparser
            rp = robotparser.RobotFileParser()
            try:
                r = self.session.get("https://t.me/robots.txt", timeout=self.s["timeout_s"], headers={"User-Agent": self.ua})
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except Exception:
                rp.parse([])
            self._robots = rp
        return self._robots.can_fetch(self.ua, "https://t.me" + path)

    def get(self, url: str) -> tuple[int, str]:
        wait = float(self.s["delay_s"]) + random.uniform(0, float(self.s["jitter_s"])) - (time.monotonic() - self._last)
        if wait > 0 and self._last:
            self.sleep(wait)
        err = None
        for attempt in range(int(self.s["retries"])):
            if self.cancel is not None and self.cancel.is_set():
                raise TgCancelled()
            self._last = time.monotonic()
            self.requests += 1
            try:
                r = self.session.get(url, timeout=float(self.s["timeout_s"]),
                                     headers={"User-Agent": self.ua, "Accept-Language": "en-US,en;q=0.8,fa;q=0.6"})
            except Exception as e:  # network error
                err = e
                self.log(f"خطای شبکه ({type(e).__name__}); تلاش دوباره")
                self.sleep(min(60, 5 * 2 ** attempt))
                continue
            if r.status_code == 429:
                ra = (getattr(r, "headers", {}) or {}).get("Retry-After")
                pause = float(ra) if ra and str(ra).isdigit() else 60 * (attempt + 1)
                self.log(f"t.me محدودیت نرخ اعلام کرد؛ {pause:.0f} ثانیه صبر")
                self.sleep(pause)
                err = RuntimeError("HTTP 429")
                continue
            if r.status_code >= 500:
                err = RuntimeError(f"HTTP {r.status_code}")
                self.sleep(min(60, 5 * 2 ** attempt))
                continue
            return r.status_code, r.text
        raise TgError(f"دریافت ناموفق پس از {self.s['retries']} تلاش: {err}")


def _tg_since(settings) -> dt.date | None:
    return tg_parse_date(settings.get("since_date")) if settings.get("since_date") else None


def tg_collect_web(con, ch: dict, mode: str, settings: dict, client: TgWebClient, run_id: int | None,
                   classify=None, progress=None, archive=None) -> dict:
    user = ch["username"]
    if not client.robots_ok(f"/s/{user}"):
        raise TgError("robots.txt تلگرام اجازه دریافت این نشانی را نمی‌دهد")
    st = {"pages": 0, "new": 0, "updated": 0, "complete": False, "gap": False, "stopped": None}
    since = _tg_since(settings)
    max_posts = int(settings["max_posts_per_channel"]) or None
    max_pages = int(settings["max_pages_per_run"]) or None

    def fetch(before=None):
        url = f"https://t.me/s/{user}" + (f"?before={before}" if before else "")
        status, text = client.get(url)
        st["pages"] += 1
        if archive is not None:
            try:
                archive(url, text)
            except Exception:
                pass  # an archive fault must never stop collection
        if status == 404:
            raise TgNotFound("کانال پیدا نشد (404)")
        if status >= 400:
            raise TgError(f"HTTP {status}")
        return tg_parse_preview(text, user)

    def save(posts, cut_since=False):
        keep = [p for p in posts if not (cut_since and since and p.get("date") and p["date"][:10] < since.isoformat())]
        n, u = tg_upsert_posts(con, ch["ch_id"], keep, run_id, "web", classify)
        st["new"] += n
        st["updated"] += u
        if progress:
            progress(dict(st))

    def limited() -> bool:
        if max_pages and st["pages"] >= max_pages:
            st["stopped"] = f"سقف {max_pages} صفحه در هر اجرا؛ اجرای بعدی از همین‌جا ادامه می‌دهد"
            st["resume"] = True
            return True
        if max_posts and con.execute("SELECT COUNT(*) c FROM tg_posts WHERE ch_id=?", (ch["ch_id"],)).fetchone()["c"] >= max_posts:
            st["stopped"] = f"سقف {max_posts} پست"
            return True
        return False

    p = fetch()
    tg_update_info(con, ch["ch_id"], p["info"], "web")
    if not p["has_history"] and not p["info"].get("title"):
        raise TgNotFound("یوزرنیم پیدا نشد یا صفحه عمومی ندارد")
    if not p["has_history"] or (not p["posts"] and p["info"].get("is_group")):
        raise TgNoPreview("گروه است و پیش‌نمایش وب ندارد؛ روش API لازم است" if p["info"].get("is_group")
                          else "پیش‌نمایش وب این کانال بسته است یا کانال خصوصی/حذف‌شده است؛ روش API لازم است")
    hi, lo, done = ch.get("hi_mark"), ch.get("lo_mark"), bool(ch.get("backfill_done"))
    ids = [x["msg_id"] for x in p["posts"]]
    top = max(ids) if ids else hi
    if hi is None:                                     # never collected
        save(p["posts"], True)
        hi, lo = top, (min(ids) if ids else None)
        done = not ids or lo <= 1
        tg_set(con, ch["ch_id"], hi_mark=hi, lo_mark=lo, backfill_done=int(done))
        budget = (int(settings["update_first_pages"]) - 1) if mode == "update" else None
    else:                                              # walk newest -> hi_mark
        save(p["posts"])
        cur_min = min(ids) if ids else hi
        limit = int(settings["update_max_pages"]) or None
        while ids and cur_min > hi + 1:
            if limit and st["pages"] >= limit:
                st["gap"] = True
                break
            p = fetch(cur_min)
            ids = [x["msg_id"] for x in p["posts"]]
            if not ids:
                break
            save(p["posts"])
            cur_min = min(ids)
        if not st["gap"]:
            hi = max(top or hi, hi)
            tg_set(con, ch["ch_id"], hi_mark=hi)
        budget = None if mode == "full" else 0
    # walk below lo_mark (full extraction, or the first pages of a new channel in update mode)
    while not done and lo and (budget is None or budget > 0):
        if limited():
            break
        p = fetch(lo)
        ids = [x["msg_id"] for x in p["posts"] if x["msg_id"] < lo]
        if not ids:
            done = True
            break
        save([x for x in p["posts"] if x["msg_id"] < lo], True)
        lo = min(ids)
        oldest = min((x["date"] for x in p["posts"] if x.get("date")), default=None)
        done = lo <= 1
        tg_set(con, ch["ch_id"], lo_mark=lo, backfill_done=int(done))
        if budget is not None:
            budget -= 1
        if since and oldest and oldest[:10] < since.isoformat():
            st["stopped"] = f"رسیدن به تاریخ {settings['since_date']}"
            break
    tg_set(con, ch["ch_id"], lo_mark=lo, backfill_done=int(done))
    st["complete"] = done
    return st


# ------------------------------------------------------------------ api method (Telethon)
def tg_proxy_tuple(proxy: str):
    if not proxy:
        return None
    u = urlparse(proxy)
    scheme = {"socks5": "socks5", "socks5h": "socks5", "http": "http", "https": "http"}.get(u.scheme)
    return (scheme, u.hostname, u.port) if scheme else None


def tg_api_available(settings: dict) -> tuple[bool, str]:
    try:
        import telethon  # noqa: F401
    except ImportError:
        return False, "کتابخانه telethon نصب نیست (pip install telethon)"
    if not (str(settings.get("api_id")).strip() and settings.get("api_hash")):
        return False, "api_id و api_hash در تنظیمات وارد نشده‌اند"
    return True, ""


def tg_message_to_post(m, username: str | None, peer_id=None) -> dict:
    g = lambda o, a: getattr(o, a, None)  # noqa: E731
    media = []
    if g(m, "photo") is not None:
        media.append("photo")
    for kind in ("video_note", "voice", "audio", "sticker", "gif", "video"):
        if g(m, kind) is not None:
            media.append(kind)
            break
    else:
        if g(m, "document") is not None:
            f = g(m, "file")
            name = g(f, "name") if f is not None else None
            size = g(f, "size") if f is not None else None
            media.append("document: " + (name or "") + (f" ({size / 1e6:.1f} MB)" if size else ""))
    poll = g(m, "poll")
    if poll is not None:
        q = g(g(poll, "poll"), "question")
        q = g(q, "text") if q is not None and not isinstance(q, str) else q
        media.append(f"poll: {q or ''}")
    if g(m, "geo") is not None or g(m, "venue") is not None:
        media.append("location")
    wp = g(m, "web_preview")
    if wp is not None:
        media.append(f"link_preview: {g(wp, 'url') or ''} — {g(wp, 'title') or ''}")
    action = g(m, "action")
    mtype = "service" if action is not None else (",".join(sorted({x.split(':')[0] for x in media})) if media else "text")
    if action is not None:
        media.append(type(action).__name__)
    fwd = None
    fh = g(m, "fwd_from")
    if fh is not None:
        fwd = g(fh, "from_name")
        fo = g(m, "forward")
        chat = g(fo, "chat") if fo is not None else None
        sender = g(fo, "sender") if fo is not None else None
        for ent in (chat, sender):
            if ent is not None and not fwd:
                fwd = g(ent, "title") or " ".join(x for x in (g(ent, "first_name"), g(ent, "last_name")) if x)
                if g(ent, "username"):
                    fwd += f" (@{g(ent, 'username')})"
        fwd = fwd or "بازارسال"
    snd = g(m, "sender")
    sender_name = None
    if snd is not None:
        sender_name = g(snd, "title") or " ".join(x for x in (g(snd, "first_name"), g(snd, "last_name")) if x) or None
        if g(snd, "username"):
            sender_name = (sender_name or "") + f" (@{g(snd, 'username')})"
    rep = g(m, "replies")
    text = g(m, "message") or ""
    links = re.findall(r"https?://\S+", text)
    mid = int(g(m, "id"))
    url = f"https://t.me/{username}/{mid}" if username else (f"https://t.me/c/{peer_id}/{mid}" if peer_id else None)
    return {"msg_id": mid, "date": tg_utc(g(m, "date")), "text": text, "media_type": mtype, "media": media,
            "views": g(m, "views"), "forwards": g(m, "forwards"), "replies": g(rep, "replies") if rep is not None else None,
            "author": g(m, "post_author") or sender_name, "sender_id": str(g(m, "sender_id") or "") or None,
            "forwarded_from": fwd, "reply_to": g(m, "reply_to_msg_id"), "edited": int(g(m, "edit_date") is not None),
            "edit_date": tg_utc(g(m, "edit_date")), "grouped_id": str(g(m, "grouped_id")) if g(m, "grouped_id") else None,
            "links": links, "hashtags": sorted(set(re.findall(r"#[\w\u0600-\u06FF]+", text))), "url": url}


async def tg_resolve_entity(client, ch: dict, settings: dict):
    if ch["kind"] == "invite":
        from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
        r = await client(CheckChatInviteRequest(ch["invite_hash"]))
        chat = getattr(r, "chat", None)
        if chat is not None and type(r).__name__ == "ChatInviteAlready":
            return chat
        if not settings.get("join_invites"):
            raise TgNeedsJoin("لینک دعوت است؛ برای خواندن باید حساب شما عضو شود. "
                              "در تنظیمات «عضویت خودکار در لینک‌های دعوت» را روشن کنید یا دستی عضو شوید.")
        upd = await client(ImportChatInviteRequest(ch["invite_hash"]))
        return upd.chats[0]
    try:
        return await client.get_entity(ch["username"])
    except (ValueError, TypeError) as e:
        raise TgNotFound(f"یوزرنیم پیدا نشد: {e}") from e


async def tg_entity_info(client, entity) -> dict:
    info = {"title": getattr(entity, "title", None),
            "is_group": bool(getattr(entity, "megagroup", False) or type(entity).__name__ == "Chat"),
            "subscribers": getattr(entity, "participants_count", None)}
    try:
        from telethon.tl.functions.channels import GetFullChannelRequest
        full = await client(GetFullChannelRequest(entity))
        info["subscribers"] = getattr(full.full_chat, "participants_count", None) or info["subscribers"]
        info["description"] = getattr(full.full_chat, "about", None)
    except Exception:
        pass
    return info


async def tg_collect_api(client, con, ch: dict, mode: str, settings: dict, run_id: int | None,
                         classify=None, progress=None, cancel=None) -> dict:
    st = {"pages": 0, "new": 0, "updated": 0, "complete": False, "gap": False, "stopped": None}
    entity = await tg_resolve_entity(client, ch, settings)
    tg_update_info(con, ch["ch_id"], await tg_entity_info(client, entity), "api")
    username = getattr(entity, "username", None) or ch.get("username")
    peer = getattr(entity, "id", None)
    since = _tg_since(settings)
    max_posts = int(settings["max_posts_per_channel"]) or None
    hi, lo, done = ch.get("hi_mark"), ch.get("lo_mark"), bool(ch.get("backfill_done"))
    batch: list = []

    def flush():
        if batch:
            n, u = tg_upsert_posts(con, ch["ch_id"], batch, run_id, "api", classify)
            st["new"] += n
            st["updated"] += u
            st["pages"] += 1
            batch.clear()
            if progress:
                progress(dict(st))

    def check():
        if cancel is not None and cancel.is_set():
            raise TgCancelled()

    if hi is None:
        limit = int(settings["update_first_pages"]) * 20 if mode == "update" else None
        seen_min = seen_max = None
        count, exhausted = 0, True
        async for m in client.iter_messages(entity, limit=limit):
            check()
            p = tg_message_to_post(m, username, peer)
            if since and p["date"] and p["date"][:10] < since.isoformat():
                exhausted, st["stopped"] = False, f"رسیدن به تاریخ {settings['since_date']}"
                break
            if max_posts and count >= max_posts:
                exhausted, st["stopped"] = False, f"سقف {max_posts} پست"
                break
            batch.append(p)
            count += 1
            seen_max = p["msg_id"] if seen_max is None else max(seen_max, p["msg_id"])
            seen_min = p["msg_id"] if seen_min is None else min(seen_min, p["msg_id"])
            if len(batch) >= 100:
                flush()
                tg_set(con, ch["ch_id"], hi_mark=seen_max, lo_mark=seen_min)
        flush()
        if limit is not None and count >= limit:
            exhausted = False                          # update budget used; older posts remain
        hi, lo, done = seen_max, seen_min, exhausted
        tg_set(con, ch["ch_id"], hi_mark=hi, lo_mark=lo, backfill_done=int(done))
    else:
        top = hi
        async for m in client.iter_messages(entity, min_id=hi):
            check()
            p = tg_message_to_post(m, username, peer)
            batch.append(p)
            top = max(top, p["msg_id"])
            if len(batch) >= 100:
                flush()
        flush()
        async for m in client.iter_messages(entity, limit=int(settings["recheck_posts"]) or 1):
            batch.append(tg_message_to_post(m, username, peer))
        flush()
        hi = top
        tg_set(con, ch["ch_id"], hi_mark=hi)
        if mode == "full" and not done and lo:
            exhausted = True
            async for m in client.iter_messages(entity, offset_id=lo, limit=None):
                check()
                p = tg_message_to_post(m, username, peer)
                if since and p["date"] and p["date"][:10] < since.isoformat():
                    exhausted = False
                    st["stopped"] = f"رسیدن به تاریخ {settings['since_date']}"
                    break
                batch.append(p)
                lo = min(lo, p["msg_id"])
                if len(batch) >= 100:
                    flush()
                    tg_set(con, ch["ch_id"], lo_mark=lo)
                    if max_posts and con.execute("SELECT COUNT(*) c FROM tg_posts WHERE ch_id=?",
                                                 (ch["ch_id"],)).fetchone()["c"] >= max_posts:
                        exhausted = False
                        st["stopped"] = f"سقف {max_posts} پست"
                        break
            flush()
            done = exhausted
            tg_set(con, ch["ch_id"], lo_mark=lo, backfill_done=int(done))
    st["complete"] = done
    return st


# ------------------------------------------------------------------ job runner
def tg_choose_method(ch: dict, method: str, api_ok: bool) -> tuple[str | None, str]:
    if ch["kind"] == "bot":
        return None, "ربات است؛ ربات‌ها تاریخچه پیام عمومی ندارند"
    if ch["kind"] == "invalid":
        return None, "لینک نامعتبر"
    if method == "web":
        return (None, "لینک دعوت با روش وب قابل خواندن نیست") if ch["kind"] == "invite" else ("web", "")
    if method == "api":
        return ("api", "") if api_ok else (None, "روش API آماده نیست: ورود به حساب تلگرام لازم است")
    if ch["kind"] == "invite":
        return ("api", "") if api_ok else (None, "لینک دعوت فقط با روش API (ورود به حساب تلگرام) خوانده می‌شود")
    if ch.get("status") in ("no_preview", "needs_api") and api_ok:
        return "api", ""
    return "web", ""


class TgRunner:
    """Runs one extraction job (sequential, cancellable). Use from a worker thread or the CLI."""

    def __init__(self, db_path, settings: dict, classify=None, log=print, progress=None, cancel=None,
                 web_session=None, api_client_factory=None, ingest=None, sleep=time.sleep, archive=None):
        self.db_path, self.s = db_path, settings
        self.classify, self.log, self.progress, self.cancel = classify, log, progress, cancel
        self.web_session, self.api_factory, self.ingest, self.sleep = web_session, api_client_factory, ingest, sleep
        self.archive = archive
        self._loop = self._client = None
        self.api_error = None

    # ---- api client (lazy, one per job)
    def _api(self):
        if self.api_error:
            raise TgNeedsApi(self.api_error)
        if self._client is None:
            try:
                self._loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)
                if self.api_factory:
                    self._client = self.api_factory()
                else:
                    from telethon import TelegramClient
                    self._client = TelegramClient(str(self.s["session_path"]), int(self.s["api_id"]), self.s["api_hash"],
                                                  proxy=tg_proxy_tuple(self.s.get("proxy")),
                                                  flood_sleep_threshold=int(self.s["flood_max_wait_s"]))
                self._loop.run_until_complete(self._client.connect())
                if not self._loop.run_until_complete(self._client.is_user_authorized()):
                    raise TgNeedsApi("حساب تلگرام وارد نشده است؛ از بخش تنظیمات «ورود به تلگرام» را انجام دهید")
            except TgNeedsApi as e:
                self.api_error = str(e)
                raise
            except Exception as e:
                self.api_error = f"اتصال به API تلگرام ناموفق: {e}"
                raise TgNeedsApi(self.api_error) from e
        return self._client

    def close(self):
        if self._client is not None and self._loop is not None:
            try:
                self._loop.run_until_complete(self._client.disconnect())
            except Exception:
                pass
        if self._loop is not None:
            self._loop.close()
        self._client = self._loop = None

    def run(self, mode: str, ch_ids=None, method: str | None = None, trigger: str = "manual") -> dict:
        assert mode in ("full", "update")
        method = method or self.s["method"]
        con = tg_connect(self.db_path)
        n_stale = con.execute("UPDATE tg_channels SET status='error',"
                              " last_error='اجرای قبلی ناتمام ماند؛ دوباره اجرا کنید' WHERE status='running'").rowcount
        con.commit()
        if n_stale:
            self.log(f"{n_stale} کانال از اجرای ناتمام قبلی به وضعیت خطا برگشت")
        chans = tg_channels(con, ch_ids, enabled_only=not ch_ids)
        run_id = con.execute("INSERT INTO tg_runs(mode, method, trigger, started_at, status, n_channels) VALUES(?,?,?,?,?,?)",
                             (mode, method, trigger, tg_now(), "running", len(chans))).lastrowid
        con.commit()
        api_ok, api_why = (True, "") if self.api_factory else tg_api_available(self.s)
        web = TgWebClient(self.s, self.cancel, self.log, self.web_session, self.sleep)
        tot = {"run_id": run_id, "channels": len(chans), "done": 0, "ok": 0, "new": 0, "updated": 0, "errors": 0,
               "current": None, "cancelled": False}
        self.log(f"شروع {'استخراج کامل' if mode == 'full' else 'به‌روزرسانی'} {len(chans)} کانال (روش {method})")
        try:
            for ch in chans:
                if self.cancel is not None and self.cancel.is_set():
                    tot["cancelled"] = True
                    break
                tot["current"] = ch.get("username") or ch["key"]
                started = tg_now()
                m, why = tg_choose_method(ch, method, api_ok)
                res, status, err = {"new": 0, "updated": 0, "pages": 0}, "ok", None
                if m is None:
                    status = "skipped" if ch["kind"] in ("bot", "invalid") else (
                        "needs_api" if not api_ok else "needs_join")
                    err = why + ("" if api_ok or ch["kind"] in ("bot", "invalid") else f" ({api_why})")
                else:
                    tg_set(con, ch["ch_id"], status="running")
                    try:
                        res = self._one(con, ch, mode, m, run_id, web, tot)
                    except TgNoPreview as e:
                        if method == "auto" and api_ok and not self.api_error:
                            self.log(f"{tot['current']}: پیش‌نمایش وب ندارد؛ تلاش با API")
                            try:
                                m = "api"
                                res = self._one(con, tg_channels(con, [ch["ch_id"]])[0], mode, "api", run_id, web, tot)
                            except TgCancelled:
                                raise
                            except TgError as e2:
                                status, err = e2.status, str(e2)
                            except Exception as e2:
                                status, err = "error", f"{type(e2).__name__}: {e2}"
                        else:
                            status, err = "no_preview", str(e) + ("" if api_ok else f" ({api_why})")
                    except TgCancelled:
                        tg_set(con, ch["ch_id"], status="cancelled")
                        tot["cancelled"] = True
                        con.execute("INSERT INTO tg_run_channels VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (run_id, ch["ch_id"], m, "cancelled", 0, 0, 0, None, started, tg_now()))
                        con.commit()
                        break
                    except TgError as e:
                        status, err = e.status, str(e)
                    except Exception as e:
                        status, err = "error", f"{type(e).__name__}: {e}"
                        if "FloodWait" in type(e).__name__:
                            err = f"تلگرام {getattr(e, 'seconds', '?')} ثانیه انتظار خواست (FloodWait); بعداً ادامه دهید"
                if status == "ok" and not res.get("complete") and mode == "full":
                    status = "partial" if res.get("resume") or res.get("stopped") is None else "ok"
                tg_refresh_counts(con, ch["ch_id"])
                kw = {"status": status, "last_error": err, "last_new": res.get("new", 0), "last_run_id": run_id}
                if status in ("ok", "partial"):
                    kw["last_update_at"] = tg_now()
                    if mode == "full":
                        kw["last_full_at"] = tg_now()
                tg_set(con, ch["ch_id"], **kw)
                con.execute("INSERT INTO tg_run_channels VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (run_id, ch["ch_id"], m, status, res.get("new", 0), res.get("updated", 0),
                             res.get("pages", 0), err, started, tg_now()))
                con.commit()
                tot["done"] += 1
                tot["new"] += res.get("new", 0)
                tot["updated"] += res.get("updated", 0)
                if status in ("ok", "partial"):
                    tot["ok"] += 1
                    note = f" — {res['stopped']}" if res.get("stopped") else (" — فاصله باقی ماند؛ دوباره به‌روزرسانی کنید" if res.get("gap") else "")
                    self.log(f"{tot['current']}: {res.get('new', 0)} پست تازه، {res.get('updated', 0)} ویرایش ({m}){note}")
                else:
                    tot["errors"] += 1
                    self.log(f"{tot['current']}: {TG_STATUS_FA.get(status, status)} — {err}")
                if self.ingest and res.get("new"):
                    try:
                        self.ingest(con, ch, run_id)
                    except Exception as e:
                        self.log(f"ورود به سامانه امتیازدهی ناموفق: {e}")
                if self.progress:
                    self.progress(dict(tot))
        finally:
            self.close()
            status = "cancelled" if tot["cancelled"] else "finished"
            con.execute("UPDATE tg_runs SET finished_at=?, status=?, n_ok=?, n_new=?, n_updated=?, n_errors=? WHERE run_id=?",
                        (tg_now(), status, tot["ok"], tot["new"], tot["updated"], tot["errors"], run_id))
            con.commit()
            con.close()
        tot["current"] = None
        self.log(f"پایان: {tot['ok']} موفق، {tot['errors']} ناموفق، {tot['new']} پست تازه" + (" (لغو شد)" if tot["cancelled"] else ""))
        return tot

    def _one(self, con, ch, mode, m, run_id, web, tot):
        def prog(st):
            if self.progress:
                self.progress(dict(tot, channel_pages=st["pages"], channel_new=st["new"]))
        if m == "web":
            return tg_collect_web(con, ch, mode, self.s, web, run_id, self.classify, prog, self.archive)
        client = self._api()
        return self._loop.run_until_complete(
            tg_collect_api(client, con, ch, mode, self.s, run_id, self.classify, prog, self.cancel))


def tg_items_for_pipeline(con, ch: dict, run_id: int, days: int) -> list[dict]:
    """New posts of this run (last `days` days) as pipeline items for source tg_channels (tier D)."""
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    rows = con.execute("SELECT * FROM tg_posts WHERE ch_id=? AND run_id=? AND ingested=0 AND date>=? AND text<>''",
                       (ch["ch_id"], run_id, since)).fetchall()
    who = ch.get("username") or ch["key"]
    items = [{"kind": "post", "external_id": f"{who}:{r['msg_id']}", "text": r["text"],
              "published_at": (r["date"] or "").replace(" ", "T") or None, "publisher": f"tg:{who}",
              "forwarded_from": r["forwarded_from"], "url": r["url"], "title": None,
              "meta": {"channel": ch.get("title") or ch.get("name")}} for r in rows]
    return items


def tg_mark_ingested(con, ch_id: int, run_id: int) -> None:
    con.execute("UPDATE tg_posts SET ingested=1 WHERE ch_id=? AND run_id=?", (ch_id, run_id))
    con.commit()
