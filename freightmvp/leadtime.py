"""Lead-time and leading-indicator measurement: did the events really come before shipments?

Entity level (per event type), for every event the first later shipment of the same entity:
  * hit rate within a horizon against a matched baseline: the SAME entity at random dates
    (controls), so a company that ships often does not make every event look predictive;
  * lift = hit rate / baseline, one-sided binomial p-value, Benjamini-Hochberg q-value across
    event types, bootstrap confidence interval of the lift;
  * Kaplan-Meier lead-time distribution (events with no shipment yet are censored, not dropped).
Aggregate level (monthly series): prewhitened cross-correlation and a Granger F-test between the
monthly count of each event type and monthly shipped tonnage.

Only publish dates of events are used (what was knowable at the time). Outcome data must be
independent of the events: customs or partner-country statistics, the company's own shipment
records, or Codal monthly exports for events that do not come from Codal monthly reports.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import random
from pathlib import Path

from .adapters import decode, jalali_or_iso
from .normalize import fold
from .predictive import resolve_entity
from .store import utcnow

SHIP_SCHEMA = """
CREATE TABLE IF NOT EXISTS shipments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, entity_key TEXT, entity_name TEXT, ship_date TEXT, direction TEXT,
  mode TEXT, quantity_t REAL, source TEXT, ref TEXT, created_at TEXT,
  UNIQUE(entity_key, ship_date, direction, source, ref));
