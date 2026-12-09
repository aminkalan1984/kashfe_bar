"""Rule-based structured extraction of a freight request.

Every field is a dict {value, span: [s, e], text, method}; `span` points into the
normalized text and `raw_span` into the original text. `validate_fields` drops
any field whose span does not contain the evidence (anti-hallucination rule),
and `merge_external_fields` applies the same rule to fields proposed by an
external extractor such as a language model, with rule fields taking priority.
"""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import yaml

from .normalize import find_dates, fold, kw, normalize_text, parse_number, raw_span, to_tons

INCOTERMS = ["EXW", "FCA", "FAS", "FOB", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU", "DDP"]
FOREIGN_CURRENCY = ["یورو", "دلار", "یوان", "درهم", "روبل", "لیر", "روپیه", "usd", "eur", "cny", "aed"]

MODE_KEYWORDS = {
    "sea": ["دریایی", "کشتی", "لنج", "بارج", "فله دریایی", "کشتیرانی", "چارتر"],
    "road": ["جاده ای", "حمل زمینی", "کامیون", "تریلی", "تریلر", "کفی", "چادری", "یخچالی", "بغلدار", "TIR", "CMR", "تی آی آر"],
    "rail": ["ریلی", "واگن", "قطار", "راه آهن"],
    "air": ["هوایی", "ایرکارگو", "air cargo", "AWB", "بار هوایی"],
    "multimodal": ["ترکیبی", "چندوجهی", "multimodal"],
}
EQUIPMENT = ["تریلی کفی", "کفی", "چادری", "یخچالی", "بغلدار", "تانکر", "کمرشکن", "لبه دار", "فله بر",
             "کانتینر یخچالی", "اوپن تاپ", "فلت رک", "open top", "flat rack", "reefer"]
ORG_HEADS = ["شرکت", "سازمان", "اداره کل", "موسسه", "گروه صنعتی", "هلدینگ", "پتروشیمی", "فولاد", "مجتمع", "کارخانه", "بازرگانی"]
ORG_STOP = {"در", "قصد", "دارد", "به", "با", "جهت", "برای", "نیاز", "نیازمند", "از", "که", "را", "و", "یک", "تعداد",
            "حمل", "مقدار", "مناقصه", "استعلام", "فراخوان", "اعلام", "می", "نماید", "دعوت", "شناسه", "تماس",
            "تلفن", "شماره", "کد", "آدرس", "واقع", "مستقر", "ایمیل", "همراه"}
DEADLINE_CUES = ["مهلت", "آخرین", "تا تاریخ", "حداکثر تا", "تحویل پیشنهاد", "ارسال پیشنهاد", "بازگشایی"]
READY_CUES = ["آماده بارگیری", "بارگیری", "آمادگی بار", "زمان بارگیری", "آماده حمل"]


class Gazetteer:
    """Locations and commodities, matched on normalized text with word boundaries."""

    def __init__(self, path: str | Path):
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        self.locations = data.get("locations", [])
        self.commodities = data.get("commodities", [])
        self._loc_rx = [(self._rx(e["names"]), e) for e in self.locations]
        self._com_rx = [(self._rx(e["names"]), e) for e in self.commodities]

    @staticmethod
    def _rx(names: list) -> re.Pattern:
        # ZWNJ inside a name (امیر‌آباد) must also match a plain space (امیر اباد), and 'آ' must
        # match 'ا' because Persian ads often write it without the madda.
        parts = sorted({normalize_text(str(n))[0].replace("\u200c", " ").replace("آ", "ا") for n in names},
                       key=len, reverse=True)
        def _pat(p: str) -> str:
            # Long names are often written with a stray space: 'امیر اباد' for 'امیرآباد'.
            body = "[\\s\u200c]*".join(p) if len(p) >= 5 else kw(re.escape(p).replace("\\ ", " "))
            return body.replace("ا", "[اآ]")
        return re.compile(r"(?<!\w)(?:" + "|".join(_pat(p) for p in parts) + r")(?!\w)", re.I)

    def find_locations(self, text: str) -> list[dict]:
        return self._find(text, self._loc_rx)

    def find_commodities(self, text: str) -> list[dict]:
        return self._find(text, self._com_rx)

    @staticmethod
    def _find(text: str, table: list) -> list[dict]:
        hits = []
        for rx, e in table:
            for m in rx.finditer(text):
                hits.append({"entry": e, "span": m.span(), "text": m.group(0)})
        hits.sort(key=lambda h: (h["span"][0], -(h["span"][1] - h["span"][0])))
        out, end = [], -1
        for h in hits:
            if h["span"][0] >= end:
                out.append(h)
                end = h["span"][1]
        return out


def _field(value, m_or_span, text: str, method: str = "rule") -> dict:
    s, e = m_or_span.span() if hasattr(m_or_span, "span") else m_or_span
    return {"value": value, "span": [s, e], "text": text[s:e], "method": method}


_RX = {
    "setad": re.compile(r"(?<!\d)(20\d{14,17})(?!\d)"),
    "tender_no": re.compile(kw(r"(?:شماره (?:مناقصه|فراخوان|استعلام|آگهی)|مناقصه (?:عمومی )?(?:به )?شماره)") +
                            r"\s*[:：]?\s*([0-9A-Za-z\u0600-\u06FF][0-9A-Za-z\u0600-\u06FF\-/.]{1,29})"),
    "nid": re.compile(kw(r"شناسه ملی") + r"\s*[:：]?\s*(\d{11})(?!\d)"),
    "mobile": re.compile(r"(?<![\d+])(?:\+98|0098|0)?\s?(9\d{2})[\s\-]?(\d{3})[\s\-]?(\d{4})(?!\d)"),
    "landline": re.compile(r"(?<!\d)(0[1-8]\d)[\s\-]?(\d{8})(?!\d)"),
    "email": re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    "hs": re.compile(r"(?:" + kw("کد (?:تعرفه|HS)") + r"|HS\s*code|HS|" + kw("تعرفه") + r")\s*[:：]?\s*(\d{4}(?:[.\s]?\d{2}){0,3})(?!\d)", re.I),
    "incoterm": re.compile(r"(?<![A-Za-z])(" + "|".join(INCOTERMS) + r")(?![A-Za-z])", re.I),
    "mass": re.compile(r"(?<![\d.])(\d+(?:[.,]\d+)?)\s*(تن|ton(?:ne)?s?|MT|کیلوگرم|کیلو|kg)(?:ی)?(?![A-Za-z])", re.I),
    "volume": re.compile(r"(?<![\d.])(\d+(?:[.,]\d+)?)\s*(" + kw("متر مکعب") + r"|CBM|cbm)"),
    "container": re.compile(r"(?<!\d)(\d{1,3})\s*(?:[x×]\s*)?(?:" + kw("دستگاه ") + r")?(?:" + kw("کانتینر ") + r")?(20|40|45)\s*(?:" + kw("فوت") + r"|فیت|ft|FT|')\s*(HC|hc|" + kw("های کیوب") + r")?"),
    "container_plain": re.compile(r"(?<![\d.])(\d{1,3})\s*(?:" + kw("دستگاه ") + r")?کانتینر"),
    "vehicle": re.compile(r"(?<![\d.])(\d{1,3})\s*(?:" + kw("دستگاه ") + r")?(کامیون|تریلی|تریلر|واگن)"),
    "teu": re.compile(r"(?<![\d.])(\d+(?:[.,]\d+)?)\s*TEU", re.I),
}


def extract(text: str, published: dt.date | None, gaz: Gazetteer) -> dict:
    """Extract fields from normalized text. Missing fields are absent (never guessed)."""
    f: dict = {}
    for m in _RX["setad"].finditer(text):
        window = text[max(0, m.start() - 60): m.start()]
        if "ستاد" in window or "سامانه" in window:
            f["setad_no"] = _field(m.group(1), m.span(1), text)
            break
    m = _RX["tender_no"].search(text)
    if m:
        f["tender_no"] = _field(m.group(1).rstrip("."), m.span(1), text)
    m = _RX["nid"].search(text)
    if m:
        f["national_id"] = _field(m.group(1), m.span(1), text)

    phones = []
    for m in _RX["mobile"].finditer(text):
        phones.append(_field("0" + m.group(1) + m.group(2) + m.group(3), m, text))
    for m in _RX["landline"].finditer(text):
        if not any(p["span"][0] <= m.start() < p["span"][1] for p in phones):
            phones.append(_field(m.group(1) + "-" + m.group(2), m, text))
    if phones:
        f["phones"] = phones
    emails = [_field(m.group(0).lower(), m, text) for m in _RX["email"].finditer(text)]
    if emails:
        f["emails"] = emails

    m = _RX["hs"].search(text)
    if m:
        f["hs_code"] = _field(re.sub(r"\D", "", m.group(1)), m.span(1), text)
    m = _RX["incoterm"].search(text)
    if m:
        f["incoterm"] = _field(m.group(1).upper(), m.span(1), text)
    cur = [c for c in FOREIGN_CURRENCY if re.search(r"(?<!\w)" + re.escape(c) + r"(?!\w)", text, re.I)]
    if cur:
        m = re.search(r"(?<!\w)" + re.escape(cur[0]) + r"(?!\w)", text, re.I)
        f["foreign_currency"] = _field(cur, m.span(), text)

    _quantities(text, f)
    _equipment_and_mode(text, f, gaz)
    _route(text, f, gaz)
    coms = gaz.find_commodities(text)
    if coms:
        c = coms[0]
        f["commodity"] = _field(c["entry"]["id"], c["span"], text)
        f["commodity"]["hs4"] = c["entry"].get("hs4")
    org = _issuer(text)
    if org:
        f["issuer_name"] = org
    _dates(text, published, f)
    return f


def _quantities(text: str, f: dict) -> None:
    for m in _RX["mass"].finditer(text):
        v = parse_number(m.group(1))
        t = to_tons(v, m.group(2)) if v is not None else None
        if t:
            f["quantity_t"] = _field(round(t, 3), m, text)
            break
    m = _RX["volume"].search(text)
    if m:
        f["volume_cbm"] = _field(parse_number(m.group(1)), m, text)
    m = _RX["container"].search(text)
    if m:
        size = m.group(2) + ("HC" if m.group(3) else "")
        f["containers"] = _field({"count": int(m.group(1)), "size": size}, m, text)
    else:
        m = _RX["container_plain"].search(text)
        if m:
            f["containers"] = _field({"count": int(m.group(1)), "size": None}, m, text)
    m = _RX["teu"].search(text)
    if m:
        f["teu"] = _field(parse_number(m.group(1)), m, text)
    m = _RX["vehicle"].search(text)
    if m:
        f["vehicles"] = _field({"count": int(m.group(1)), "type": m.group(2)}, m, text)


def _equipment_and_mode(text: str, f: dict, gaz: Gazetteer) -> None:
    eq = []
    for name in EQUIPMENT:
        m = re.search(r"(?<!\w)" + kw(re.escape(name).replace("\\ ", " ")) + r"(?!\w)", text, re.I)
        if m and not any(e["span"][0] <= m.start() < e["span"][1] for e in eq):
            eq.append(_field(name, m, text))
    if eq:
        f["equipment"] = eq
    best, best_n, best_m = None, 0, None
    for mode, words in MODE_KEYWORDS.items():
        hits = []
        for w in words:
            hits += list(re.finditer(r"(?<!\w)" + kw(re.escape(w).replace("\\ ", " ")) + r"(?!\w)", text, re.I))
        if len(hits) > best_n:
            best, best_n, best_m = mode, len(hits), min(hits, key=lambda x: x.start())
    if best:
        f["mode"] = _field(best, best_m, text)
        return
    if "containers" in f or "teu" in f:
        f["mode"] = _field("sea", f.get("containers", f.get("teu"))["span"], text, "inferred")
        return
    for h in gaz.find_locations(text):
        modes = h["entry"].get("modes") or []
        if len(modes) == 1:
            f["mode"] = _field(modes[0], h["span"], text, "inferred")
            return


_ORIGIN_CUE = re.compile(r"(?:(?<!\w)از|" + kw("مبدا") + "|" + kw("مبدأ") + r"|" + kw("بارگیری") + r"|" + kw("بارگیری از") + r")\s*[:：]?\s*$")
_DEST_CUE = re.compile(r"(?:(?<!\w)به|(?<!\w)تا|" + kw("مقصد") + r"|" + kw("به مقصد") + r"|" + kw("تخلیه") + r"|" + kw("تحویل در") + r")\s*[:：]?\s*$")


def _route(text: str, f: dict, gaz: Gazetteer) -> None:
    locs = gaz.find_locations(text)
    if not locs:
        return
    f["locations"] = [_field(h["entry"]["id"], h["span"], text) for h in locs]
    origin = dest = None
    for h in locs:
        before = text[max(0, h["span"][0] - 14): h["span"][0]]
        if origin is None and _ORIGIN_CUE.search(before):
            origin = h
        elif dest is None and _DEST_CUE.search(before):
            dest = h
    link = re.compile(r"\s*(?:به|تا|-|–|—|←|→|>|/)\s*")
    for a, b in zip(locs, locs[1:]):  # 'X به Y' / 'X - Y' without an explicit 'از'
        if link.fullmatch(text[a["span"][1]: b["span"][0]]):
            if origin is None and (dest is None or dest is b):
                origin, dest = a, b
                break
    if origin is None and dest is None:   # load-list layout: 'تبریز  بندر امیرآباد  تناژ ...'
        for a, b in zip(locs, locs[1:]):
            gap = text[a["span"][1]: b["span"][0]]
            if gap and gap.strip() == "" and len(gap) <= 6:
                origin, dest = a, b
                break
    if origin is not None and dest is not None and origin is dest:
        dest = None
    for key, h in (("origin", origin), ("destination", dest)):
        if h is not None:
            e = h["entry"]
            f[key] = _field(e["id"], h["span"], text)
            f[key].update({"country": e.get("country"), "type": e.get("type"), "locode": e.get("locode"),
                           "neighbor": e.get("neighbor")})


def _issuer(text: str) -> dict | None:
    rx = re.compile(r"(?<!\w)(" + "|".join(kw(h) for h in ORG_HEADS) + r")(?!\w)")
    for m in rx.finditer(text):
        segment = re.split(r"[()،,.:؛;\[\]\n]", text[m.end(): m.end() + 80])[0]
        tokens = re.finditer(r"\S+", segment)
        end, n = m.end(), 0
        for t in tokens:
            if t.group(0) in ORG_STOP or n >= 5:
                break
            end, n = m.end() + t.end(), n + 1
        tail = re.match(r"\s*\((?:" + kw("سهامی (?:خاص|عام)") + r")\)", text[end:])
        if tail:
            end += tail.end()
        if n >= 1:
            name = text[m.start(): end]
            return {"value": fold(name), "span": [m.start(), end], "text": name, "method": "rule"}
    return None


def _dates(text: str, published: dt.date | None, f: dict) -> None:
    for d in find_dates(text, published):
        before = text[max(0, d["span"][0] - 30): d["span"][0]]
        if "deadline" not in f and any(re.search(kw(c), before) for c in DEADLINE_CUES):
            f["deadline"] = _field(d["date"].isoformat(), d["span"], text)
        elif "ready_date" not in f and any(re.search(kw(c), before) for c in READY_CUES):
            f["ready_date"] = _field(d["date"].isoformat(), d["span"], text)
        elif d["kind"] == "relative" and "ready_date" not in f:
            f["ready_date"] = _field(d["date"].isoformat(), d["span"], text, "relative")


# ------------------------------------------------------------------ anti-hallucination
def _iter_fields(fields: dict):
    for k, v in fields.items():
        for item in (v if isinstance(v, list) else [v]):
            yield k, item


def validate_fields(norm: str, index_map: list[int], fields: dict) -> tuple[dict, list[str]]:
    """Keep only fields whose span exists and still contains the matched text; add raw spans."""
    kept, dropped = {}, []
    for k, item in _iter_fields(fields):
        s, e = item.get("span", [0, 0])
        ok = 0 <= s < e <= len(norm) and norm[s:e] == item.get("text")
        if not ok:
            dropped.append(k)
            continue
        item = dict(item, raw_span=list(raw_span(index_map, s, e)))
        if isinstance(fields[k], list):
            kept.setdefault(k, []).append(item)
        else:
            kept[k] = item
    return kept, dropped


def merge_external_fields(norm: str, rule_fields: dict, external: dict) -> tuple[dict, list[dict]]:
    """Merge fields from an external extractor (e.g. a language model).

    An external field is accepted only if it carries a span whose text contains its value
    (after folding); otherwise it is dropped. When a rule field exists, the rule value wins
    and the disagreement is returned for review.
    """
    merged, log = dict(rule_fields), []
    for k, item in external.items():
        s, e = (item.get("span") or [0, 0])[:2]
        val = str(item.get("value", ""))
        span_txt = norm[s:e] if 0 <= s < e <= len(norm) else ""
        digits = re.sub(r"\D", "", val)
        ok = bool(span_txt) and (fold(val) in fold(span_txt) or (digits and digits in re.sub(r"\D", "", span_txt)))
        if not ok:
            log.append({"field": k, "action": "dropped_no_span", "value": val})
            continue
        if k in rule_fields:
            if str(rule_fields[k].get("value")) != val:
                log.append({"field": k, "action": "conflict_rule_kept", "rule": rule_fields[k].get("value"), "external": val})
            continue
        merged[k] = {"value": item["value"], "span": [s, e], "text": span_txt, "method": "external"}
    return merged, log
