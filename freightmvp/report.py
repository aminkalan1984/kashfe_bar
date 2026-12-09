"""Static RTL HTML dashboard: opportunities, review queue, forecasts, source reliability, audit head."""
from __future__ import annotations

import datetime as dt
import html
import json
from pathlib import Path

from .pipeline import current_regime
from .codal_monthly import latest_table
from .score import ROUTE_FA, beta_mean

CSS = """body{font-family:Vazirmatn,Tahoma,sans-serif;direction:rtl;margin:24px;color:#1b2733;background:#f7f9fb}
h1{color:#1F3A5F;margin:0 0 4px}h2{color:#1F3A5F;border-bottom:2px solid #E07A1F;padding-bottom:4px;margin-top:32px}
.banner{background:#FDF1E6;border-right:5px solid #E07A1F;padding:10px 14px;margin:12px 0}
table{border-collapse:collapse;width:100%;background:#fff;font-size:13px}th{background:#1F3A5F;color:#fff;padding:6px}
td{border:1px solid #d9e1ea;padding:6px;vertical-align:top}tr:nth-child(even) td{background:#f5f7fa}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;color:#fff}
.direct{background:#2e7d32}.human_review{background:#E07A1F}.legal_review{background:#8e24aa}
.audit_sample{background:#607d8b}.archive{background:#9e9e9e}.blocked{background:#c62828}
.small{font-size:11px;color:#5b6b7b}.mono{font-family:Consolas,monospace;direction:ltr;unicode-bidi:embed}
.forecast{background:#EAF0F7;color:#1F3A5F}"""


def _e(x) -> str:
    return html.escape("" if x is None else str(x))


def _fv(fields: dict, k: str):
    f = (fields.get(k) or {}).get("value") or {}
    return f.get("value") if isinstance(f, dict) else None


