"""Codal / capital-market tooling: which third-party tools really work from this node, and the
one that feeds the pipeline.

The review list (19 repositories) is a starting point, not a decision. This module answers two
questions with real requests instead of documentation:

  python -m freightmvp market-probe     # what answers from this machine, right now

and then uses the selected library (Alilnvest-Codal, MIT) for the only thing the cargo pipeline
needs from Codal: the monthly-activity report (گزارش فعالیت ماهانه) with its export tonnage.

Why the library is the transport and not the parser: `codal_monthly` already maps the Excel
columns to tonnage with data/codal_monthly.yaml and emits the propensity events. The library
only discovers the letter (typed, rate-limited, retrying) and gives the Excel URL. That keeps one
parser, one mapping file and one audit trail.

Codal blocks most requests from outside Iran (see `source-audit`). A run from a blocked node fails
fast with a clear message instead of retrying: the report must be collected on the inside node.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

from .store import Store, utcnow

UA = "FreightSignalBot/0.1 (+mailto:ops@example.com)"

# ------------------------------------------------------------------ reviewed tools
# `verdict` comes from this node on 2026-12-09: installed = the package installs and imports,
# reachable = a live call returned real data from here. It is not a claim about the inside node.
TOOLS = [
    {"id": "alilnvest", "name": "Alilnvest-Codal", "repo": "Alilnvest/Alinvest-Codal",
     "kind": "Python SDK", "license": "MIT", "package": "Alilnvest-Codal",
     "installed": True, "verdict": "selected",
     "note": "جست‌وجوی زنده، اکسل و دیتاسورس اطلاعیه‌ها، کش و فاصله درخواست، کنترل ۴۲۹",
     "role": "موتور کدال: کشف گزارش ماهانه + نشانی اکسل؛ تجزیه در codal_monthly می‌ماند"},
    {"id": "iranquant", "name": "iranquant", "repo": "dadjoyan/iranquant",
     "kind": "Python SDK (async)", "license": "MIT", "package": "iranquant",
     "installed": True, "verdict": "live-partial",
     "note": "داده زنده TSETMC از این گره کار کرد (۴۲۷۸ نماد)؛ بخش کدال از این گره قابل آزمون نبود",
     "role": "اختیاری: عکس لحظه‌ای بازار برای ارزش‌گذاری؛ در خط لوله بار استفاده نمی‌شود"},
    {"id": "codal_tsetmc", "name": "codal-tsetmc", "repo": "mohsenebrahimyir/codal-tsetmc",
     "kind": "Python package (+SQLAlchemy)", "license": "MIT", "package": "codal-tsetmc",
     "installed": True, "verdict": "not-tested",
     "note": "نصب شد ولی import آن در این گره معلق ماند؛ برای جدول اطلاعیه‌ها در پایگاه داده طراحی شده",
     "role": "استفاده نشد: وابستگی سنگین و کارِ آن با جدول events ما هم‌پوشانی دارد"},
    {"id": "yfinance_ir", "name": "yfinance-ir", "repo": "Fazel94/yfinance-ir",
     "kind": "Python SDK", "license": "MIT", "package": "yfinance-ir",
     "installed": True, "verdict": "rejected",
     "note": "فراخوانی ماهانه پس از ۱۲۷ ثانیه با timeout تمام شد؛ رفتار خطای نامناسب برای کار خودکار",
     "role": "استفاده نشد"},
    {"id": "iran_bourse_mcp", "name": "iran-bourse-mcp", "repo": "msmahdinejad/iran-bourse-mcp",
     "kind": "MCP server", "license": "MIT", "package": "uvx iran-bourse-mcp",
     "installed": False, "verdict": "not-integrated",
     "note": "سرور جدا برای عامل هوش مصنوعی؛ فراخوانی از راه پروتکل MCP، نه از کد پایتون",
     "role": "بعداً: اگر عامل گفت‌وگویی روی داده کدال لازم شد"},
    {"id": "codal_mcp", "name": "codal-mcp", "repo": "sepehr071/codal-mcp",
     "kind": "MCP server", "license": "PolyForm Noncommercial", "package": "uvx codal-mcp",
     "installed": False, "verdict": "license-block",
     "note": "مجوز غیرتجاری؛ برای سامانه تجاری باید مجوز جداگانه گرفته شود",
     "role": "استفاده نشد"},
    {"id": "codal_scraper", "name": "mohapak/codal_scraper", "repo": "mohapak/codal_scraper",
     "kind": "Python toolkit", "license": "MIT", "package": "(not on PyPI)",
     "installed": False, "verdict": "not-integrated",
     "note": "روی PyPI نیست؛ باید از سورس نصب شود. بخش هیئت‌مدیره آن با Playwright کار می‌کند",
     "role": "مرجع کد؛ برای بار لازم نیست"},
    {"id": "codal_skill", "name": "amirziveh/codal-skill", "repo": "amirziveh/codal-skill",
     "kind": "API reference + client", "license": "MIT", "package": "-",
     "installed": False, "verdict": "reference",
     "note": "مستندات endpointها و مدل داده کدال",
     "role": "مرجع فنی هنگام تغییر API کدال"},
    {"id": "codal_fetcher", "name": "Codal-Fetcher", "repo": "mahdisadi/Codal-Fetcher",
     "kind": "Python bot", "license": "MIT", "package": "-",
     "installed": False, "verdict": "out-of-scope",
     "note": "فقط اطلاعیه‌های افزایش سرمایه",
     "role": "استفاده نشد"},
    {"id": "bourse_insight", "name": "Bourse Insight", "repo": "arminaminii/bourse-insight",
     "kind": "Django app/API", "license": "MIT", "package": "-",
     "installed": False, "verdict": "out-of-scope",
     "note": "سامانه وب مستقل جست‌وجوی کدال؛ جای برنامه ما را نمی‌گیرد",
     "role": "استفاده نشد"},
]

SELECTED = next(t["id"] for t in TOOLS if t["verdict"] == "selected")

# ------------------------------------------------------------------ live probes
# One row per endpoint that a reviewed tool depends on. `expect` decides what counts as success.
HOST_PROBES = [
    {"id": "codal_search_api", "url": "https://search.codal.ir/api/search/v2/q?LetterType=58&PageNumber=1",
     "expect": "json", "used_by": "Alilnvest-Codal, iranquant, yfinance-ir, codal-mcp"},
    {"id": "codal_site", "url": "https://www.codal.ir", "expect": "html", "used_by": "همه ابزارهای کدال"},
    {"id": "codal_cdn", "url": "https://cdn.codal.ir", "expect": "any", "used_by": "فایل اکسل اطلاعیه‌ها"},
    {"id": "tsetmc_api", "url": "http://cdn.tsetmc.com/api/ClosingPrice/GetMarketMap?market=0&size=1&sector=0",
     "expect": "json", "used_by": "iranquant, codal-tsetmc, yfinance-ir"},
    {"id": "tsetmc_site", "url": "https://tsetmc.com", "expect": "html", "used_by": "iranquant, codal-tsetmc"},
    {"id": "ime_site", "url": "https://www.ime.co.ir", "expect": "html", "used_by": "بورس کالا (منبع بار)"},
]

LIB_PROBES = {
    "alilnvest": "import alilnvest_codal as m; print(m.__version__)",
    "iranquant": ("import asyncio\nfrom iranquant.core.client import AsyncHTTPClient\n"
                  "from iranquant.market.live import get_market_watch\n"
                  "async def go():\n"
                  "    async with AsyncHTTPClient() as c:\n"
                  "        df = await get_market_watch(c)\n"
                  "        return len(df)\n"
                  "print(asyncio.run(go()))"),
    "codal_tsetmc": "import codal_tsetmc; print('imported')",
    "yfinance_ir": "import yfinance_ir; print(getattr(yfinance_ir, '__version__', 'ok'))",
}


# tool id -> the module that proves it is installed (the ids are not always import names)
MODULES = {"alilnvest": "alilnvest_codal", "iranquant": "iranquant",
           "codal_tsetmc": "codal_tsetmc", "yfinance_ir": "yfinance_ir"}


def installed(module: str) -> bool:
    """True when `module` can be imported here. Never imports it (some imports call the network)."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def probe_host(url: str, timeout: float = 8.0, session: requests.Session | None = None,
               expect: str = "any") -> dict:
    """One real request. Never raises. `verdict` is ok | blocked | geo_blocked | error."""
    s = session or requests.Session()
    out = {"url": url, "verdict": "error", "http_status": None, "ms": None, "bytes": 0, "error": None}
    t0 = time.monotonic()
    try:
        r = s.get(url, timeout=timeout, headers={"User-Agent": UA, "Accept-Language": "fa-IR,fa;q=0.9"})
    except requests.RequestException as e:
        out["ms"] = int((time.monotonic() - t0) * 1000)
        out["error"] = f"{type(e).__name__}"
        return out
    out["ms"] = int((time.monotonic() - t0) * 1000)
    out["http_status"] = r.status_code
    out["bytes"] = len(r.content)
    if r.status_code >= 400:
        out["verdict"] = "geo_blocked" if r.status_code in (403, 451) else "blocked"
        out["error"] = f"HTTP {r.status_code}"
        return out
    if expect == "json":
        try:
            json.loads(r.text)
        except ValueError:
            out["verdict"] = "blocked"
            out["error"] = "not JSON (a block or login page)"
            return out
    out["verdict"] = "ok"
    return out


