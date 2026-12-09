"""Codal monthly activity report (گزارش فعالیت ماهانه): read the downloaded Excel/HTML file,
map columns by header keywords, and turn production, sales and raw-material rows into tonnage
records, a monthly summary per company, and predictive events.

UNVERIFIED STRUCTURE: no real Codal file could be inspected from outside Iran. All header and
section keywords live in data/codal_monthly.yaml. Run `codal-inspect` on the first real files,
fix the mapping until nothing important is "unmapped", and only then trust the numbers.

Formats: .xlsx (openpyxl), HTML tables saved with an .xls extension, and real BIFF .xls
(needs the optional `xlrd` package).
"""
from __future__ import annotations

import io
import json
import re
from html.parser import HTMLParser
from pathlib import Path

import yaml

from .normalize import find_dates, fold, normalize_text
from .store import utcnow

BIFF = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
MONTHLY_SCHEMA = """
CREATE TABLE IF NOT EXISTS codal_monthly (
  symbol TEXT, company TEXT, period_end TEXT, tracing_no TEXT, published_at TEXT, snapshot_id INTEGER,
  export_t REAL, domestic_t REAL, production_t REAL, sales_t REAL, export_amount REAL, domestic_amount REAL,
  rawmat_import_t REAL, rawmat_import_amount REAL, rawmat_domestic_amount REAL, non_mass_export TEXT,
  derived INTEGER, warnings TEXT, created_at TEXT, PRIMARY KEY (symbol, period_end));
CREATE TABLE IF NOT EXISTS codal_monthly_rows (
  symbol TEXT, period_end TEXT, tracing_no TEXT, table_kind TEXT, product TEXT, unit TEXT, section TEXT,
  measure TEXT, period TEXT, value REAL);
"""


# ------------------------------------------------------------------ reading
def _int(v) -> int:
    try:
        return max(1, int(v))
    except (TypeError, ValueError):
        return 1


