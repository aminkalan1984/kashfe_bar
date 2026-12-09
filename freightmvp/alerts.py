"""Automatic alerts (spec §20-10).

A fresh opportunity that passes the rules is pushed at once to the channels the operator enabled:

  * Telegram bot (optional proxy)  * Bale bot (reachable from inside Iran)
  * SMTP email (one digest per round)  * JSON webhook signed with HMAC-SHA256

Rules: minimum score, routes to show, Iran-related only, maximum age, cap per round, quiet hours
in Tehran time, and a second "confirmed" alert when an opportunity moves to the direct route.
`alerts_sent` has a unique key per opportunity, channel and kind, so a retry never sends twice.

Secrets live in the `meta` table (key `alert_channels`); the API returns only whether a secret is
set, never the value.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import smtplib
import ssl
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import requests

from .score import ROUTE_FA
from .store import Store, utcnow

MODE_FA = {"road": "جاده‌ای", "rail": "ریلی", "sea": "دریایی", "air": "هوایی", "multimodal": "ترکیبی"}
TEHRAN = ZoneInfo("Asia/Tehran")

DEFAULTS = {
    "enabled": False,
    "min_score": 0.4,
    "routes": ["direct", "human_review"],
    "iran_only": True,
    "max_age_h": 72,
    "max_per_round": 15,
    "quiet_hours": None,          # [from_hour, to_hour] in Tehran time, e.g. [23, 7]
    "webhook_url": "",
    "retries": 3,
}
SECRET_FIELDS = ("telegram_token", "bale_token", "smtp_password", "webhook_secret")


# ------------------------------------------------------------------ settings
def settings(store: Store, cfg: dict | None = None) -> dict:
    """Config defaults, then what the operator saved in the app."""
    base = dict(DEFAULTS)
    base.update({k: v for k, v in (cfg or {}).items() if k in DEFAULTS})
    raw = store.get_meta("alert_settings")
    if raw:
        try:
            saved = json.loads(raw)
            base.update({k: v for k, v in saved.items() if k in DEFAULTS})
        except ValueError:
            pass
    ch = channels(store)
    value = store.get_meta("alerts_enabled")
    base["enabled"] = (value == "1") if value is not None else bool(base.get("enabled"))
    base["channels"] = public_channels(store)
    base["any_channel"] = any(v.get("set") for v in base["channels"].values())
    return base


def channels(store: Store) -> dict:
    raw = store.get_meta("alert_channels")
    try:
        ch = json.loads(raw) if raw else {}
    except ValueError:
        ch = {}
    return {"telegram": {"token": ch.get("telegram_token", ""), "chat_id": ch.get("telegram_chat_id", ""),
                         "proxy": ch.get("telegram_proxy", "")},
            "bale": {"token": ch.get("bale_token", ""), "chat_id": ch.get("bale_chat_id", "")},
            "email": {"host": ch.get("smtp_host", ""), "port": int(ch.get("smtp_port") or 587),
                      "user": ch.get("smtp_user", ""), "password": ch.get("smtp_password", ""),
                      "from": ch.get("smtp_from", ""), "to": ch.get("smtp_to", "")},
            "webhook": {"url": ch.get("webhook_url", ""), "secret": ch.get("webhook_secret", "")}}


def public_channels(store: Store) -> dict:
    """No secret value leaves the process; only whether it is set."""
    ch = channels(store)
    return {"telegram": {"set": bool(ch["telegram"]["token"] and ch["telegram"]["chat_id"]),
                         "chat_id": ch["telegram"]["chat_id"],
                         "proxy_set": bool(ch["telegram"]["proxy"])},
            "bale": {"set": bool(ch["bale"]["token"] and ch["bale"]["chat_id"]), "chat_id": ch["bale"]["chat_id"]},
            "email": {"set": bool(ch["email"]["host"] and ch["email"]["to"]), "to": ch["email"]["to"],
                      "host": ch["email"]["host"]},
            "webhook": {"set": bool(ch["webhook"]["url"]), "url": ch["webhook"]["url"][:60],
                        "secret_set": bool(ch["webhook"]["secret"])}}


def save_settings(store: Store, body: dict) -> dict:
    allowed = {k: body[k] for k in DEFAULTS if k in body and k != "channels"}
    if allowed:
        cur = {}
        raw = store.get_meta("alert_settings")
        if raw:
            try:
                cur = json.loads(raw)
            except ValueError:
                cur = {}
        cur.update(allowed)
        store.set_meta("alert_settings", json.dumps(cur, ensure_ascii=False))
    secrets = {"telegram_token": "telegram_token", "telegram_chat_id": "telegram_chat_id",
               "telegram_proxy": "telegram_proxy", "bale_token": "bale_token", "bale_chat_id": "bale_chat_id",
               "smtp_host": "smtp_host", "smtp_port": "smtp_port", "smtp_user": "smtp_user",
               "smtp_password": "smtp_password", "smtp_from": "smtp_from", "smtp_to": "smtp_to",
               "webhook_url": "webhook_url", "webhook_secret": "webhook_secret"}
    raw = store.get_meta("alert_channels")
    try:
        cur_ch = json.loads(raw) if raw else {}
    except ValueError:
        cur_ch = {}
    for src, dst in secrets.items():
        if src in body and body[src] not in (None, "••••••••"):
            cur_ch[dst] = body[src]
        elif src in body and body[src] == "••••••••":
            pass          # unchanged secret sent back by the form
    if any(k in body for k in secrets):
        store.set_meta("alert_channels", json.dumps(cur_ch, ensure_ascii=False))
    if "enabled" in body:
        store.set_meta("alerts_enabled", "1" if body["enabled"] else "0")
    store.audit("app", "alert_settings", {"keys": sorted(body)})
    return settings(store)


# ------------------------------------------------------------------ selection
def _iran(fields: dict) -> bool:
    for k in ("origin", "destination", "customs_or_border"):
        v = (fields.get(k) or {}).get("value")
        if isinstance(v, dict) and (v.get("country") == "IR"):
            return True
    return False


def _age_hours(first_pub: str | None, now: dt.datetime) -> float | None:
    if not first_pub:
        return None
    try:
        t = dt.datetime.fromisoformat(str(first_pub)[:19]).replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None
    return (now - t).total_seconds() / 3600.0


def in_quiet_hours(now: dt.datetime, quiet) -> bool:
    if not quiet or len(quiet) != 2:
        return False
    a, b = int(quiet[0]), int(quiet[1])
    h = now.astimezone(TEHRAN).hour
    return (a <= h or h < b) if a > b else (a <= h < b)


def candidates(store: Store, cfg: dict, now: dt.datetime | None = None) -> list[dict]:
    now = now or dt.datetime.now(dt.timezone.utc)
    s = settings(store, cfg)
    if not s["enabled"] or in_quiet_hours(now, s.get("quiet_hours")):
        return []
    out = []
    for r in store.db.execute("SELECT * FROM opportunities WHERE status='open' AND route IN (%s)"
                              % ",".join("?" * len(s["routes"])), tuple(s["routes"])):
        if (r["score"] or 0) < float(s["min_score"]):
            continue
        try:
            fields = json.loads(r["fields_json"] or "{}")
        except ValueError:
            fields = {}
        if s["iran_only"] and not _iran(fields):
            continue
        ev = store.db.execute("SELECT MIN(published_at) p FROM evidence WHERE opp_id=?", (r["opp_id"],)).fetchone()
        age = _age_hours(ev["p"] if ev else r["created_at"], now)
        if age is not None and age > float(s["max_age_h"]):
            continue
        sent = {x["kind"] for x in store.db.execute("SELECT kind FROM alerts_sent WHERE opp_id=?", (r["opp_id"],))}
        human = store.db.execute("SELECT 1 FROM feedback WHERE opp_id=? AND label='VALID_CURRENT'",
                                 (r["opp_id"],)).fetchone()
        if "new" not in sent:
            kind = "new"
        elif r["route"] == "direct" and human and "confirmed" not in sent:
            kind = "confirmed"     # only after a call confirmed it, never on the first request
        else:
            continue
        out.append({"opp_id": r["opp_id"], "kind": kind, "score": r["score"], "route": r["route"],
                    "fields": fields, "explanation": r["explanation"] or "", "row": dict(r)})
    out.sort(key=lambda x: -(x["score"] or 0))
    return out[: int(s["max_per_round"])]


def field_value(f: dict, k: str):
    """Opportunity fields are wrapped once (or twice, after a merge): unwrap to the value."""
    x = f.get(k)
    for _ in range(3):
        if isinstance(x, dict) and "value" in x:
            x = x["value"]
        else:
            break
    return x


def message(opp: dict) -> str:
    f = opp["fields"]
    v = lambda k: field_value(f, k) or ""
    origin, dest = v("origin"), v("destination")
    o_name = origin.get("name") if isinstance(origin, dict) else origin
    d_name = dest.get("name") if isinstance(dest, dict) else dest
    mode = v("mode") if isinstance(v("mode"), str) else None
    qty = v("quantity_t")
    cards = []
    containers = v("containers")
    if isinstance(containers, dict) and (containers.get("count") or containers.get("size")):
        cards.append(f"{containers.get('count', '')}×{containers.get('size') or ''} کانتینر".strip())
    head = "🚚 فرصت تأییدشده" if opp["route"] == "direct" else "🔎 فرصت برای بررسی"
    if opp["kind"] == "confirmed":
        head = "✅ تأیید شد"
    L = [f"{head} — امتیاز {opp['score']:.2f}"]
    if o_name or d_name:
        L.append(f"مسیر: {o_name or '—'} ← {d_name or '—'}")
    bits = [str(v("commodity") or "")]
    if qty:
        bits.append(f"{qty:g} تن" if isinstance(qty, (int, float)) else f"{qty} تن")
    bits += cards
    if mode:
        bits.append(MODE_FA.get(mode, mode))
    line = " · ".join(x for x in bits if x)
    if line:
        L.append(line)
    issuer = v("issuer_name")
    if issuer and isinstance(issuer, str):
        L.append(f"صاحب بار: {issuer}")
    L.append(f"مسیر نمایش: {ROUTE_FA.get(opp['route'], opp['route'])} · شواهد مستقل: {opp['row'].get('n_independent') or 1}")
    why = (opp["explanation"] or "").split(" — ")[-1][:220]
    if why:
        L.append(f"علت: {why}")
    cands = opp["row"]
    L.append(f"شناسه: {opp['opp_id']}")
    return "\n".join(L)


# ------------------------------------------------------------------ channels
def _post(url: str, body: dict, proxy: str | None = None, timeout: float = 15) -> tuple[bool, str]:
    try:
        r = requests.post(url, json=body, timeout=timeout, proxies={"http": proxy, "https": proxy} if proxy else None)
    except requests.RequestException as e:
        return False, f"{type(e).__name__}: {e}"[:200]
    if r.status_code >= 400:
        return False, f"HTTP {r.status_code}: {r.text[:160]}"
    return True, ""


def send_telegram(ch: dict, text: str, proxy: str | None = None) -> tuple[bool, str]:
    return _post(f"https://api.telegram.org/bot{ch['token']}/sendMessage",
                 {"chat_id": ch["chat_id"], "text": text, "disable_web_page_preview": True},
                 proxy=ch.get("proxy") or proxy)


def send_bale(ch: dict, text: str) -> tuple[bool, str]:
    return _post(f"https://tapi.bale.ai/bot{ch['token']}/sendMessage", {"chat_id": ch["chat_id"], "text": text})


def send_webhook(ch: dict, payload: dict) -> tuple[bool, str]:
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    headers = {"Content-Type": "application/json"}
    if ch.get("secret"):
        headers["X-Freight-Signature"] = "sha256=" + hmac.new(ch["secret"].encode(), body, hashlib.sha256).hexdigest()
    try:
        r = requests.post(ch["url"], data=body, headers=headers, timeout=15)
    except requests.RequestException as e:
        return False, f"{type(e).__name__}: {e}"[:200]
    return (True, "") if r.status_code < 400 else (False, f"HTTP {r.status_code}: {r.text[:160]}")


def send_email(ch: dict, subject: str, text: str) -> tuple[bool, str]:
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = subject, ch["from"] or ch["user"], ch["to"]
    m.set_content(text, charset="utf-8")
    try:
        ctx = ssl.create_default_context()
        if int(ch["port"]) == 465:
            with smtplib.SMTP_SSL(ch["host"], int(ch["port"]), timeout=20, context=ctx) as s:
                if ch["user"]:
                    s.login(ch["user"], ch["password"])
                s.send_message(m)
        else:
            with smtplib.SMTP(ch["host"], int(ch["port"]), timeout=20) as s:
                s.starttls(context=ctx)
                if ch["user"]:
                    s.login(ch["user"], ch["password"])
                s.send_message(m)
    except (smtplib.SMTPException, OSError) as e:
        return False, f"{type(e).__name__}: {e}"[:200]
    return True, ""


def dispatch(store: Store, cfg: dict, text: str, payload: dict, only: str | None = None) -> list[dict]:
    """Send one message on every configured channel. Returns per-channel results."""
    ch = channels(store)
    out = []
    if ch["telegram"]["token"] and ch["telegram"]["chat_id"] and only in (None, "telegram"):
        out.append({"channel": "telegram", "result": send_telegram(ch["telegram"], text)})
    if ch["bale"]["token"] and ch["bale"]["chat_id"] and only in (None, "bale"):
        out.append({"channel": "bale", "result": send_bale(ch["bale"], text)})
    if ch["webhook"]["url"] and only in (None, "webhook"):
        out.append({"channel": "webhook", "result": send_webhook(ch["webhook"], payload)})
    if ch["email"]["host"] and ch["email"]["to"] and only in (None, "email"):
        out.append({"channel": "email", "result": send_email(ch["email"], "فرصت تازه — کشف بار هوشمند", text)})
    return out


# ------------------------------------------------------------------ run
def run(store: Store, cfg: dict, now: dt.datetime | None = None, only: str | None = None,
        retries: int | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    s = settings(store, cfg)
    items = candidates(store, cfg, now)
    res = {"enabled": s["enabled"], "candidates": len(items), "sent": 0, "failed": 0, "channels": [], "error": None}
    if not items:
        return res
    ch = channels(store)
    have = any([ch["telegram"]["token"] and ch["telegram"]["chat_id"],
                ch["bale"]["token"] and ch["bale"]["chat_id"], ch["webhook"]["url"],
                ch["email"]["host"] and ch["email"]["to"]])
    if not have:
        res["error"] = "no alert channel is configured"
        return res
    n_try = int(retries if retries is not None else s.get("retries", 3))
    digest: list[tuple[dict, str]] = []
    for opp in items:
        text = message(opp)
        payload = {"opp_id": opp["opp_id"], "kind": opp["kind"], "score": opp["score"], "route": opp["route"],
                   "fields": opp["fields"], "text": text, "sent_at": utcnow()}
        results = [r for r in dispatch(store, cfg, text, payload, only=only) if r["channel"] != "email"]
        for r in results:
            ok, err = r["result"]
            attempts = 1
            while not ok and attempts < max(1, n_try):
                attempts += 1
                ok, err = dispatch(store, cfg, text, payload, only=r["channel"])[0]["result"]
            status = "sent" if ok else "failed"
            store.db.execute("INSERT OR REPLACE INTO alerts_sent(opp_id, channel, kind, status, sent_at, error, attempts)"
                             " VALUES(?,?,?,?,?,?,?)",
                             (opp["opp_id"], r["channel"], opp["kind"], status, utcnow(), err, attempts))
            res["sent" if ok else "failed"] += 1
            res["channels"].append({"channel": r["channel"], "status": status, "error": err})
        if only in (None, "email") and ch["email"]["host"] and ch["email"]["to"]:
            digest.append((opp, text))
    if digest:   # one email per round, as the spec asks
        ok, err = send_email(ch["email"], f"{len(digest)} فرصت تازه — کشف بار هوشمند",
                             "\n\n".join(t for _, t in digest))
        for opp, _ in digest:
            store.db.execute("INSERT OR REPLACE INTO alerts_sent(opp_id, channel, kind, status, sent_at, error, attempts)"
                             " VALUES(?,?,?,?,?,?,?)",
                             (opp["opp_id"], "email", opp["kind"], "sent" if ok else "failed", utcnow(), err, 1))
            res["sent" if ok else "failed"] += 1
            res["channels"].append({"channel": "email", "status": "sent" if ok else "failed", "error": err})
    store.db.commit()
    if res["sent"] or res["failed"]:
        store.audit("alerts", "run", {k: res[k] for k in ("candidates", "sent", "failed")})
    return res


def test_channel(store: Store, cfg: dict, channel: str) -> dict:
    s = settings(store, cfg)
    text = "پیام آزمایشی از سامانه کشف بار هوشمند.\nآماده ارسال هشدار است."
    results = dispatch(store, cfg, text, {"test": True, "at": utcnow()}, only=channel)
    if not results:
        return {"ok": False, "error": "این کانال تنظیم نشده است"}
    ok, err = results[0]["result"]
    store.audit("alerts", "test", {"channel": channel, "ok": ok})
    return {"ok": ok, "error": err, "channel": channel, "min_score": s["min_score"]}