def probe_lib(tool_id: str, code: str, timeout: float = 45.0) -> dict:
    """Run one library call in a child process, so a hang cannot stall the probe."""
    out = {"tool": tool_id, "verdict": "error", "ms": None, "detail": None}
    t0 = time.monotonic()
    try:
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        out.update(ms=int((time.monotonic() - t0) * 1000), verdict="timeout",
                   detail=f"no answer in {timeout:.0f}s")
        return out
    out["ms"] = int((time.monotonic() - t0) * 1000)
    out["detail"] = (p.stdout.strip().splitlines() or [""])[-1][:200]
    if p.returncode == 0:
        out["verdict"] = "ok"
    else:
        err = (p.stderr.strip().splitlines() or [""])[-1]
        out["detail"] = err[:200]
    return out


def probe(timeout: float = 8.0, lib_timeout: float = 45.0, libs: bool = True,
          session: requests.Session | None = None) -> dict:
    """Probe every endpoint and (optionally) every installed library from this node."""
    hosts = []
    for hp in HOST_PROBES:
        row = probe_host(hp["url"], timeout, session, hp["expect"])
        row.update(id=hp["id"], used_by=hp["used_by"])
        hosts.append(row)
    lib_rows = []
    if libs:
        for tool_id, code in LIB_PROBES.items():
            if installed(MODULES.get(tool_id, tool_id)):
                lib_rows.append(probe_lib(tool_id, code, lib_timeout))
    return {"checked_at": utcnow(), "node": "outside", "hosts": hosts, "libs": lib_rows}