def build_report(store, cfg: dict, out: str | Path, now: dt.date | None = None) -> Path:
    now = now or dt.date.today()
    db = store.db
    reg = current_regime(cfg.get("regimes", []), now)
    opps = db.execute("SELECT * FROM opportunities WHERE status='open' AND score IS NOT NULL ORDER BY score DESC").fetchall()
    counts = {}
    for o in opps:
        counts[o["route"]] = counts.get(o["route"], 0) + 1
    ok, n_audit, bad = store.verify_audit()
    head = db.execute("SELECT hash FROM audit_log ORDER BY entry_id DESC LIMIT 1").fetchone()
    H = [f"<!doctype html><html lang='fa' dir='rtl'><head><meta charset='utf-8'><title>سامانه کشف بار هوشمند</title><style>{CSS}</style></head><body>",
         f"<h1>سامانه کشف بار هوشمند — پایش و اعتبارسنجی درخواستهای حمل بینالمللی</h1><div class='small'>تاریخ گزارش: {now.isoformat()} — مدل: rules-0.1 (فاز ۱، قاعدهمحور)</div>"]
    if reg:
        H.append(f"<div class='banner'><b>رژیم عملیاتی جاری:</b> {_e(reg.get('name'))} (از {_e(reg.get('from'))})"
                 f" — {_e(reg.get('note', ''))}</div>")
    H.append("<div class='banner'>" + " · ".join(f"{_e(ROUTE_FA.get(k, k))}: {v}" for k, v in sorted(counts.items())) +
             f" · زنجیره ممیزی: {'سالم' if ok else 'شکسته در رکورد ' + str(bad)} ({n_audit} رکورد)</div>")

    H.append("<h2>فرصتها (درخواستهای قطعی)</h2><table><tr><th>امتیاز</th><th>مسیر</th><th>کالا / مقدار</th>"
             "<th>روش</th><th>P اعتبار</th><th>تازگی</th><th>ارزش</th><th>شواهد</th><th>اقدام</th><th>دلیل امتیاز</th><th>منشأ</th></tr>")
    for o in opps:
        f = json.loads(o["fields_json"] or "{}")
        route = f"{_e(_fv(f, 'origin') or '؟')} ← {_e(_fv(f, 'destination') or '؟')}"
        qty = _fv(f, "quantity_t")
        cont = _fv(f, "containers")
        amount = f"{qty:g} تن" if qty else (f"{cont['count']} کانتینر {cont.get('size') or ''}" if cont else "")
        ev = db.execute("SELECT evidence_id, source_id, url, snapshot_id, published_at FROM evidence WHERE opp_id=? ORDER BY evidence_id",
                        (o["opp_id"],)).fetchall()
        prov = "<br>".join(
            f"<span class='small'>{_e(e['source_id'])} · {_e((e['published_at'] or '')[:10])}"
            + (f" · <a href='{_e(e['url'])}'>پیوند</a>" if e["url"] else "")
            + (f" · snapshot {e['snapshot_id']}" if e["snapshot_id"] else "") + "</span>" for e in ev[:4])
        H.append(f"<tr><td><b>{o['score']:.3f}</b><div class='small mono'>{_e(o['opp_id'])}</div></td><td>{route}</td>"
                 f"<td>{_e(_fv(f, 'commodity') or '')} {_e(amount)}</td><td>{_e(_fv(f, 'mode') or '')}</td>"
                 f"<td>{o['p_valid']:.2f}</td><td>{o['freshness']:.2f}</td><td>{o['value']:.2f}</td>"
                 f"<td>{o['n_independent']} مستقل / {o['n_evidence']}</td>"
                 f"<td><span class='tag {o['route']}'>{_e(ROUTE_FA.get(o['route'], o['route']))}</span></td>"
                 f"<td class='small'>{_e(o['explanation'])}</td><td>{prov}</td></tr>")
    H.append("</table>")

    H.append("<h2>تقاضای احتمالی <span class='tag forecast'>پیشبینی، نه درخواست</span></h2>"
             "<table><tr><th>نهاد</th><th>امتیاز تمایل</th><th>جهت</th><th>افق</th><th>رویدادها</th><th>مهمترین رویدادها</th></tr>")
    for p in db.execute("SELECT * FROM propensity ORDER BY score DESC LIMIT 50"):
        tops = json.loads(p["top_events"] or "[]")
        t = "<br>".join(f"{_e(x['type'])} · {_e((x['date'] or '')[:10])}" + (f" · <a href='{_e(x['url'])}'>منبع</a>" if x.get("url") else "")
                        for x in tops)
        H.append(f"<tr><td>{_e(p['entity_name'])}<div class='small mono'>{_e(p['entity_key'])}</div></td><td>{p['score']:.2f}</td>"
                 f"<td>{_e(p['direction'])}</td><td>{_e(p['horizon'])}</td><td>{p['n_events']}</td><td class='small'>{t}</td></tr>")
    H.append("</table>")
    pol = db.execute("SELECT * FROM events WHERE ladder=0 ORDER BY publish_date DESC LIMIT 20").fetchall()
    if pol:
        H.append("<h2>رویدادهای محرک (سیاست و بازار)</h2><table><tr><th>تاریخ</th><th>نوع</th><th>جهت</th><th>موضوع</th><th>منبع</th></tr>")
        for e in pol:
            H.append(f"<tr><td>{_e((e['publish_date'] or '')[:10])}</td><td>{_e(e['event_type'])}</td><td>{_e(e['direction'])}</td>"
                     f"<td>{_e(e['entity_name'])}</td><td>{('<a href=' + chr(39) + _e(e['url']) + chr(39) + '>پیوند</a>') if e['url'] else _e(e['source_id'])}</td></tr>")
        H.append("</table>")

    cm = latest_table(db)
    if cm:
        H.append("<h2>گزارش ماهانه کدال: تناژ صادرات و واردات مواد اولیه</h2><table><tr><th>شرکت</th><th>پایان دوره</th>"
                 "<th>صادرات (تن)</th><th>نسبت به میانگین ۳ ماه قبل</th><th>تولید (تن)</th><th>فروش (تن)</th>"
                 "<th>مواد اولیه وارداتی (تن)</th><th>ماههای ثبتشده</th><th>هشدار</th></tr>")
        for h in cm:
            ratio = "—" if h["export_vs_avg"] is None else f"{h['export_vs_avg']:.2f}"
            warn = "، ".join(json.loads(h["warnings"] or "[]"))[:120]
            H.append(f"<tr><td>{_e(h['company'])}<div class='small mono'>{_e(h['symbol'])}</div></td><td>{_e(h['period_end'])}</td>"
                     f"<td>{h['export_t']:,.0f}</td><td>{ratio}</td><td>{h['production_t']:,.0f}</td><td>{h['sales_t']:,.0f}</td>"
                     f"<td>{h['rawmat_import_t']:,.0f}</td><td>{h['months']}</td><td class='small'>{_e(warn)}</td></tr>")
        H.append("</table>")

    H.append("<h2>اعتبار منابع (بهروزشونده با بازخورد)</h2><table><tr><th>منبع</th><th>رده</th><th>α/β اولیه</th>"
             "<th>تأیید / جعلی</th><th>اعتبار فعلی</th></tr>")
    for s in db.execute("SELECT * FROM sources ORDER BY tier, source_id"):
        H.append(f"<tr><td>{_e(s['name'])}</td><td>{_e(s['tier'])}</td><td>{s['alpha0']:g}/{s['beta0']:g}</td>"
                 f"<td>{s['pos']:.1f} / {s['neg']:.1f}</td><td>{beta_mean(s['alpha0'], s['beta0'], s['pos'], s['neg']):.2f}</td></tr>")
    H.append("</table>")
    H.append(f"<p class='small'>آخرین هش زنجیره ممیزی: <span class='mono'>{_e(head['hash'] if head else '')}</span></p></body></html>")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(H), encoding="utf-8")
    return out
