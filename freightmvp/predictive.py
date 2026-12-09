"""Predictive (probable) demand: events on the intent-to-realisation ladder and entity propensity.

Ladder: 0 driver, 1 intent, 2 commitment, 3 execution, 4 realised.
Phase-1 propensity is rule-based: P = 1 - exp(-sum_i w_i * exp(-age_i / tau_ladder)).
Its output is always shown as a forecast, never as a request. Weights are starting values to be
replaced by a fitted model once enough outcomes are labelled.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re

from .adapters import CODAL_RULES
from .normalize import fold, kw

POLICY_RULES = [("ممنوعیت صادرات", "policy_export_ban", "export"), ("ممنوعیت صادراتی", "policy_export_ban", "export"),
                ("عوارض صادراتی", "policy_export_duty", "export"), ("ثبت سفارش", "policy_import_registration", "import"),
                ("تغییر تعرفه", "policy_tariff", "import"), ("افزایش تعرفه", "policy_tariff", "import"),
                ("کاهش تعرفه", "policy_tariff", "import"), ("حقوق ورودی", "policy_tariff", "import"), ("تامین ارز", "policy_fx", "import"), ("تأمین ارز", "policy_fx", "import"),
                ("رفع تعهد ارزی", "policy_fx_export", "export")]
HORIZON_FA = {0: "روز تا ماه (محرک)", 1: "۱۸۰ تا ۵۴۰ روز (نیت)", 2: "۹۰ تا ۳۶۵ روز (تعهد)",
              3: "۱۴ تا ۹۰ روز (اجرا)", 4: "جاری (تحقق)"}


def _event(item, et, ladder, direction, entity_key, entity_name, fields, extra=None) -> dict:
    v = lambda k: (fields.get(k) or {}).get("value")
    return {"event_type": et, "ladder": ladder, "direction": direction, "entity_key": entity_key,
            "entity_name": entity_name, "mode": v("mode"), "commodity": v("commodity"), "hs": v("hs_code"),
            "quantity_t": v("quantity_t"), "event_date": item.get("published_at"),
            "publish_date": item.get("published_at"), "url": item.get("url"),
            "intent_or_realized": "intent" if ladder <= 1 else "commitment" if ladder == 2 else "execution" if ladder == 3 else "realized",
            "detail": extra or {}}


def events_from_item(item: dict, fields: dict, tender: dict | None, src_id: str) -> list[dict]:
    out, kind = [], item.get("kind")
    text = fold(item.get("text", ""))
    issuer = (fields.get("issuer_name") or {}).get("value")
    ent_key = f"org:{issuer}" if issuer else f"src:{src_id}:{item.get('publisher') or ''}"
    if kind == "disclosure":
        meta = item.get("meta", {})
        sym = meta.get("symbol") or item.get("publisher")
        title = fold(item.get("title") or "")
        for pat, et in CODAL_RULES:
            if re.search(kw(fold(pat)), title):
                ladder = {"monthly_activity": 4, "capital_increase": 2, "material_contract": 2,
                          "commissioning": 2, "production_halt": 0, "export_news": 3}[et]
                direction = {"capital_increase": "import", "commissioning": "export", "export_news": "export"}.get(et, "both")
                out.append(_event(item, et, ladder, direction, f"codal:{sym}", meta.get("company") or sym, fields,
                                  {"title": item.get("title"), "excel_url": meta.get("excel_url")}))
                break
    elif kind == "tender" and tender:
        if tender.get("foreign_procurement"):
            out.append(_event(item, "foreign_procurement", 2, "import", ent_key, issuer, fields, {"title": item.get("title")}))
        if tender.get("epc"):
            out.append(_event(item, "epc_tender", 2, "import", ent_key, issuer, fields, {"title": item.get("title")}))
        if tender.get("export_sale"):
            out.append(_event(item, "export_sale_tender", 3, "export", ent_key, issuer, fields, {"title": item.get("title")}))
        if tender.get("freight"):
            out.append(_event(item, "freight_tender", 3, "both", ent_key, issuer, fields, {"title": item.get("title")}))
    elif kind == "exchange":
        meta = item.get("meta", {})
        hall = fold(meta.get("hall") or "") + " " + fold(meta.get("market") or "")
        if "صادرات" in hall or "export" in hall or "کیش" in hall:
            et = "ime_export_supply" if (meta.get("kind") or "").lower() == "supply" else "ime_export_trade"
            q = None
            try:
                q = float(str(meta.get("volume_t") or "").replace(",", ""))
            except ValueError:
                pass
            ev = _event(item, et, 3, "export", f"ime:{fold(meta.get('producer') or '')}", meta.get("producer"), fields,
                        {"delivery_place": meta.get("delivery_place"), "delivery_date": meta.get("delivery_date"),
                         "commodity_raw": meta.get("commodity")})
            ev["quantity_t"] = q
            out.append(ev)
    if kind in ("news", "disclosure"):  # policy events come from news and disclosures, not from ads
        for pat, et, direction in POLICY_RULES:
            if re.search(kw(fold(pat)), text):
                com = (fields.get("commodity") or {}).get("value")
                out.append(_event(item, et, 0, direction, f"commodity:{com}" if com else "market",
                                  com or "کل بازار", fields, {"pattern": pat}))
                break
    return out


def resolve_entity(key: str, name: str | None, orgs: list[dict]) -> tuple[str, str | None]:
    """Map source-specific keys (codal:SYMBOL, ime:producer, org:name) to one organisation key."""
    kind, _, val = key.partition(":")
    for o in orgs:
        if (kind == "codal" and val and val == (o.get("codal_symbol") or "")) or \
           (kind in ("ime", "org") and val and fold(val) == o.get("name_norm")):
            return ("org:" + (o.get("national_id") or o["name_norm"])), o["name"]
    return key, name


def compute_propensity(events: list, now: dt.date, cfg: dict, orgs: list | None = None) -> list[dict]:
    w, tau = cfg.get("event_weights", {}), cfg.get("tau_days", {})
    by: dict = {}
    for e in events:
        e = dict(e)
        e["entity_key"], e["entity_name"] = resolve_entity(e["entity_key"], e["entity_name"], orgs or [])
        if e["entity_key"] in ("market",) or e["entity_key"].startswith("commodity:"):
            continue
        d = e["event_date"] or e["publish_date"]
        if not d:
            continue
        age = (now - dt.date.fromisoformat(d[:10])).days
        if age < 0:
            age = 0
        contrib = w.get(e["event_type"], 0.3) * math.exp(-age / tau.get(str(e["ladder"]), 120))
        g = by.setdefault(e["entity_key"], {"name": e["entity_name"], "s": 0.0, "events": [], "dirs": {}})
        g["s"] += contrib
        g["events"].append((contrib, e))
        g["dirs"][e["direction"]] = g["dirs"].get(e["direction"], 0) + contrib
    out = []
    for k, g in by.items():
        top = sorted(g["events"], key=lambda x: -x[0])[:3]
        lead = top[0][1]
        out.append({"entity_key": k, "entity_name": g["name"] or k, "score": round(1 - math.exp(-max(g["s"], 0)), 3),
                    "n_events": len(g["events"]),
                    "top_events": json.dumps([{"type": e["event_type"], "date": e["event_date"], "url": e["url"],
                                               "contrib": round(c, 3)} for c, e in top], ensure_ascii=False),
                    "horizon": HORIZON_FA.get(lead["ladder"], ""), "direction": max(g["dirs"], key=g["dirs"].get)})
    return sorted(out, key=lambda x: -x["score"])
