"""Persian text normalization, Jalali dates and units.

Normalization keeps an index map from every normalized character back to the
raw text, so every extracted field can point to the exact span of the source
(anti-hallucination rule: no field without a span in the original text).
"""
from __future__ import annotations

import datetime as dt
import re

_CHAR_MAP = {"ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه", "ٱ": "ا", "٫": ".", "٬": ",",
             "\u00a0": " ", "\u2007": " ", "\u202f": " ", "\t": " ", "\r": "\n"}
for _i in range(10):
    _CHAR_MAP[chr(0x06F0 + _i)] = str(_i)   # Persian digits
    _CHAR_MAP[chr(0x0660 + _i)] = str(_i)   # Arabic-Indic digits
_DROP = set(chr(c) for c in range(0x064B, 0x0660)) | {"\u0670", "\u0640", "\u200e", "\u200f", "\ufeff",
                                                      "\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u200d"}

FA_MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
             "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]


def normalize_text(raw: str) -> tuple[str, list[int]]:
    """Return (normalized_text, index_map) where index_map[i] is the raw index of norm char i."""
    out, idx = [], []
    prev_space = prev_nl = False
    for i, ch in enumerate(raw or ""):
        if ch in _DROP:
            continue
        ch = _CHAR_MAP.get(ch, ch)
        if ch == "\n":
            if prev_nl:
                continue
            if out and out[-1] == " ":
                out.pop(); idx.pop()
            out.append("\n"); idx.append(i)
            prev_nl, prev_space = True, True
            continue
        if ch.isspace():
            if prev_space:
                continue
            out.append(" "); idx.append(i)
            prev_space = True
            continue
        out.append(ch); idx.append(i)
        prev_space = prev_nl = False
    return "".join(out).strip(), _trim_map(out, idx)


def _trim_map(out: list, idx: list) -> list[int]:
    s, e = 0, len(out)
    while s < e and out[s] in " \n":
        s += 1
    while e > s and out[e - 1] in " \n":
        e -= 1
    return idx[s:e]


def raw_span(index_map: list[int], s: int, e: int) -> tuple[int, int]:
    """Map a span of the normalized text back to the raw text."""
    if not index_map or e <= s:
        return (0, 0)
    return (index_map[s], index_map[e - 1] + 1)


def kw(pattern: str) -> str:
    """Make a keyword pattern tolerant to spaces / ZWNJ between its parts ('حمل و نقل' == 'حمل‌ونقل')."""
    return pattern.replace(" ", "[\\s\u200c]*")


def fold(text: str) -> str:
    """Matching key: normalized, ZWNJ -> space, lower-case Latin, single spaces."""
    t, _ = normalize_text(text or "")
    return re.sub(r"\s+", " ", t.replace("\u200c", " ")).strip().lower()


# ------------------------------------------------------------------ Jalali calendar
def jalali_to_gregorian(jy: int, jm: int, jd: int) -> dt.date:
    jy += 1595
    days = -355668 + 365 * jy + (jy // 33) * 8 + ((jy % 33) + 3) // 4 + jd
    days += (jm - 1) * 31 if jm < 7 else (jm - 7) * 30 + 186
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    gd = days + 1
    leap = (gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0
    month_days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    gm = 0
    while gm < 12 and gd > month_days[gm]:
        gd -= month_days[gm]
        gm += 1
    return dt.date(gy, gm + 1, gd)


_DATE_NUM = re.compile(r"(?<!\d)(1[34]\d{2}|20\d{2}|19\d{2})[/\-.](\d{1,2})[/\-.](\d{1,2})(?!\d)")
_DATE_WORD = re.compile(r"(?<!\d)(\d{1,2})\s*(" + "|".join(FA_MONTHS) + r")(?:\s*(?:ماه)?\s*(1[34]\d{2}))?")
_RELATIVE = {"پس فردا": 2, "پسفردا": 2, "فردا": 1, "امروز": 0, "هفته آینده": 7, "هفته بعد": 7, "ماه آینده": 30}


def find_dates(text: str, ref: dt.date | None = None) -> list[dict]:
    """All dates in normalized text: [{'date': date, 'span': (s, e), 'kind': 'jalali'|'gregorian'|'relative'}]."""
    ref = ref or dt.date.today()
    out = []
    for m in _DATE_NUM.finditer(text):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            if y < 1700 and 1 <= mo <= 12 and 1 <= d <= 31:
                out.append({"date": jalali_to_gregorian(y, mo, d), "span": m.span(), "kind": "jalali"})
            elif y >= 1900:
                out.append({"date": dt.date(y, mo, d), "span": m.span(), "kind": "gregorian"})
        except ValueError:
            continue
    for m in _DATE_WORD.finditer(text):
        d, mo = int(m.group(1)), FA_MONTHS.index(m.group(2)) + 1
        y = int(m.group(3)) if m.group(3) else _jalali_year_for(ref, mo)
        try:
            out.append({"date": jalali_to_gregorian(y, mo, d), "span": m.span(), "kind": "jalali"})
        except ValueError:
            continue
    for phrase, add in _RELATIVE.items():
        for m in re.finditer(kw(phrase), text):
            out.append({"date": ref + dt.timedelta(days=add), "span": m.span(), "kind": "relative"})
    out.sort(key=lambda x: x["span"][0])
    return _drop_overlaps(out)


def _jalali_year_for(ref: dt.date, month: int) -> int:
    """Jalali year of `ref`; a date without a year is assumed to be in the current or next Jalali year."""
    jy = ref.year - 621 if (ref.month, ref.day) >= (3, 21) else ref.year - 622
    cand = jalali_to_gregorian(jy, month, 1)
    return jy + 1 if (ref - cand).days > 200 else jy


def _drop_overlaps(items: list[dict]) -> list[dict]:
    out, end = [], -1
    for it in items:
        if it["span"][0] >= end:
            out.append(it)
            end = it["span"][1]
    return out


# ------------------------------------------------------------------ units
_MASS_TO_TON = {"تن": 1.0, "ton": 1.0, "tons": 1.0, "tonne": 1.0, "tonnes": 1.0, "mt": 1.0,
                "کیلو": 0.001, "کیلوگرم": 0.001, "kg": 0.001}


def to_tons(value: float, unit: str) -> float | None:
    u = fold(unit)
    return value * _MASS_TO_TON[u] if u in _MASS_TO_TON else None


def parse_number(s: str) -> float | None:
    s = s.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", s) else s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None
