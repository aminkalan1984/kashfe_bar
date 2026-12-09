"""Issuer verification, data consistency rules, fraud risk flags and compliance screening."""
from __future__ import annotations

import datetime as dt
import re

from .normalize import fold, kw

FREE_MAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "ymail.com", "mail.ru", "yandex.com"}
CLAIMS_BIG_ORG = ["دولتی", "سازمان", "وزارت", "شرکت ملی", "سهامی عام", "هلدینگ", "پتروشیمی", "فولاد"]
PREPAY = ["پیش پرداخت", "حق ثبت", "هزینه عضویت", "هزینه ثبت نام", "واریز (?:قبل|پیش) از", "بیعانه"]
URGENCY = ["فوری فوری", "فقط امروز", "خیلی فوری", "عجله", "تا یک ساعت"]
OVERSEAS_ONLY = {"IN", "JP", "KR", "US", "CA", "BR", "AU", "ZA", "NG", "EG", "MA", "ID", "MY", "VN", "TH", "LK", "BD"}
FIELD_WEIGHTS = {"origin": 0.20, "destination": 0.20, "commodity": 0.15, "quantity_t": 0.15,
                 "mode": 0.10, "issuer_name": 0.10, "contact": 0.10}


def _v(fields: dict, key: str):
    x = fields.get(key)
    return x.get("value") if isinstance(x, dict) else None


def completeness(fields: dict) -> float:
    have = 0.0
    for k, w in FIELD_WEIGHTS.items():
        present = bool(fields.get("phones") or fields.get("emails")) if k == "contact" else k in fields
        if k == "quantity_t" and not present:
            present = any(x in fields for x in ("containers", "teu", "vehicles", "volume_cbm"))
        have += w if present else 0.0
    return round(have, 3)


def consistency(fields: dict, published: dt.date | None) -> tuple[float, list[str]]:
    """1 - violated/applicable over the rules that apply to this record."""
    rules, violated = 0, []
    mode, qty = _v(fields, "mode"), _v(fields, "quantity_t")
    if mode == "air" and qty is not None:
        rules += 1
        if qty > 100:
            violated.append("حمل هوایی با وزن بیش از ۱۰۰ تن")
    cont = _v(fields, "containers")
    if cont and qty is not None and cont.get("count"):
        rules += 1
        per = qty / cont["count"]
        limit = 28 if str(cont.get("size", "")).startswith("20") else 30
        if per > limit:
            violated.append(f"وزن هر کانتینر حدود {per:.0f} تن، بیش از حد مجاز")
    dest_c = (fields.get("destination") or {}).get("country")
    if mode == "road" and dest_c:
        rules += 1
        if dest_c in OVERSEAS_ONLY:
            violated.append("حمل جادهای به مقصدی بدون مسیر زمینی")
    hs, hs4 = _v(fields, "hs_code"), (fields.get("commodity") or {}).get("hs4")
    if hs and hs4:
        rules += 1
        if not str(hs).startswith(str(hs4)[:len(str(hs4))]) and not str(hs).startswith(str(hs4)[:2]):
            violated.append("کد HS با شرح کالا سازگار نیست")
    ready = _v(fields, "ready_date")
    if ready and published and (fields.get("ready_date") or {}).get("method") != "relative":
        rules += 1
        if dt.date.fromisoformat(ready) < published - dt.timedelta(days=2):
            violated.append("تاریخ آمادگی بار پیش از تاریخ انتشار")
    if rules == 0:
        return 1.0, []
    return round(1 - len(violated) / rules, 3), violated


def nid_checksum_ok(nid: str) -> bool:
    """Check digit of an 11-digit Iranian legal-entity national ID.

    The algorithm here is the commonly published one; validate it against known IDs before
    enabling `verification.nid_checksum` in config (it is off by default).
    """
    if not re.fullmatch(r"\d{11}", nid or ""):
        return False
    coef = [29, 27, 23, 19, 17]
    d = int(nid[9]) + 2
    s = sum((int(nid[i]) + d) * coef[i % 5] for i in range(10)) % 11
    return (0 if s == 10 else s) == int(nid[10])