class _HtmlTables(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._stack, self._outside, self._cell = [], [], [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            ctx = " ".join("".join(self._outside).split())[-300:]
            self._stack.append({"rows": [], "context": ctx})
            self._outside = []
        elif not self._stack:
            return
        elif tag == "tr":
            self._stack[-1]["rows"].append([])
        elif tag in ("td", "th"):
            if not self._stack[-1]["rows"]:
                self._stack[-1]["rows"].append([])
            self._cell = {"t": [], "cs": _int(a.get("colspan")), "rs": _int(a.get("rowspan"))}
        elif tag == "br" and self._cell is not None:
            self._cell["t"].append(" ")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._stack:
            self._stack[-1]["rows"][-1].append(self._cell)
            self._cell = None
        elif tag == "table" and self._stack:
            self.tables.append(self._stack.pop())

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["t"].append(data)
        elif not self._stack:
            self._outside.append(data + " ")


def _expand(rows: list) -> list:
    """HTML rows with colspan/rowspan -> rectangular-ish grid of strings."""
    grid, carry = [], {}
    for r, row in enumerate(rows):
        out, c, cells = [], 0, list(row)
        while cells or (r, c) in carry:
            if (r, c) in carry:
                out.append(carry.pop((r, c)))
                c += 1
                continue
            cell = cells.pop(0)
            text = " ".join("".join(cell["t"]).split())
            for _ in range(cell["cs"]):
                out.append(text)
                for dr in range(1, cell["rs"]):
                    carry[(r + dr, c)] = text
                c += 1
        grid.append(out)
    return grid


def _distinct(row: list) -> set:
    return {str(v).strip() for v in row if v is not None and str(v).strip()}


def _split_blocks(grid: list, context: str) -> list:
    """Split a sheet/table on blank rows; leading single-valued rows become the block's title."""
    blocks, cur, ctx = [], [], [context] if context else []
    for row in grid:
        d = _distinct(row)
        if not d:
            if cur:
                blocks.append({"grid": cur, "context": " ".join(ctx)})
                cur, ctx = [], [context] if context else []
            continue
        if not cur and len(d) == 1 and num(next(iter(d))) is None:
            ctx.append(next(iter(d)))
            continue
        cur.append(["" if v is None else v for v in row])
    if cur:
        blocks.append({"grid": cur, "context": " ".join(ctx)})
    return blocks


def _decode(body: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "windows-1256"):
        try:
            return body.decode(enc)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def _xlsx_blocks(body: bytes) -> list:
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(body), data_only=True)
    out = []
    for ws in wb.worksheets:
        vals = [[c.value for c in row] for row in ws.iter_rows()]
        for rng in ws.merged_cells.ranges:
            v = ws.cell(rng.min_row, rng.min_col).value
            for r in range(rng.min_row, rng.max_row + 1):
                for c in range(rng.min_col, rng.max_col + 1):
                    vals[r - 1][c - 1] = v
        out += _split_blocks(vals, ws.title if not ws.title.lower().startswith("sheet") else "")
    return out


def _xls_blocks(body: bytes) -> list:
    try:
        import xlrd  # optional
    except ImportError as e:
        raise RuntimeError("this is a real (BIFF) .xls file: `pip install xlrd`, or open it and save as .xlsx") from e
    book = xlrd.open_workbook(file_contents=body, formatting_info=True)
    out = []
    for sh in book.sheets():
        vals = [[sh.cell_value(r, c) for c in range(sh.ncols)] for r in range(sh.nrows)]
        for r0, r1, c0, c1 in sh.merged_cells:
            v = vals[r0][c0]
            for r in range(r0, r1):
                for c in range(c0, c1):
                    vals[r][c] = v
        out += _split_blocks(vals, "")
    return out


def read_tables(body: bytes) -> tuple[str, list]:
    if body[:2] == b"PK":
        return "xlsx", _xlsx_blocks(body)
    if body[:8] == BIFF:
        return "xls", _xls_blocks(body)
    p = _HtmlTables()
    p.feed(_decode(body))
    if not p.tables:
        raise ValueError("no table found; the file may be a JavaScript page. Download the report's Excel file instead")
    blocks = []
    for t in p.tables:
        blocks += _split_blocks(_expand(t["rows"]), t["context"])
    return "html", blocks


# ------------------------------------------------------------------ helpers
def num(v):
    """Number from a cell: Persian digits, thousands separators, (negative) and '-' as empty."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = normalize_text(str(v))[0].strip()
    if t in ("", "-", "—", "–", "."):
        return None
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()").replace(",", "").replace(" ", "")
    if t.startswith("-"):
        neg, t = True, t[1:]
    if not re.fullmatch(r"\d+(\.\d+)?", t):
        return None
    return -float(t) if neg else float(t)


def _rule(label: str, rules: list):
    for name, kws in rules:
        for k in kws:
            if fold(str(k)) in label:
                return name
    return None


def load_mapping(path) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def ton_factor(unit, mapping: dict):
    u = fold(str(unit or "")).strip("() ")
    if not u:
        return None
    units = sorted(mapping.get("units_to_ton", {}).items(), key=lambda kv: -len(str(kv[0])))
    for k, f in units:
        if fold(str(k)) == u:
            return float(f)
    for k, f in units:
        if re.search(r"(?<!\w)" + re.escape(fold(str(k))) + r"(?!\w)", u):
            return float(f)
    return None


def period_end_from_text(text: str):
    t = normalize_text(text or "")[0]
    m = re.search(r"منتهی\s*به\s*", t)
    ds = find_dates(t[m.end():] if m else t)
    return ds[0]["date"].isoformat() if ds else None


# ------------------------------------------------------------------ table analysis
def _header_end(grid: list) -> int:
    for i, row in enumerate(grid):
        if sum(1 for c in row if num(c) is not None) >= 2:
            return i
        if i > 0 and len(_distinct(row)) == 1:
            return i
    return len(grid)


def analyze_block(block: dict, mapping: dict) -> dict:
    grid = block["grid"]
    width = max(len(r) for r in grid)
    grid = [list(r) + [""] * (width - len(r)) for r in grid]
    h = _header_end(grid)
    labels = []
    for c in range(width):
        parts = []
        for r in range(h):
            p = fold(str(grid[r][c]))
            if p and (not parts or parts[-1] != p):
                parts.append(p)
        labels.append(" | ".join(parts))
    first_col = " ".join(fold(str(r[0])) for r in grid[h:h + 40])
    probe = " ".join([fold(block.get("context", ""))] + labels + [first_col])
    kind = None
    for name, cond in mapping["table_types"]:
        if ("all" in cond and all(fold(k) in probe for k in cond["all"])) or \
           ("any" in cond and any(fold(k) in probe for k in cond["any"])):
            kind = name
            break
    roles = {}
    for c, lab in enumerate(labels):
        r = _rule(lab, mapping["roles"])
        if r and r not in roles:
            roles[r] = c
    measures = mapping.get(f"measures_{kind}", []) if kind in ("sales", "raw_materials") else []
    cols, unmapped = {}, []
    any_period = False
    for c, lab in enumerate(labels):
        if c in roles.values() or not lab:
            continue
        m, p = _rule(lab, measures), _rule(lab, mapping["periods"])
        any_period |= p is not None
        if m:
            cols[c] = [m, p]
        else:
            unmapped.append(lab)
    for c in cols:
        if cols[c][1] is None:
            cols[c][1] = mapping.get("default_period", "month") if not any_period else "unknown"
    if "product" not in roles:
        best, best_n = 0, -1
        for c in range(min(3, width)):
            n = sum(1 for r in grid[h:] if str(r[c]).strip() and num(r[c]) is None)
            if n > best_n:
                best, best_n = c, n
        roles["product"] = best
    return {"kind": kind, "context": block.get("context", ""), "header_rows": h, "labels": labels,
            "roles": roles, "columns": {c: tuple(v) for c, v in cols.items()}, "unmapped": unmapped,
            "grid": grid}


def parse_rows(t: dict, mapping: dict) -> tuple[list, list]:
    """Product rows and subtotal rows of one analysed table."""
    pc, uc, sc = t["roles"].get("product"), t["roles"].get("unit"), t["roles"].get("sale_type")
    secs = mapping["sections"]
    rows, subtotals, section = [], [], None
    for row in t["grid"][t["header_rows"]:]:
        name = str(row[pc]).strip() if pc is not None else ""
        nf = fold(name)
        vals = {(m, p): num(row[c]) for c, (m, p) in t["columns"].items()}
        vals = {k: v for k, v in vals.items() if v is not None}
        kw_sec = _rule(nf, secs)
        if not vals:
            if kw_sec and kw_sec != "total":
                section = kw_sec
            continue
        if nf.startswith(fold("جمع")):
            sub = _rule(nf, [s for s in secs if s[0] != "total"])
            subtotals.append({"label": name, "section": sub, "values": vals})
            continue
        sec = None
        if sc is not None and str(row[sc]).strip():
            sec = _rule(fold(str(row[sc])), secs)
        if sec is None and kw_sec in ("export", "domestic", "imported"):
            sec = kw_sec
        rows.append({"product": name, "unit": str(row[uc]).strip() if uc is not None else "",
                     "section": sec or section or "unknown", "values": vals})
    return rows, subtotals


def _month(vals: dict, measure: str):
    v = vals.get((measure, "month"))
    if v is not None:
        return v, False
    c, cp = vals.get((measure, "cumulative")), vals.get((measure, "cumulative_prev"))
    if c is not None and cp is not None:
        return c - cp, True
    return None, False


def parse_report(body: bytes, mapping: dict) -> dict:
    fmt, blocks = read_tables(body)
    tables, sales, raw, warnings, subtotals = [], [], [], [], []
    for b in blocks:
        t = analyze_block(b, mapping)
        tables.append(t)
        if t["kind"] not in ("sales", "raw_materials"):
            continue
        if not t["columns"]:
            warnings.append(f"جدول «{t['kind']}» هیچ ستون عددی نگاشتشده ندارد")
            continue
        rows, subs = parse_rows(t, mapping)
        (sales if t["kind"] == "sales" else raw).extend(rows)
        subtotals += [dict(s, kind=t["kind"]) for s in subs]
        if t["unmapped"]:
            warnings.append(f"ستونهای نگاشتنشده در جدول {t['kind']}: " + "، ".join(t["unmapped"][:8]))
    context = " ".join(t["context"] for t in tables) + " " + " ".join(" ".join(t["labels"]) for t in tables)
    return {"format": fmt, "tables": tables, "sales": sales, "raw_materials": raw, "subtotals": subtotals,
            "period_end": period_end_from_text(context), "warnings": warnings}


def summarize(parsed: dict, mapping: dict) -> dict:
    s = {"export_t": 0.0, "domestic_t": 0.0, "production_t": 0.0, "sales_t": 0.0, "export_amount": 0.0,
         "domestic_amount": 0.0, "rawmat_import_t": 0.0, "rawmat_import_amount": 0.0,
         "rawmat_domestic_amount": 0.0, "non_mass_export": [], "derived": False}
    warnings = list(parsed["warnings"])
    prod_by: dict = {}
    sums = {"export": 0.0, "domestic": 0.0}
    for r in parsed["sales"]:
        f = ton_factor(r["unit"], mapping)
        q, d1 = _month(r["values"], "sales_qty")
        a, d2 = _month(r["values"], "sales_amount")
        p, d3 = _month(r["values"], "production_qty")
        s["derived"] |= d1 or d2 or d3
        if r["section"] in sums and a is not None:
            sums[r["section"]] += a
        if r["section"] in ("returns", "service"):
            continue
        if f is not None and p is not None:
            key = fold(r["product"])
            prod_by[key] = max(prod_by.get(key, 0.0), p * f)
        if r["section"] == "export":
            s["export_amount"] += a or 0.0
        elif r["section"] == "domestic":
            s["domestic_amount"] += a or 0.0
        if q is None:
            continue
        if f is None:
            if r["section"] == "export":
                s["non_mass_export"].append(f"{r['product']} ({r['unit']}): {q:g}")
            continue
        s["sales_t"] += q * f
        if r["section"] == "export":
            s["export_t"] += q * f
        elif r["section"] == "domestic":
            s["domestic_t"] += q * f
    s["production_t"] = float(sum(prod_by.values()))
    if parsed["sales"] and not any(r["section"] in ("export", "domestic") for r in parsed["sales"]):
        warnings.append("فروش صادراتی از داخلی جدا نشد؛ کلیدواژههای بخش را در نگاشت بررسی کنید")
    for r in parsed["raw_materials"]:
        f = ton_factor(r["unit"], mapping)
        q, _ = _month(r["values"], "purchase_qty")
        a, _ = _month(r["values"], "purchase_amount")
        if r["section"] == "imported":
            s["rawmat_import_t"] += (q or 0.0) * (f or 0.0)
            s["rawmat_import_amount"] += a or 0.0
        elif r["section"] == "domestic":
            s["rawmat_domestic_amount"] += a or 0.0
    for sub in parsed["subtotals"]:
        if sub["kind"] == "sales" and sub["section"] in sums:
            v, _ = _month(sub["values"], "sales_amount")
            got = sums[sub["section"]]
            if v and abs(got - v) > 0.01 * abs(v):
                warnings.append(f"جمع «{sub['label']}» در فایل {v:,.0f} است ولی جمع سطرها {got:,.0f}؛ نگاشت سطرها را بررسی کنید")
    s = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in s.items()}
    s["warnings"] = warnings
    return s


# ------------------------------------------------------------------ inspection
def inspect(body: bytes, mapping: dict) -> str:
    parsed = parse_report(body, mapping)
    L = [f"format: {parsed['format']} · period end: {parsed['period_end']} · tables: {len(parsed['tables'])}", ""]
    for i, t in enumerate(parsed["tables"], 1):
        L.append(f"[{i}] kind={t['kind']} · header rows={t['header_rows']} · data rows={len(t['grid']) - t['header_rows']}")
        L.append(f"    title: {t['context'][:160]}")
        L.append("    roles: " + ", ".join(f"{k}=col{v}" for k, v in t["roles"].items()))
        for c, (m, p) in sorted(t["columns"].items()):
            L.append(f"    col{c}: {m} / {p}   <- {t['labels'][c]}")
        for u in t["unmapped"]:
            L.append(f"    UNMAPPED: {u}")
    L += ["", "first product rows:"]
    for r in (parsed["sales"] + parsed["raw_materials"])[:8]:
        L.append(f"    [{r['section']}] {r['product']} ({r['unit']}): " +
                 ", ".join(f"{m}/{p}={v:g}" for (m, p), v in r["values"].items()))
    s = summarize(parsed, mapping)
    L += ["", "summary (month): " + json.dumps({k: v for k, v in s.items() if k != "warnings"}, ensure_ascii=False)]
    L += ["warnings:"] + [f"    - {w}" for w in s["warnings"]] if s["warnings"] else ["warnings: none"]
    return "\n".join(L)


# ------------------------------------------------------------------ storage and events
def ensure_schema(db) -> None:
    db.executescript(MONTHLY_SCHEMA)


def store_report(store, parsed: dict, summary: dict, meta: dict) -> bool:
    """Upsert one company-month. A later publication (revision) replaces an earlier one."""
    db = store.db
    ensure_schema(db)
    sym, pe = meta["symbol"], meta["period_end"]
    old = db.execute("SELECT published_at, tracing_no FROM codal_monthly WHERE symbol=? AND period_end=?", (sym, pe)).fetchone()
    if old and (old["published_at"] or "") > (meta.get("published_at") or ""):
        return False
    db.execute("DELETE FROM codal_monthly_rows WHERE symbol=? AND period_end=?", (sym, pe))
    db.execute("INSERT OR REPLACE INTO codal_monthly VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (sym, meta.get("company"), pe, meta.get("tracing_no"), meta.get("published_at"), meta.get("snapshot_id"),
                summary["export_t"], summary["domestic_t"], summary["production_t"], summary["sales_t"],
                summary["export_amount"], summary["domestic_amount"], summary["rawmat_import_t"],
                summary["rawmat_import_amount"], summary["rawmat_domestic_amount"],
                json.dumps(summary["non_mass_export"], ensure_ascii=False), int(summary["derived"]),
                json.dumps(summary["warnings"], ensure_ascii=False), utcnow()))
    for kind, rows in (("sales", parsed["sales"]), ("raw_materials", parsed["raw_materials"])):
        for r in rows:
            for (m, p), v in r["values"].items():
                db.execute("INSERT INTO codal_monthly_rows VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (sym, pe, meta.get("tracing_no"), kind, r["product"], r["unit"], r["section"], m, p, v))
    db.commit()
    store.audit("codal_monthly", "store", {"symbol": sym, "period_end": pe, "tracing_no": meta.get("tracing_no"),
                                           "replaced": bool(old), "export_t": summary["export_t"]})
    return True


def _ev(t, ladder, direction, h, qty=None, detail=None) -> dict:
    return {"event_type": t, "ladder": ladder, "direction": direction, "quantity_t": qty,
            "event_date": h["period_end"], "publish_date": h.get("published_at") or h["period_end"],
            "detail": detail or {}}


def derive_events(hist: list, cfg: dict) -> list:
    """hist: one summary dict per month for ONE company, oldest first."""
    k = int(cfg.get("history_months", 3))
    rise, drop = float(cfg.get("rise_ratio", 1.25)), float(cfg.get("drop_ratio", 0.6))
    min_t, share = float(cfg.get("min_export_t", 500)), float(cfg.get("inventory_share", 0.15))
    out = []
    for i, h in enumerate(hist):
        prev = hist[max(0, i - k):i]
        if h["export_t"] > 0:
            out.append(_ev("codal_export_volume", 4, "export", h, h["export_t"]))
        if len(prev) >= k:
            avg = sum(p["export_t"] for p in prev) / k
            if h["export_t"] >= min_t and avg > 0 and h["export_t"] >= rise * avg:
                out.append(_ev("codal_export_rising", 3, "export", h, h["export_t"],
                               {"avg_prev": round(avg, 1), "ratio": round(h["export_t"] / avg, 2)}))
            elif avg >= min_t and h["export_t"] <= drop * avg:
                out.append(_ev("codal_export_drop", 0, "export", h, h["export_t"],
                               {"avg_prev": round(avg, 1), "ratio": round(h["export_t"] / avg, 2)}))
            ravg = sum(p["rawmat_import_amount"] for p in prev) / k
            if ravg > 0 and h["rawmat_import_amount"] >= rise * ravg:
                out.append(_ev("codal_rawmat_import_rising", 3, "import", h, h["rawmat_import_t"] or None,
                               {"amount": h["rawmat_import_amount"], "avg_prev": round(ravg, 1)}))
        exported = any(p["export_t"] > 0 for p in hist[max(0, i - 6):i + 1])
        if exported and h["production_t"] >= min_t and h["production_t"] - h["sales_t"] >= share * h["production_t"]:
            out.append(_ev("codal_inventory_build", 3, "export", h, round(h["production_t"] - h["sales_t"], 1),
                           {"production_t": h["production_t"], "sales_t": h["sales_t"]}))
        if h["rawmat_import_t"] > 0 or h["rawmat_import_amount"] > 0:
            out.append(_ev("codal_rawmat_import", 3, "import", h, h["rawmat_import_t"] or None,
                           {"amount": h["rawmat_import_amount"]}))
    return out


def rebuild_events(store, symbol: str, cfg: dict) -> int:
    db = store.db
    ensure_schema(db)
    hist = [dict(r) for r in db.execute("SELECT * FROM codal_monthly WHERE symbol=? ORDER BY period_end", (symbol,))]
    db.execute("DELETE FROM events WHERE dedup_key LIKE ?", (f"codal_monthly:{symbol}:%",))
    n = 0
    company = hist[-1]["company"] if hist else symbol
    for e in derive_events(hist, cfg):
        db.execute(
            "INSERT OR IGNORE INTO events(source_id, snapshot_id, dedup_key, entity_key, entity_name, event_type, ladder,"
            " direction, mode, commodity, hs, quantity_t, event_date, publish_date, intent_or_realized, url, detail_json)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("codal", None, f"codal_monthly:{symbol}:{e['event_date']}:{e['event_type']}", f"codal:{symbol}",
             company, e["event_type"], e["ladder"], e["direction"], None, None, None, e["quantity_t"],
             e["event_date"], e["publish_date"], "realized" if e["ladder"] == 4 else "execution" if e["ladder"] == 3 else "driver",
             None, json.dumps(e["detail"], ensure_ascii=False)))
        n += 1
    db.commit()
    return n


def latest_table(db, limit: int = 30) -> list:
    """Latest month per company with change against the previous months' average."""
    ensure_schema(db)
    out = []
    for (sym,) in db.execute("SELECT DISTINCT symbol FROM codal_monthly"):
        hist = [dict(r) for r in db.execute("SELECT * FROM codal_monthly WHERE symbol=? ORDER BY period_end", (sym,))]
        h, prev = hist[-1], hist[-4:-1]
        avg = sum(p["export_t"] for p in prev) / len(prev) if prev else None
        h["export_vs_avg"] = round(h["export_t"] / avg, 2) if avg else None
        h["months"] = len(hist)
        out.append(h)
    return sorted(out, key=lambda x: -(x["export_t"] or 0))[:limit]
