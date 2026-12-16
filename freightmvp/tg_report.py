"""Per-channel report for the Telegram collector: ad rate and discovery latency.

Two numbers per channel (spec §1-2 and §20):
  * ad rate — share of collected posts that the classifier reads as a freight request
  * latency — time between publication and the moment we stored the post

Latency over a full history is always large, because old posts are read late by
design. The headline number therefore uses only posts published within
`window_h` hours before their fetch.
"""
from __future__ import annotations

import datetime as dt
import json
import statistics
from pathlib import Path

from .telegram import TG_ROLE_FA, tg_channel_rank_key, tg_channel_role


def _ts(value):
    if not value:
        return None
    try:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _median(values):
    return statistics.median(values) if values else None


def channel_stats(con, ch_ids=None, limit=None, window_h: int = 24) -> list[dict]:
    """One row per channel, in list order (row_no)."""
    q = ("SELECT c.ch_id, c.row_no, c.username, c.key, c.title, c.name, c.status, c.last_error, c.method,"
         " c.hi_mark, c.lo_mark, c.backfill_done, c.last_update_at"
         " FROM tg_channels c")
    args: list = []
    if ch_ids:
        q += f" WHERE c.ch_id IN ({','.join('?' * len(ch_ids))})"
        args += list(ch_ids)
    q += " ORDER BY COALESCE(c.row_no, 999999), c.ch_id"
    if limit:
        q += f" LIMIT {int(limit)}"
    out = []
    for row in con.execute(q, args):
        ch = dict(row)
        freight = 0
        lat_all, lat_recent = [], []
        last = None
        posts = 0
        for r in con.execute("SELECT date, fetched_at, klass FROM tg_posts WHERE ch_id=?", (ch["ch_id"],)):
            posts += 1
            if (r["klass"] or "").startswith("DEMAND"):
                freight += 1
            pub, got = _ts(r["date"]), _ts(r["fetched_at"])
            if pub and (last is None or pub > last):
                last = pub
            if not (pub and got) or got < pub:
                continue
            hours = (got - pub).total_seconds() / 3600
            lat_all.append(hours)
            if hours <= window_h:
                lat_recent.append(hours * 60)
        ch.update(posts=posts, freight=freight,
                  ad_rate=(freight / posts) if posts else None,
                  latency_all_h=_median(lat_all),
                  latency_recent_min=_median(lat_recent),
                  recent_n=len(lat_recent),
                  last_post_at=last.isoformat(sep=" ", timespec="seconds") if last else None)
        ch["role"] = tg_channel_role(ch)
        ch["role_fa"] = TG_ROLE_FA.get(ch["role"], ch["role"])
        out.append(ch)
    out.sort(key=tg_channel_rank_key)
    for role in ("primary", "load_board"):
        rank = 0
        for ch in out:
            if ch["role"] == role:
                rank += 1
                ch["rank"] = rank
    return out


def summarize(rows: list[dict], window_h: int = 24) -> dict:
    posts = sum(r["posts"] for r in rows)
    freight = sum(r["freight"] for r in rows)
    lat = [r["latency_recent_min"] for r in rows if r["latency_recent_min"] is not None]
    ok = sum(1 for r in rows if r["status"] in ("ok", "partial"))
    return {"channels": len(rows), "ok": ok, "posts": posts, "freight": freight,
            "ad_rate": (freight / posts) if posts else None,
            "window_h": window_h,
            "latency_med_min": statistics.median(lat) if lat else None,
            "latency_n": len(lat),
            "measured_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}


def _fmt(v, digits=0):
    if v is None:
        return "—"
    return f"{v:,.{digits}f}" if isinstance(v, float) else f"{v:,}"


def _pct(v, digits=1):
    return "—" if v is None else f"{v * 100:.{digits}f}%"


def print_table(rows: list[dict]) -> None:
    print(f"{'role':<10} {'rank':>4} {'channel':<28} {'status':<11} {'posts':>6} {'ads':>5} {'ad%':>6} "
          f"{'lat_min':>8} {'last_post':<17}")
    for r in rows:
        name = (r["username"] or r["key"] or "")[:28]
        print(f"{(r.get('role') or ''):<10} {_fmt(r.get('rank')):>4} {name:<28} {(r['status'] or ''):<11} {_fmt(r['posts']):>6} "
              f"{_fmt(r['freight']):>5} {_pct(r['ad_rate']):>6} "
              f"{_fmt(r['latency_recent_min']):>8} {(r['last_post_at'] or '-')[:16]:<17}")


def write(rows: list[dict], path: str | Path, window_h: int = 24) -> dict:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    res = summarize(rows, window_h)
    lat = "—" if res["latency_med_min"] is None else f"{res['latency_med_min']:.1f} دقیقه"
    head = ("# گزارش کانال‌های تلگرام — نرخ آگهی و تأخیر کشف\n\n"
            f"زمان اندازه‌گیری: {res['measured_at']} (UTC)\n\n"
            f"- کانال‌ها: {res['channels']} ({res['ok']} موفق)\n"
            f"- پست‌ها: {res['posts']:,}\n"
            f"- آگهی بار (تقاضای حمل): {res['freight']:,}\n"
            f"- نرخ آگهی: {_pct(res['ad_rate'])}\n"
            f"- میانه تأخیر کشف برای پست‌های {window_h} ساعت آخر: {lat} "
            f"({res['latency_n']} پست)\n\n"
            "ترتیب: اول کانال‌های اصلی، بعد کانال‌های تخته بار. در هر گروه، کانال با آگهی بار بیشتر بالاتر است.\n\n"
            "| نوع | رتبه | # | کانال | وضعیت | پست | آگهی | نرخ آگهی | تأخیر میانه (دقیقه) | آخرین پست | نشانگر | خطا |\n"
            "|---|---:|---:|---|---|---:|---:|---:|---:|---|---|---|\n")
    lines = []
    for r in rows:
        mark = f"hi={r['hi_mark'] or '-'} lo={r['lo_mark'] or '-'} {'کامل' if r['backfill_done'] else 'ناقص'}"
        lines.append(f"| {r.get('role_fa') or ''} | {_fmt(r.get('rank'))} | {_fmt(r['row_no'])} | @{r['username'] or r['key']} | "
                     f"{r['status'] or ''} | {_fmt(r['posts'])} | {_fmt(r['freight'])} | {_pct(r['ad_rate'])} | "
                     f"{_fmt(r['latency_recent_min'], 1)} | {(r['last_post_at'] or '—')[:16]} | {mark} | "
                     f"{(r['last_error'] or '')[:60]} |")
    path.write_text(head + "\n".join(lines) + "\n", encoding="utf-8")
    path.with_suffix(".json").write_text(json.dumps({"summary": res, "channels": rows}, ensure_ascii=False,
                                                     indent=1, default=str), encoding="utf-8")
    return res