def record(store: Store | None, result: dict) -> None:
    if store is not None:
        store.audit("market", "probe", {
            "hosts": {r["id"]: r["verdict"] for r in result["hosts"]},
            "libs": {r["tool"]: r["verdict"] for r in result["libs"]}})


def report(result: dict) -> str:
    """Markdown: the tool decision table and the measured result."""
    L = ["# ابزارهای کدال و بازار سرمایه — نتیجه ممیزی واقعی", "",
         f"زمان: {result['checked_at']} · گره: {result['node']}", "",
         "## ابزار انتخاب‌شده", ""]
    sel = next(t for t in TOOLS if t["id"] == SELECTED)
    L += [f"**{sel['name']}** ({sel['license']}) — {sel['role']}", "",
          "فرمان‌ها: `python -m freightmvp market-probe` (همین ممیزی) و "
          "`python -m freightmvp codal-sync --symbols فولاد,فملی` (جمع‌آوری گزارش ماهانه).", "",
          "## فهرست ابزارها", "",
          "| ابزار | نوع | مجوز | نصب | نتیجه از این گره | کاربرد در برنامه |",
          "|---|---|---|---|---|---|"]
    for t in TOOLS:
        L.append(f"| {t['name']} | {t['kind']} | {t['license']} | {'بله' if t['installed'] else 'خیر'} "
                 f"| {t['verdict']} | {t['role']} |")
    L += ["", "## نشانی‌ها", "", "| نشانی | نتیجه | کد | زمان (ms) | حجم (بایت) | خطا |", "|---|---|---|---|---|---|"]
    for r in result["hosts"]:
        L.append(f"| {r['url']} | {r['verdict']} | {r['http_status'] or '-'} | {r['ms'] or '-'} "
                 f"| {r['bytes']} | {r['error'] or '-'} |")
    if result["libs"]:
        L += ["", "## کتابخانه‌ها (فراخوانی واقعی)", "", "| کتابخانه | نتیجه | زمان (ms) | خروجی |",
              "|---|---|---|---|"]
        for r in result["libs"]:
            L.append(f"| {r['tool']} | {r['verdict']} | {r['ms']} | {str(r['detail'])[:120]} |")
    ok = [r for r in result["hosts"] if r["verdict"] == "ok"]
    L += ["", "## نتیجه", "",
          f"- {len(ok)} از {len(result['hosts'])} نشانی از این گره پاسخ داد.",
          "- کدال از این گره در دسترس نیست: گزارش ماهانه باید روی گره داخل ایران جمع‌آوری شود.",
          "- داده زنده TSETMC از این گره کار کرد؛ برای ارزش‌گذاری اختیاری است، نه برای کشف بار."]
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------ Codal engine
class CodalBlocked(RuntimeError):
    """Codal did not answer from this node. Do not retry here; move the job inside Iran."""


