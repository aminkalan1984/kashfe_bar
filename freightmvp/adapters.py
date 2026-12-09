"""Source adapters: turn snapshots or files into items.

Item = {kind, external_id, url, published_at, text, title, publisher, forwarded_from, meta}
kind: 'post' (messenger/B2B ad), 'tender', 'disclosure' (Codal), 'exchange' (IME), 'news'.

Online adapters marked UNVERIFIED use endpoints or page structures that could not be tested
from outside Iran; run the source audit first and adjust their config.
"""
from __future__ import annotations

import csv
import io
import json
import re
import shutil
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

from .normalize import find_dates, normalize_text


# ------------------------------------------------------------------ helpers
class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        if tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3", "td"):
            self.parts.append("\n" if tag != "td" else " | ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    return re.sub(r"\n\s*\n+", "\n", "".join(p.parts)).strip()


class _Rows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self._row, self._cell, self._in, self._links = [], None, [], False, []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row, self._links = [], []
        elif tag in ("td", "th") and self._row is not None:
            self._in, self._cell = True, []
        elif tag == "a" and self._row is not None:
            href = dict(attrs).get("href")
            if href:
                self._links.append(href)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._in = False
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append((self._row, self._links))
            self._row = None

    def handle_data(self, data):
        if self._in:
            self._cell.append(data)


def decode(body: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "windows-1256"):
        try:
            return body.decode(enc)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def jalali_or_iso(s: str | None) -> str | None:
    """Return an ISO date for an ISO or Jalali date string."""
    if not s:
        return None
    s = str(s)
    if re.match(r"\d{4}-\d{2}-\d{2}", s):
        return s[:19]
    n, _ = normalize_text(s)
    d = find_dates(n)
    return d[0]["date"].isoformat() if d else None


# ------------------------------------------------------------------ file adapters
def parse_telegram_export(body: bytes, src: dict, ref: str | None = None) -> list[dict]:
    """Telegram Desktop 'Export chat history' JSON (result.json)."""
    data = json.loads(decode(body))
    channel = data.get("name") or src.get("id")
    items = []
    for m in data.get("messages", []):
        if m.get("type") != "message":
            continue
        t = m.get("text", "")
        if isinstance(t, list):
            t = "".join(x if isinstance(x, str) else x.get("text", "") for x in t)
        if not t.strip():
            continue
        items.append({"kind": "post", "external_id": f"{channel}:{m.get('id')}", "text": t,
                      "published_at": (m.get("date") or "")[:19] or None, "publisher": f"tg:{channel}",
                      "forwarded_from": m.get("forwarded_from"), "url": src.get("channel_url"),
                      "title": None, "meta": {"from": m.get("from")}})
    return items


def parse_csv_posts(body: bytes, src: dict, ref: str | None = None) -> list[dict]:
    """Generic CSV: text, published_at, publisher, url, external_id, forwarded_from, kind, title."""
    items = []
    for i, r in enumerate(csv.DictReader(io.StringIO(decode(body)))):
        if not (r.get("text") or "").strip():
            continue
        items.append({"kind": r.get("kind") or src.get("item_kind", "post"),
                      "external_id": r.get("external_id") or f"row{i}", "text": r["text"],
                      "published_at": jalali_or_iso(r.get("published_at")), "publisher": r.get("publisher"),
                      "forwarded_from": r.get("forwarded_from"), "url": r.get("url"), "title": r.get("title"),
                      "meta": {}})
    return items


def parse_text_doc(body: bytes, src: dict, ref: str | None = None) -> list[dict]:
    """A single tender/notice document (.txt or .pdf). PDFs need `pdftotext` (poppler) on PATH;
    scanned PDFs with a broken text layer need OCR first."""
    if body[:4] == b"%PDF":
        if not shutil.which("pdftotext"):
            raise RuntimeError("pdftotext not found; install poppler-utils or OCR the PDF to text first")
        import subprocess  # noqa: PLC0415 (only needed for PDFs)
        out = subprocess.run(["pdftotext", "-layout", "-", "-"], input=body, capture_output=True, check=True)
        text = decode(out.stdout)
    else:
        text = decode(body)
    title = text.strip().splitlines()[0][:200] if text.strip() else None
    return [{"kind": src.get("item_kind", "tender"), "external_id": src.get("external_id") or (Path(ref).name if ref else "doc"),
             "text": text, "title": title, "published_at": src.get("published_at"), "publisher": src.get("id"),
             "forwarded_from": None, "url": src.get("doc_url"), "meta": {}}]


IME_COLS = ["date", "commodity", "producer", "volume_t", "hall", "market", "contract_type",
            "delivery_place", "delivery_date", "kind"]


def parse_ime_csv(body: bytes, src: dict, ref: str | None = None) -> list[dict]:
    """IME trades or supply notices exported to CSV with columns IME_COLS (kind = trade | supply)."""
    items = []
    for i, r in enumerate(csv.DictReader(io.StringIO(decode(body)))):
        text = " | ".join(f"{k}: {r.get(k, '')}" for k in IME_COLS if r.get(k))
        items.append({"kind": "exchange", "external_id": f"{r.get('kind', 'trade')}:{r.get('date')}:{r.get('producer')}:{r.get('commodity')}:{i}",
                      "text": text, "title": r.get("commodity"), "published_at": jalali_or_iso(r.get("date")),
                      "publisher": "ime", "forwarded_from": None, "url": None, "meta": dict(r)})
    return items


# ------------------------------------------------------------------ online adapters
def collect_pages(fetcher, src: dict) -> list[int]:
    ids = []
    for u in src.get("urls", []):
        sid = fetcher.get(src["id"], u, ext="html")
        if sid:
            ids.append(sid)
    return ids


def parse_html_page(body: bytes, src: dict, ref: str | None = None) -> list[dict]:
    """A whole page as one item (e.g. a company tender page)."""
    text = html_to_text(decode(body))
    return [{"kind": src.get("item_kind", "tender"), "external_id": ref or src["id"], "text": text,
             "title": text.splitlines()[0][:200] if text else None, "published_at": None,
             "publisher": src["id"], "forwarded_from": None, "url": ref, "meta": {}}]


def parse_table_rows(body: bytes, src: dict, ref: str | None = None) -> list[dict]:
    """UNVERIFIED generic tender-list parser (e.g. Parsnamad): one item per table row that has a
    numeric code of >= 6 digits and a date. Adjust `code_regex` in config after the audit."""
    p = _Rows()
    p.feed(decode(body))
    code_rx = re.compile(src.get("code_regex", r"(?<!\d)(\d{6,9})(?!\d)"))
    items = []
    for cells, links in p.rows:
        line = " | ".join(cells)
        n, _ = normalize_text(line)
        m = code_rx.search(n)
        if not m:
            continue
        dates = find_dates(n)
        items.append({"kind": "tender", "external_id": m.group(1), "text": line, "title": max(cells, key=len),
                      "published_at": dates[0]["date"].isoformat() if dates else None,
                      "publisher": src["id"], "forwarded_from": None,
                      "url": urljoin(ref or "", links[0]) if links else ref, "meta": {"cells": cells}})
    return items


def collect_codal(fetcher, src: dict) -> list[int]:
    """UNVERIFIED: Codal search API (JSON). Parameter names follow the public search page and
    must be confirmed by the source audit. One request every >= min_delay_s seconds."""
    ids = []
    for lt in src.get("letter_types", [58]):
        for page in range(1, int(src.get("pages", 1)) + 1):
            params = dict(src.get("params", {}), LetterType=lt, PageNumber=page)
            sid = fetcher.get(src["id"], src["api_url"], params=params, ext="json")
            if sid:
                ids.append(sid)
    return ids


CODAL_RULES = [("گزارش فعالیت ماهانه", "monthly_activity"), ("افزایش سرمایه", "capital_increase"),
               ("قرارداد", "material_contract"), ("بهره برداری", "commissioning"), ("راه اندازی", "commissioning"),
               ("توقف", "production_halt"), ("صادرات", "export_news"), ("صادراتی", "export_news")]


def parse_codal_search(body: bytes, src: dict, ref: str | None = None) -> list[dict]:
    data = json.loads(decode(body))
    base = src.get("site_url", "https://www.codal.ir")
    items = []
    for L in data.get("Letters", []) or []:
        title = L.get("Title") or ""
        items.append({"kind": "disclosure", "external_id": str(L.get("TracingNo") or L.get("Url")),
                      "text": f"{L.get('CompanyName', '')} | {L.get('Symbol', '')} | {title}", "title": title,
                      "published_at": jalali_or_iso(L.get("PublishDateTime") or L.get("SentDateTime")),
                      "publisher": f"codal:{L.get('Symbol')}", "forwarded_from": None,
                      "url": urljoin(base, L.get("Url") or ""),
                      "meta": {"symbol": L.get("Symbol"), "company": L.get("CompanyName"),
                               "letter_code": L.get("LetterCode"), "excel_url": L.get("ExcelUrl"),
                               "pdf_url": L.get("PdfUrl")}})
    return items


# ------------------------------------------------------------------ sanctions lists
def load_ofac_sdn_csv(body: bytes, programs: list[str] | None = None) -> list[dict]:
    """OFAC sdn.csv (no header): ent_num, name, type, program, ..."""
    out = []
    for row in csv.reader(io.StringIO(decode(body))):
        if len(row) < 4:
            continue
        if programs and not any(p in row[3] for p in programs):
            continue
        out.append({"list_name": "OFAC-SDN", "name": row[1].strip(), "kind": row[2].strip().strip('"') or "entity",
                    "ref": row[0].strip()})
    return out


def load_un_consolidated_xml(body: bytes) -> list[dict]:
    try:
        from defusedxml import ElementTree as ET  # type: ignore
    except ImportError:  # official source; stdlib parser is acceptable here
        import xml.etree.ElementTree as ET  # noqa: S405
    root = ET.fromstring(body)
    out = []
    for tag, kind in (("INDIVIDUAL", "individual"), ("ENTITY", "entity")):
        for el in root.iter(tag):
            ref = (el.findtext("REFERENCE_NUMBER") or "").strip()
            name = " ".join(filter(None, [(el.findtext(t) or "").strip() for t in
                                          ("FIRST_NAME", "SECOND_NAME", "THIRD_NAME", "FOURTH_NAME")]))
            if name:
                out.append({"list_name": "UN", "name": name, "kind": kind, "ref": ref})
            for al in el.iter(f"{tag}_ALIAS"):
                a = (al.findtext("ALIAS_NAME") or "").strip()
                if a:
                    out.append({"list_name": "UN", "name": a, "kind": kind, "ref": ref})
    return out


ADAPTERS = {
    "telegram_export": {"parse": parse_telegram_export, "file": True},
    "csv_posts": {"parse": parse_csv_posts, "file": True},
    "text_doc": {"parse": parse_text_doc, "file": True},
    "ime_csv": {"parse": parse_ime_csv, "file": True},
    "html_page": {"parse": parse_html_page, "collect": collect_pages},
    "table_rows": {"parse": parse_table_rows, "collect": collect_pages},
    "codal_search": {"parse": parse_codal_search, "collect": collect_codal},
}