"""
VERDICT_FA = {"leading": "پیشرو (تأیید شد)", "not_shown": "پیشرو بودن نشان داده نشد", "negative": "کمتر از پایه (منفی)",
              "insufficient": "داده کافی نیست"}


def lt_date(s):
    if not s:
        return None
    if isinstance(s, dt.date):
        return s
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except ValueError:
        iso = jalali_or_iso(str(s))
        return dt.date.fromisoformat(iso[:10]) if iso else None


def ensure_shipments(db) -> None:
    db.executescript(SHIP_SCHEMA)


def lt_orgs(db) -> list:
    return [dict(r) for r in db.execute("SELECT * FROM organizations")]


def lt_entity(row: dict, orgs: list) -> tuple:
    nid = (row.get("national_id") or "").strip()
    if nid:
        for o in orgs:
            if o.get("national_id") == nid:
                return "org:" + nid, o["name"]
        return "nid:" + nid, row.get("name") or nid
    if (row.get("entity_key") or "").strip():
        key, name = row["entity_key"].strip(), row.get("name")
    elif (row.get("codal_symbol") or "").strip():
        key, name = "codal:" + row["codal_symbol"].strip(), row.get("name")
    elif (row.get("name") or "").strip():
        key, name = "org:" + fold(row["name"]), row["name"]
    else:
        return None, None
    return resolve_entity(key, name, orgs)


def import_shipments(store, body: bytes, source: str = "import") -> tuple[int, int]:
    """CSV: date, direction (export/import), mode, quantity_t, and one of national_id / codal_symbol /
    entity_key / name; optional source, ref."""
    db = store.db
    ensure_shipments(db)
    orgs, n, skipped = lt_orgs(db), 0, 0
    for i, r in enumerate(csv.DictReader(io.StringIO(decode(body)))):
        key, name = lt_entity(r, orgs)
        d = lt_date(r.get("date"))
        if not key or not d:
            skipped += 1
            continue
        try:
            q = float(str(r.get("quantity_t") or "").replace(",", "")) if (r.get("quantity_t") or "").strip() else None
        except ValueError:
            q = None
        cur = db.execute("INSERT OR IGNORE INTO shipments(entity_key, entity_name, ship_date, direction, mode, quantity_t,"
                         " source, ref, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         (key, name, d.isoformat(), (r.get("direction") or "").strip().lower() or None,
                          (r.get("mode") or "").strip().lower() or None, q, r.get("source") or source,
                          r.get("ref") or f"row{i}", utcnow()))
        n += cur.rowcount
    db.commit()
    store.audit("leadtime", "import_shipments", {"rows": n, "skipped": skipped, "source": source})
    return n, skipped


def load_outcomes(db, orgs: list, codal_monthly: bool = False) -> dict:
    """entity -> sorted [(date, direction, tons, source)]"""
    ensure_shipments(db)
    out: dict = {}
    for r in db.execute("SELECT * FROM shipments"):
        key = resolve_entity(r["entity_key"], r["entity_name"], orgs)[0]
        out.setdefault(key, []).append((lt_date(r["ship_date"]), r["direction"], r["quantity_t"], r["source"]))
    if codal_monthly:
        try:
            rows = db.execute("SELECT * FROM codal_monthly").fetchall()
        except Exception:  # noqa: BLE001 - table absent when no monthly report was imported
            rows = []
        for r in rows:
            key = resolve_entity("codal:" + r["symbol"], r["company"], orgs)[0]
            d = lt_date(r["period_end"])
            if (r["export_t"] or 0) > 0:
                out.setdefault(key, []).append((d, "export", r["export_t"], "codal_monthly"))
            if (r["rawmat_import_t"] or 0) > 0 or (r["rawmat_import_amount"] or 0) > 0:
                out.setdefault(key, []).append((d, "import", r["rawmat_import_t"] or None, "codal_monthly"))
    for v in out.values():
        v.sort(key=lambda x: x[0])
    return out


def load_events(db, orgs: list, types=None, sources=None, skip_codal_monthly: bool = False) -> list:
    evs = []
    for r in db.execute("SELECT * FROM events"):
        if types and r["event_type"] not in types:
            continue
        if sources and r["source_id"] not in sources:
            continue
        if skip_codal_monthly and (r["dedup_key"] or "").startswith("codal_monthly:"):
            continue
        t0 = lt_date(r["publish_date"] or r["event_date"])
        if not t0:
            continue
        key, name = resolve_entity(r["entity_key"], r["entity_name"], orgs)
        evs.append({"entity": key, "name": name, "type": r["event_type"], "t0": t0, "direction": r["direction"],
                    "source": r["source_id"], "entity_level": not (key == "market" or key.startswith("commodity:"))})
    return evs


# ------------------------------------------------------------------ statistics
def binom_sf(k: int, n: int, p: float) -> float:
    """P(X >= k) for X ~ Binomial(n, p)."""
    if k <= 0:
        return 1.0
    if p <= 0:
        return 0.0
    if p >= 1:
        return 1.0
    if n > 3000:
        mu, sd = n * p, math.sqrt(n * p * (1 - p))
        return 0.5 * math.erfc((k - 0.5 - mu) / (sd * math.sqrt(2)))
    lp, lq, tot = math.log(p), math.log1p(-p), 0.0
    for i in range(k, n + 1):
        tot += math.exp(math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * lp + (n - i) * lq)
    return min(1.0, tot)


def bh(ps: list) -> list:
    """Benjamini-Hochberg q-values (None stays None)."""
    idx = [i for i, p in enumerate(ps) if p is not None]
    q = [None] * len(ps)
    m, prev = len(idx), 1.0
    for rank, i in reversed(list(enumerate(sorted(idx, key=lambda i: ps[i]), 1))):
        prev = min(prev, ps[i] * m / rank)
        q[i] = prev
    return q


def km_quantiles(obs: list, qs=(0.25, 0.5, 0.75)) -> dict:
    """obs: [(days, shipped?)]. Kaplan-Meier quantiles of time to shipment (None if not reached)."""
    out, S = {q: None for q in qs}, 1.0
    for t in sorted({d for d, e in obs if e}):
        at_risk = sum(1 for d, _ in obs if d >= t)
        deaths = sum(1 for d, e in obs if d == t and e)
        S *= 1 - deaths / at_risk
        for q in qs:
            if out[q] is None and 1 - S >= q:
                out[q] = t
    return out


def lt_betacf(a, b, x):
    tiny, qab, qap, qam = 1e-300, a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    d = 1 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1 + aa * d; d = 1 / (d if abs(d) > tiny else tiny)
        c = 1 + aa / c; c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1 + aa * d; d = 1 / (d if abs(d) > tiny else tiny)
        c = 1 + aa / c; c = c if abs(c) > tiny else tiny
        de = d * c
        h *= de
        if abs(de - 1) < 3e-14:
            break
    return h


def lt_betainc(a, b, x):
    """Regularized incomplete beta I_x(a, b)."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1 - x))
    if x < (a + 1) / (a + b + 2):
        return bt * lt_betacf(a, b, x) / a
    return 1 - bt * lt_betacf(b, a, 1 - x) / b


def f_sf(F, d1, d2):
    """P(F_{d1,d2} > F)."""
    return lt_betainc(d2 / 2, d1 / 2, d2 / (d2 + d1 * F))


def lt_solve(A, b):
    n = len(A)
    M = [list(A[i]) + [b[i]] for i in range(n)]
    for i in range(n):
        M[i][i] += 1e-9
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-12:
            return None
        M[c], M[p] = M[p], M[c]
        for r in range(n):
            if r != c:
                f = M[r][c] / M[c][c]
                M[r] = [x - f * y for x, y in zip(M[r], M[c])]
    return [M[i][n] / M[i][i] for i in range(n)]


