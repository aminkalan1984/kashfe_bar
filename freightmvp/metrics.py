"""Measurement dashboard (spec §12).

Turns the feedback loop into the numbers the spec names, from the database only:

  Precision@20          share of real, current items in the top 20 of the day (after a call)
  discovery latency     median hours from publication to the first scored opportunity
  fake rate             FAKE items among the ones shown as verified (route = direct)
  calibration           Brier score and expected calibration error of P_valid
  conversion            WON divided by confirmed (VALID_*) opportunities
  coverage, classifier quality and extraction accuracy need labelled samples: they are read from
  the latest labeling run when it exists, otherwise reported as not measured.

  python -m freightmvp metrics [--date 2026-12-09] [--out out/metrics.md]
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .store import Store

VALID = ("VALID_CURRENT", "VALID_EXPIRED", "WON")


def _labels(store: Store) -> dict[str, str]:
    """Latest label per opportunity (one human decision wins over an older one)."""
    out = {}
    for r in store.db.execute("SELECT opp_id, label, MAX(id) AS last_id FROM feedback GROUP BY opp_id"):
        out[r["opp_id"]] = r["label"]
    return out


def precision_at_20(store: Store, day: dt.date, labels: dict) -> tuple[float | None, int]:
    start = f"{day} 00:00:00"
    end = f"{day + dt.timedelta(days=1)} 00:00:00"
    rows = store.db.execute("SELECT opp_id FROM opportunities WHERE created_at >= ? AND created_at < ?"
                            " ORDER BY score DESC LIMIT 20", (start, end)).fetchall()
    if not rows:
        return None, 0
    good = sum(1 for r in rows if labels.get(r["opp_id"]) in VALID)
    return good / len(rows), len(rows)


def fake_rate(store: Store, labels: dict) -> float | None:
    shown = [r["opp_id"] for r in store.db.execute("SELECT opp_id FROM opportunities WHERE route='direct'")]
    judged = [o for o in shown if labels.get(o)]
    if not judged:
        return None
    return sum(1 for o in judged if labels[o] == "FAKE") / len(judged)


def conversion(store: Store, labels: dict) -> float | None:
    confirmed = [o for o, l in labels.items() if l in VALID]
    if not confirmed:
        return None
    won = [o for o in confirmed if labels[o] == "WON"]
    return len(won) / len(confirmed)


def discovery_latency(store: Store) -> tuple[float | None, int]:
    lat = []
    for r in store.db.execute("SELECT o.opp_id, o.created_at, MIN(e.published_at) p FROM opportunities o"
                              " JOIN evidence e ON e.opp_id=o.opp_id WHERE e.published_at IS NOT NULL"
                              " GROUP BY o.opp_id"):
        try:
            pub = dt.datetime.fromisoformat(str(r["p"])[:19]).replace(tzinfo=dt.timezone.utc)
            cre = dt.datetime.fromisoformat(str(r["created_at"])[:19]).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        h = (cre - pub).total_seconds() / 3600.0
        if h >= 0:
            lat.append(h)
    if not lat:
        return None, 0
    lat.sort()
    mid = lat[len(lat) // 2] if len(lat) % 2 else (lat[len(lat) // 2 - 1] + lat[len(lat) // 2]) / 2
    return mid, len(lat)


def calibration(store: Store, labels: dict) -> tuple[float | None, float | None, int]:
    """Brier score and ECE over judged opportunities: is P_valid = 0.8 really 80%?"""
    pairs = [(r["p_valid"], 1.0 if labels.get(r["opp_id"]) in VALID else 0.0)
             for r in store.db.execute("SELECT opp_id, p_valid FROM opportunities WHERE p_valid IS NOT NULL")
             if r["opp_id"] in labels and labels[r["opp_id"]] != "UNREACHABLE"]
    if not pairs:
        return None, None, 0
    brier = sum((p - y) ** 2 for p, y in pairs) / len(pairs)
    bins: dict[int, list] = {}
    for p, y in pairs:
        bins.setdefault(min(9, int(p * 10)), []).append((p, y))
    ece = sum(len(v) / len(pairs) * abs(sum(p for p, _ in v) / len(v) - sum(y for _, y in v) / len(v))
              for v in bins.values())
    return brier, ece, len(pairs)


def _latest_eval(root: Path) -> dict | None:
    base = root / "labeling" / "eval"
    if not base.exists():
        return None
    runs = sorted([p for p in base.iterdir() if (p / "metrics.json").exists()], key=lambda p: p.name)
    if not runs:
        return None
    try:
        return json.loads((runs[-1] / "metrics.json").read_text(encoding="utf-8"))
    except ValueError:
        return None


def compute(store: Store, day: dt.date, root: Path | None = None) -> dict:
    labels = _labels(store)
    p20, n20 = precision_at_20(store, day, labels)
    lat, n_lat = discovery_latency(store)
    brier, ece, n_cal = calibration(store, labels)
    ev = _latest_eval(root) if root else None
    warnings = []
    if n20 < 20:
        warnings.append(f"Precision@20 با {n20} فرصت محاسبه شد؛ برچسب کم است")
    if n_lat:
        warnings.append("تأخیر کشف: فقط فرصت‌هایی که شاهد تاریخ انتشار دارند")
    if not n_cal:
        warnings.append("کالیبراسیون: هیچ فرصت برچسب‌خورده‌ای نیست")
    return {"date": day.isoformat(),
            "metrics": {"precision_at_20": p20, "precision_n": n20,
                        "discovery_latency_median_h": lat, "latency_n": n_lat,
                        "fake_rate_direct": fake_rate(store, labels),
                        "calibration_brier": brier, "calibration_ece": ece, "calibration_n": n_cal,
                        "conversion_rate": conversion(store, labels),
                        "labelled_opportunities": len(labels),
                        "classifier_macro_f1": (ev or {}).get("classes", {}).get("macro_f1"),
                        "extraction_key_f1": (ev or {}).get("key_micro", {}).get("f1")},
            "targets": {"precision_at_20": 0.70, "fake_rate_direct": 0.02, "calibration_ece": 0.05,
                        "classifier_macro_f1": 0.85, "extraction_key_f1": 0.85},
            "coverage": "needs a manual sample of setad freight tenders (spec §12)",
            "warnings": warnings}


def write(res: dict, out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    m, t = res["metrics"], res["targets"]
    L = [f"# شاخص‌های سنجش — {res['date']}", "",
         "| شاخص | مقدار | هدف | وضعیت |", "|---|---|---|---|"]
    rows = [("Precision@20", m["precision_at_20"], t["precision_at_20"], "بالاتر بهتر"),
            ("تأخیر کشف (میانه ساعت)", m["discovery_latency_median_h"], None, "کمتر بهتر"),
            ("نرخ جعل در مسیر مستقیم", m["fake_rate_direct"], t["fake_rate_direct"], "کمتر بهتر"),
            ("Brier کالیبراسیون", m["calibration_brier"], None, "کمتر بهتر"),
            ("ECE کالیبراسیون", m["calibration_ece"], t["calibration_ece"], "کمتر بهتر"),
            ("نرخ تبدیل به قرارداد", m["conversion_rate"], None, "بالاتر بهتر"),
            ("macro-F1 دسته‌بند", m["classifier_macro_f1"], t["classifier_macro_f1"], "بالاتر بهتر"),
            ("F1 فیلدهای کلیدی", m["extraction_key_f1"], t["extraction_key_f1"], "بالاتر بهتر")]
    for name, v, target, hint in rows:
        if v is None:
            shown, ok = "—", "بدون داده"
        else:
            shown = f"{v:.3f}" if isinstance(v, float) else str(v)
            ok = "—"
            if target is not None:
                better_high = "بالاتر" in hint
                ok = ("در هدف" if (v >= target if better_high else v <= target) else "خارج از هدف")
        L.append(f"| {name} | {shown} | {'—' if target is None else target} | {ok} |")
    L += ["", f"فرصت‌های برچسب‌خورده: {m['labelled_opportunities']} · فرصت روز: {m['precision_n']} · "
              f"تأخیر سنجیده‌شده: {m['latency_n']} · کالیبراسیون: {m['calibration_n']}", "",
          f"**پوشش:** {res['coverage']}", ""]
    for w in res["warnings"]:
        L.append(f"- {w}")
    out.write_text("\n".join(L) + "\n", encoding="utf-8")
    return out