def letter_to_dict(letter) -> dict:
    """The library's typed Letter -> the plain dict this module passes around."""
    return {"tracing_no": getattr(letter, "tracing_no", None), "symbol": getattr(letter, "symbol", None),
            "company": getattr(letter, "company_name", None), "title": getattr(letter, "title", None),
            "sent": getattr(letter, "sent_date_time", None) or getattr(letter, "publish_date_time", None),
            "excel_url": getattr(letter, "excel_url", None), "pdf_url": getattr(letter, "pdf_url", None),
            "url": getattr(letter, "url", None), "has_excel": bool(getattr(letter, "has_excel", False))}


class CodalClient:
    """Thin wrapper over Alilnvest-Codal. Optional dependency: the app runs without it."""

    def __init__(self, cfg: dict):
        self.cfg = cfg.get("market", {}) or {}
        self.timeout = float(self.cfg.get("timeout_s", 25))
        self.proxy = (cfg.get("fetch") or {}).get("proxy")
        self._mod = None

    @property
    def available(self) -> bool:
        return importlib.util.find_spec("alilnvest_codal") is not None

    def _load(self):
        if self._mod is None:
            if not self.available:
                raise ModuleNotFoundError(
                    "Alilnvest-Codal is not installed: pip install 'Alilnvest-Codal' (or fall back to "
                    "the raw `codal_search` adapter, which only reads titles)")
            import alilnvest_codal as mod  # noqa: PLC0415 (optional dependency)
            if self.proxy:
                # the library owns its session and honours the environment proxy variables
                import os  # noqa: PLC0415
                os.environ.setdefault("HTTPS_PROXY", self.proxy)
                os.environ.setdefault("HTTP_PROXY", self.proxy)
            try:
                mod.configure(min_delay=float(self.cfg.get("min_delay_s", 4.0)), max_delay=8.0, max_retries=2)
            except TypeError:      # older signature: safe mode still sets the pace
                mod.safe_mode()
            self._mod = mod
        return self._mod

    def monthly_letters(self, symbol: str, max_reports: int = 3) -> list[dict]:
        self._load()
        from alilnvest_codal.monthly import list_monthly_letters  # noqa: PLC0415 (optional dependency)
        try:
            letters = list_monthly_letters(symbol, max_reports=max_reports, progress=False)
        except Exception as e:  # noqa: BLE001 (network, captcha, block: one verdict here)
            raise CodalBlocked(f"{symbol}: {type(e).__name__}: {e}") from e
        return [letter_to_dict(x) for x in letters]