def lt_rss(X, y):
    k = len(X[0])
    A = [[sum(r[i] * r[j] for r in X) for j in range(k)] for i in range(k)]
    b = [sum(r[i] * v for r, v in zip(X, y)) for i in range(k)]
    beta = lt_solve(A, b)
    if beta is None:
        return None
    return sum((v - sum(bi * xi for bi, xi in zip(beta, r))) ** 2 for r, v in zip(X, y))


def lt_granger(x, y, p=3):
    """Does x help predict y beyond y's own past? -> (F, p-value) or (None, None)."""
    n = len(y) - p
    d2 = n - 2 * p - 1
    if n <= 0 or d2 <= 0:
        return None, None
    Xr = [[1.0] + [y[t - i] for i in range(1, p + 1)] for t in range(p, len(y))]
    Xu = [row + [x[t - i] for i in range(1, p + 1)] for row, t in zip(Xr, range(p, len(y)))]
    yy = y[p:]
    rr, ru = lt_rss(Xr, yy), lt_rss(Xu, yy)
    if rr is None or ru is None or ru <= 1e-12:
        return None, None
    F = max(0.0, ((rr - ru) / p) / (ru / d2))
    return F, f_sf(F, p, d2)


def lt_prewhiten(x, y):
    """AR(1) filter estimated on x, applied to both series."""
    mx, my = sum(x) / len(x), sum(y) / len(y)
    xc, yc = [v - mx for v in x], [v - my for v in y]
    den = sum(v * v for v in xc[:-1])
    phi = sum(a * b for a, b in zip(xc[1:], xc[:-1])) / den if den else 0.0
    return [xc[t] - phi * xc[t - 1] for t in range(1, len(xc))], [yc[t] - phi * yc[t - 1] for t in range(1, len(yc))]


def lt_corr(a, b):
    n = len(a)
    if n < 3:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    va, vb = sum((v - ma) ** 2 for v in a), sum((v - mb) ** 2 for v in b)
    if va <= 0 or vb <= 0:
        return None
    return sum((p - ma) * (q - mb) for p, q in zip(a, b)) / math.sqrt(va * vb)


# ------------------------------------------------------------------ analyses
def lt_dir_ok(ev_dir, sh_dir) -> bool:
    return ev_dir in (None, "", "both") or sh_dir in (None, "") or ev_dir == sh_dir


def lt_next(ships: list, t0, ev_dir):
    for d, sd, _q, _s in ships:
        if d > t0 and lt_dir_ok(ev_dir, sd):
            return d
    return None


def entity_analysis(events: list, outcomes: dict, horizon: int = 180, until=None, start=None, controls: int = 20,
                    seed: int = 1, min_n: int = 30, n_boot: int = 500, min_lift: float = 1.2, alpha: float = 0.05):
    evs_all = [e for e in events if e["entity_level"]]
    ship_dates = [s[0] for v in outcomes.values() for s in v]
    if not evs_all or not ship_dates:
        return [], []
    until = until or max(ship_dates)
    start = start or min([e["t0"] for e in evs_all] + ship_dates)
    ctrl_hi = until - dt.timedelta(days=horizon)
    span = (ctrl_hi - start).days
    rng = random.Random(seed)
    by_type: dict = {}
    for e in evs_all:
        by_type.setdefault(e["type"], []).append(e)
    rows, detail = [], []
    for t, evs in sorted(by_type.items()):
        km, pairs, covered = [], [], 0
        for e in evs:
            ships = outcomes.get(e["entity"], [])
            covered += bool(ships)
            if e["t0"] >= until:
                continue
            nxt = lt_next(ships, e["t0"], e["direction"])
            lead = (nxt - e["t0"]).days if nxt and nxt <= until else None
            km.append((lead, True) if lead is not None else ((until - e["t0"]).days, False))
            hit = crate = None
            if e["t0"] <= ctrl_hi and span > 0:
                hit = lead is not None and lead <= horizon
                ch = 0
                for _ in range(controls):
                    rd = start + dt.timedelta(days=rng.randrange(span + 1))
                    c = lt_next(ships, rd, e["direction"])
                    ch += c is not None and (c - rd).days <= horizon
                crate = ch / controls
                pairs.append((hit, crate))
            detail.append({"event_type": t, "entity": e["entity"], "name": e.get("name"), "published": e["t0"].isoformat(),
                           "next_shipment": nxt.isoformat() if nxt else "", "lead_days": lead if lead is not None else "",
                           "evaluable": hit is not None, "hit": "" if hit is None else int(hit),
                           "control_rate": "" if crate is None else round(crate, 3)})
        n = len(pairs)
        h = sum(1 for p in pairs if p[0])
        base = sum(p[1] for p in pairs) / n if n else None
        rate = h / n if n else None
        floor = 0.5 / (n * controls) if n else None
        lift = rate / max(base, floor) if n else None
        p = binom_sf(h, n, max(base, floor)) if n else None
        ci = (None, None)
        if n >= 5:
            boots = []
            for _ in range(n_boot):
                s = [pairs[rng.randrange(n)] for _ in range(n)]
                bb = sum(x[1] for x in s) / n
                boots.append((sum(1 for x in s if x[0]) / n) / max(bb, floor))
            boots.sort()
            ci = (boots[int(0.025 * (n_boot - 1))], boots[int(0.975 * (n_boot - 1))])
        qs = km_quantiles(km)
        rows.append({"event_type": t, "n_events": len(evs), "n_entities": len({e["entity"] for e in evs}),
                     "coverage": round(covered / len(evs), 3), "n_evaluable": n, "hits": h,
                     "hit_rate": rate, "base_rate": base, "lift": lift, "lift_ci": ci, "p": p,
                     "lead_p25": qs[0.25], "lead_median": qs[0.5], "lead_p75": qs[0.75],
                     "n_followed": sum(1 for _, e in km if e)})
    for r, q in zip(rows, bh([r["p"] for r in rows])):
        r["q"] = q
        if r["n_evaluable"] < min_n:
            r["verdict"] = "insufficient"
        elif q is not None and q <= alpha and (r["lift"] or 0) >= min_lift:
            r["verdict"] = "leading"
        elif r["lift_ci"][1] is not None and r["lift_ci"][1] < 1:
            r["verdict"] = "negative"
        else:
            r["verdict"] = "not_shown"
    return rows, detail