def risk_flags(text: str, fields: dict, ctx: dict) -> list[str]:
    """ctx: {'phone_first_seen': {phone: date}, 'now': date, 'system_age_days': int, 'cfg': {...}}"""
    cfg, flags = ctx.get("cfg", {}), []
    if any(re.search(kw(p), text) for p in PREPAY):
        flags.append("درخواست پیشپرداخت یا حق ثبت")
    if any(re.search(kw(p), text) for p in URGENCY):
        flags.append("فوریت غیرعادی")
    claims = any(re.search(kw(c), text) for c in CLAIMS_BIG_ORG)
    for e in fields.get("emails", []):
        if e["value"].split("@")[-1] in FREE_MAIL and claims:
            flags.append("ایمیل عمومی برای سازمان یا شرکت بزرگ")
            break
    now, age = ctx.get("now"), ctx.get("system_age_days", 0)
    if now and age >= cfg.get("min_history_days", 60):
        for p in fields.get("phones", []):
            first = ctx.get("phone_first_seen", {}).get(p["value"])
            if first and (now - first).days < cfg.get("new_contact_days", 30):
                flags.append("شماره تماس تازه")
                break
    nid = _v(fields, "national_id")
    if nid and cfg.get("nid_checksum") and not nid_checksum_ok(nid):
        flags.append("شناسه ملی نامعتبر")
    if ctx.get("contact_mismatch"):
        flags.append("تماس آگهی با اطلاعات رسمی شرکت منطبق نیست")
    if ctx.get("identity_mismatch"):
        flags.append("نام شرکت و شناسه ملی ناهمخوان")
    return flags


def issuer_checks(fields: dict, tier: str, org: dict | None, has_official_tender: bool) -> tuple[float, list[dict], dict]:
    """V_issuer in [0, 1] plus the list of checks; also returns ctx flags (mismatches)."""
    checks, flags = [], {}
    if has_official_tender:
        checks.append({"check": "official_tender", "result": "verified", "score": 1.0,
                       "detail": "مناقصه یا استعلام در منبع رسمی رده A منتشر شده"})
        return 1.0, checks, flags
    v = 0.0
    if org:
        v += 0.4
        checks.append({"check": "registry_match", "result": "found", "score": 0.4,
                       "detail": f"در ثبت سازمانها یافت شد: {org.get('name')}"})
        if org.get("listed_codal"):
            v += 0.2
            checks.append({"check": "codal_listed", "result": "yes", "score": 0.2, "detail": "ناشر در کدال"})
        phones = {p["value"] for p in fields.get("phones", [])}
        emails = {e["value"] for e in fields.get("emails", [])}
        off_p = set(filter(None, (org.get("official_phones") or "").split(";")))
        off_e = set(filter(None, (org.get("official_emails") or "").split(";")))
        dom = (org.get("official_domain") or "").lower()
        match = bool(phones & off_p) or bool(emails & off_e) or (dom and any(e.endswith("@" + dom) for e in emails))
        if match:
            v += 0.2
            checks.append({"check": "contact_match", "result": "match", "score": 0.2, "detail": "تماس با اطلاعات رسمی منطبق است"})
        elif (phones or emails) and (off_p or off_e or dom):
            flags["contact_mismatch"] = True
            checks.append({"check": "contact_match", "result": "mismatch", "score": 0.0, "detail": "تماس با اطلاعات رسمی منطبق نیست"})
        nid = _v(fields, "national_id")
        if nid and org.get("national_id") and nid != org["national_id"]:
            flags["identity_mismatch"] = True
    else:
        checks.append({"check": "registry_match", "result": "not_found", "score": 0.0,
                       "detail": "صادرکننده در ثبت سازمانها پیدا نشد (بررسی دستی روزنامه رسمی)"})
    return round(min(1.0, v), 3), checks, flags


def _tokens(name: str) -> set:
    stop = {"co", "company", "ltd", "llc", "inc", "the", "of", "and", "شرکت", "سهامی", "خاص", "عام", "و"}
    return {t for t in re.findall(r"\w+", fold(name)) if t not in stop and len(t) > 1}


def sanctions_screen(names: list[str], index: list[dict], destination_country: str | None, cfg: dict) -> tuple[str, list[str]]:
    """'clear' | 'needs_review' | 'blocked'. index: [{'name_norm', 'tokens', 'list_name', 'name'}].

    Lists are mostly in Latin script; Persian names need transliteration before they can match,
    so 'clear' means 'no match found', not 'cleared'.
    """
    hits, status = [], "clear"
    for n in names:
        tn = _tokens(n)
        if not tn:
            continue
        for s in index:
            ts = s["tokens"]
            if not ts:
                continue
            j = len(tn & ts) / len(tn | ts)
            if fold(n) == s["name_norm"]:
                status = "blocked"
                hits.append(f"{s['list_name']}: {s['name']} (تطابق کامل)")
            elif j >= cfg.get("sanctions_jaccard", 0.8):
                status = "needs_review" if status == "clear" else status
                hits.append(f"{s['list_name']}: {s['name']} (شباهت {j:.2f})")
    if destination_country and destination_country in set(cfg.get("restricted_destinations", [])):
        status = "needs_review" if status == "clear" else status
        hits.append(f"مقصد در فهرست بررسی: {destination_country}")
    return status, hits[:10]