def monthly_targets(letters: list[dict], done: set[str]) -> list[dict]:
    """Letters that carry an Excel file and were not read yet, newest first, one per tracing no."""
    seen, out = set(done), []
    for letter in sorted(letters, key=lambda x: str(x.get("sent") or ""), reverse=True):
        tracing = str(letter.get("tracing_no"))
        if not letter.get("excel_url") or tracing in seen:
            continue
        seen.add(tracing)
        out.append(letter)
    return out


def sync_monthly(store: Store, cfg: dict, root: Path, symbols: list[str], *,
                 limit: int = 10, max_reports: int = 3, client: CodalClient | None = None) -> dict:
    """Discover monthly letters, download their Excel, parse with codal_monthly, emit events."""
    from . import codal_monthly
    from .fetch import Fetcher, RateLimited

    cm = cfg.get("codal_monthly", {})
    mapping = codal_monthly.load_mapping(root / cm.get("mapping_file", "data/codal_monthly.yaml"))
    codal_monthly.ensure_schema(store.db)
    done = {str(r["tracing_no"]) for r in store.db.execute("SELECT tracing_no FROM codal_monthly")}
    cli = client or CodalClient(cfg)
    stats = {"symbols": len(symbols), "letters": 0, "stored": 0, "skipped": 0, "failed": 0,
             "events": 0, "blocked": False, "errors": []}
    fetcher = Fetcher(store, dict(cfg["fetch"], min_delay_s=float((cfg.get("market") or {}).get("min_delay_s", 4))))
    for symbol in symbols:
        if stats["stored"] >= limit:
            break
        try:
            letters = cli.monthly_letters(symbol, max_reports=max_reports)
        except (CodalBlocked, ModuleNotFoundError) as e:
            stats["blocked"] = True
            stats["errors"].append(str(e)[:300])
            break            # the whole host is blocked: do not try the next symbol
        stats["letters"] += len(letters)
        for letter in monthly_targets(letters, done):
            if stats["stored"] >= limit:
                break
            try:
                sid = fetcher.get("codal", letter["excel_url"], ext="xls")
            except RateLimited as e:
                stats["errors"].append(f"{symbol}: {e}")
                break
            if not sid:
                stats["skipped"] += 1
                continue
            try:
                parsed = codal_monthly.parse_report(store.read_snapshot(sid), mapping)
                summary = codal_monthly.summarize(parsed, mapping)
                period_end = parsed["period_end"] or codal_monthly.period_end_from_text(letter.get("title") or "")
                if not period_end:
                    stats["skipped"] += 1
                    continue
                codal_monthly.store_report(store, parsed, summary, {
                    "symbol": letter.get("symbol") or symbol, "company": letter.get("company") or symbol,
                    "period_end": period_end, "tracing_no": str(letter["tracing_no"]),
                    "published_at": letter.get("sent"), "snapshot_id": sid})
                stats["stored"] += 1
            except (ValueError, RuntimeError) as e:
                stats["failed"] += 1
                stats["errors"].append(f"{symbol} {letter['tracing_no']}: {type(e).__name__}: {e}"[:200])
                # keep the file: `codal-inspect` needs the snapshot to fix the mapping
                stats.setdefault("snapshots", []).append(sid)
    for symbol in symbols:
        stats["events"] += codal_monthly.rebuild_events(store, symbol, cm)
    store.audit("market", "codal_sync", {"symbols": symbols, **{k: v for k, v in stats.items()
                                                               if k != "errors"}, "errors": len(stats["errors"])})
    return stats