def lt_month(d) -> tuple:
    return (d.year, d.month)


def aggregate_analysis(events: list, outcomes: dict, until, start, direction=None, maxlag: int = 6,
                       granger_lags: int = 3, min_months: int = 24) -> dict:
    months, y_, m_ = [], start.year, start.month
    while (y_, m_) <= lt_month(until):
        months.append((y_, m_))
        y_, m_ = (y_ + 1, 1) if m_ == 12 else (y_, m_ + 1)
    if len(months) < min_months:
        return {"n_months": len(months), "note": "too_short", "rows": []}
    idx = {m: i for i, m in enumerate(months)}
    y = [0.0] * len(months)
    for v in outcomes.values():
        for d, sd, q, _s in v:
            if direction and sd and sd != direction:
                continue
            i = idx.get(lt_month(d))
            if i is not None:
                y[i] += q if q is not None else 1.0
    rows = []
    for t in sorted({e["type"] for e in events}):
        x = [0.0] * len(months)
        for e in events:
            if e["type"] == t and lt_month(e["t0"]) in idx:
                x[idx[lt_month(e["t0"])]] += 1
        if sum(x) < 5:
            rows.append({"event_type": t, "note": "too_few", "n": int(sum(x))})
            continue
        xw, yw = lt_prewhiten(x, y)
        ccf = [(k, lt_corr(xw[: len(xw) - k] if k else xw, yw[k:])) for k in range(0, maxlag + 1)]
        cand = [c for c in ccf[1:] if c[1] is not None]
        best = max(cand, key=lambda c: c[1]) if cand else (None, None)
        F, p = lt_granger(x, y, granger_lags)
        rows.append({"event_type": t, "n": int(sum(x)), "best_lag": best[0], "best_r": best[1],
                     "band": 1.96 / math.sqrt(len(xw)), "ccf": ccf, "granger_F": F, "granger_p": p})
    for r, q in zip(rows, bh([r.get("granger_p") for r in rows])):
        r["granger_q"] = q
    return {"n_months": len(months), "rows": rows}


# ------------------------------------------------------------------ report
def _f(x, d=2) -> str:
    return "—" if x is None or x == "" else (f"{x:.{d}f}" if isinstance(x, float) else str(x))


def write_leadtime(rows: list, detail: list, agg: dict, out_dir, params: dict) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "leadtime_events.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["event_type", "entity", "name", "published", "next_shipment", "lead_days",
                                          "evaluable", "hit", "control_rate"])
        w.writeheader()
        w.writerows(detail)
    with open(out / "leadtime_by_type.csv", "w", encoding="utf-8-sig", newline="") as f:
        cols = ["event_type", "n_events", "n_entities", "coverage", "n_evaluable", "hits", "hit_rate", "base_rate", "lift",
                "lift_ci_low", "lift_ci_high", "p", "q", "lead_p25", "lead_median", "lead_p75", "verdict"]
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(dict(r, lift_ci_low=r["lift_ci"][0], lift_ci_high=r["lift_ci"][1]))
    (out / "leadtime.json").write_text(json.dumps({"params": params, "by_type": rows, "aggregate": agg},
                                                  ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    H = params["horizon"]
    L = ["# سنجش فاصله زمانی و پیشرو بودن سیگنالها", "",
         f"- زمان: {utcnow()} · افق: {H} روز · دادههای حمل تا {params['until']} · کنترل برای هر رویداد: {params['controls']}",
         f"- منبع نتیجه (حمل واقعی): {params['outcome_desc']}",
         "- **نرخ پایه** = احتمال حمل همان شرکت در {0} روز پس از یک تاریخ تصادفی. lift بالای ۱ یعنی رویداد بیش از «اینکه این شرکت زیاد حمل دارد» خبر میدهد.".format(H),
         "- فقط تاریخ انتشار رویداد استفاده شده است. رویدادی که هنوز حملی بعد از آن ثبت نشده، در توزیع فاصله «سانسورشده» حساب میشود، نه حذف.", "",
         "## به تفکیک نوع رویداد (سطح شرکت)", "",
         "| نوع رویداد | رویداد | شرکت | پوشش داده حمل | قابل ارزیابی | نرخ حمل در افق | نرخ پایه | lift (بازه ۹۵٪) | q | فاصله: چارک اول / میانه / چارک سوم (روز) | نتیجه |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in sorted(rows, key=lambda r: (r["verdict"] != "leading", -(r["lift"] or 0))):
        ci = r["lift_ci"]
        L.append(f"| {r['event_type']} | {r['n_events']} | {r['n_entities']} | {_f(r['coverage'])} | {r['n_evaluable']} |"
                 f" {_f(r['hit_rate'])} | {_f(r['base_rate'])} | {_f(r['lift'])} ({_f(ci[0])} تا {_f(ci[1])}) | {_f(r['q'], 3)} |"
                 f" {_f(r['lead_p25'])} / {_f(r['lead_median'])} / {_f(r['lead_p75'])} | {VERDICT_FA[r['verdict']]} |")
    L += ["", f"قاعده نتیجه: «پیشرو» یعنی q ≤ {params['alpha']} و lift ≥ {params['min_lift']}؛ «داده کافی نیست» یعنی کمتر از {params['min_n']} رویداد قابل ارزیابی. "
          "پوشش پایین (کمتر از ۰٫۳) یعنی برای بیشتر شرکتهای این رویداد داده حمل نداریم و نتیجه قابل اتکا نیست.", ""]
    lead = [r for r in rows if r["verdict"] == "leading"]
    if lead:
        L += ["### پیشنهاد برای پیکربندی", "", "برای رویدادهای پیشرو، فاصله مشاهدهشده را با `propensity.tau_days` و افق نمایش مقایسه کنید:", ""]
        L += [f"- `{r['event_type']}`: میانه {_f(r['lead_median'])} روز، چارک سوم {_f(r['lead_p75'])} روز" for r in lead]
        L.append("")
    L += ["## سریهای ماهانه (سطح بازار)", ""]
    if agg.get("note") == "too_short":
        L.append(f"فقط {agg['n_months']} ماه داده هست؛ برای تحلیل ماهانه دستکم ۲۴ ماه لازم است.")
    else:
        L += [f"{agg['n_months']} ماه. همبستگی متقاطع پس از پیشسفیدسازی (AR(1))؛ «تأخیر» یعنی رویداد چند ماه جلوتر از حمل است. "
              "آزمون Granger میپرسد آیا شمار رویدادها، فراتر از گذشته خود حمل، حمل ماههای بعد را پیشبینی میکند.", "",
              "| نوع رویداد | تعداد | بهترین تأخیر (ماه) | همبستگی | آستانه معناداری | Granger F | p | q |", "|---|---|---|---|---|---|---|---|"]
        for r in agg["rows"]:
            if r.get("note"):
                L.append(f"| {r['event_type']} | {r['n']} | — | — | — | — | — | کمتر از ۵ رویداد |")
            else:
                L.append(f"| {r['event_type']} | {r['n']} | {_f(r['best_lag'])} | {_f(r['best_r'])} | ±{_f(r['band'])} |"
                         f" {_f(r['granger_F'])} | {_f(r['granger_p'], 3)} | {_f(r['granger_q'], 3)} |")
    L += ["", "جزئیات هر رویداد (حمل بعدی، فاصله، نرخ کنترل) در `leadtime_events.csv` است."]
    (out / "leadtime_report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    return out / "leadtime_report.md"
