"""Pipeline: ingest items -> evidence -> opportunities -> verification & scoring -> propensity; feedback loop."""
from __future__ import annotations

import datetime as dt
import hashlib
import json

from .classify import classify_post, classify_tender, is_international, location_countries, tender_types
from .dedup import UnionFind, origin_key, same_item, simhash64, text_hash
from .extract import extract, validate_fields
from .normalize import fold, normalize_text
from .predictive import compute_propensity, events_from_item
from .score import (beta_mean, explain, freshness, p_valid, publisher_reliability, route_opportunity,
                    value_score)
from .store import Store, utcnow
from .verify import completeness, consistency, issuer_checks, risk_flags, sanctions_screen, _tokens

TIER_RANK = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "EXT": 5}
LABELS = {"VALID_CURRENT", "VALID_EXPIRED", "BROKER", "FAKE", "UNREACHABLE", "WON"}
MODEL_VERSION = "rules-0.1"


def _date(s: str | None) -> dt.date | None:
    if not s:
        return None
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


class Pipeline:
    def __init__(self, cfg: dict, store: Store, gaz, llm=None):
        self.cfg, self.store, self.gaz = cfg, store, gaz
        self.db = store.db
        self.llm = llm
        if llm is None:
            on = bool(cfg.get("llm", {}).get("enabled"))
            override = store.get_meta("llm_enabled")   # the settings switch wins over config.yaml
            if override is not None:
                on = override == "1"
            if on:
                try:
                    from .llm import build_extractor
                    self.llm = build_extractor(cfg.get("llm") or {}, gaz, store.db_path.parent / "llm_cache.db")
                except ValueError:
                    self.llm = None    # no endpoint configured: keep the rule pipeline running
        self.model_version = MODEL_VERSION + (f"+{self.llm.model_id}" if self.llm else "")

    # ------------------------------------------------------------------ ingest
    def ingest(self, source_id: str, items: list[dict], snapshot_id: int | None = None) -> dict:
        src = self.store.source(source_id)
        if src is None:
            raise KeyError(f"unknown source {source_id}; run `init` after adding it to config")
        tier = src["tier"]
        stats = {"items": len(items), "new": 0, "duplicates": 0, "events": 0, "dropped_fields": 0}
        for it in items:
            ext_id = str(it.get("external_id"))
            if self.db.execute("SELECT 1 FROM evidence WHERE source_id=? AND external_id=?", (source_id, ext_id)).fetchone():
                stats["duplicates"] += 1
                continue
            norm, idx = normalize_text(it.get("text") or "")
            pub = _date(it.get("published_at"))
            fields, dropped = validate_fields(norm, idx, extract(norm, pub, self.gaz))
            stats["dropped_fields"] += len(dropped)
            kind = it.get("kind", "post")
            lclass, llm_log = None, []
            if self.llm is not None and kind in ("post", "tender"):
                fields, llm_log, lclass = self.llm.apply(norm, fields, pub, "hybrid")
                fields, _ = validate_fields(norm, idx, fields)
                stats["llm_added"] = stats.get("llm_added", 0) + sum(1 for x in llm_log if x["action"] == "added")
                dropped = dropped + [f"llm:{x['field']}:{x['action']}" for x in llm_log if x["action"] != "added"]
            phones = [p["value"] for p in fields.get("phones", [])]
            behaviour = self._behaviour(phones, pub)
            tender = None
            if kind == "tender":
                c = classify_tender(norm, fields)
                tender = c.get("tender")
            elif kind == "post":
                c = classify_post(norm, fields, behaviour)
                tender = tender_types(norm, fields)
                if lclass and c["confidence"] < self.llm.classify_below:
                    c = {"class": lclass, "confidence": c["confidence"], "reasons": dict(c["reasons"], llm=[lclass])}
            else:
                c = {"class": "SIGNAL", "confidence": 1.0, "reasons": {}}
            intl, why = is_international(norm, fields, location_countries(fields, self.gaz))
            ev = {"source_id": source_id, "tier": tier, "external_id": ext_id, "fields": fields,
                  "forwarded_from": it.get("forwarded_from"), "publisher": it.get("publisher")}
            seen = (it.get("published_at") or utcnow())[:19]
            for p in phones:
                self.store.touch_phone(p, seen)
            if it.get("publisher"):
                self.store.touch_publisher(it["publisher"], source_id)
            self.db.execute(
                "INSERT INTO evidence(source_id, tier, snapshot_id, external_id, kind, url, published_at, publisher,"
                " forwarded_from, raw_text, norm_text, fields_json, dropped_fields, klass, class_conf, class_reasons,"
                " tender_json, international, intl_reason, simhash, text_hash, origin_key, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (source_id, tier, snapshot_id, ext_id, kind, it.get("url"), it.get("published_at"), it.get("publisher"),
                 it.get("forwarded_from"), it.get("text"), norm, json.dumps(fields, ensure_ascii=False),
                 json.dumps(dropped, ensure_ascii=False), c["class"], c["confidence"],
                 json.dumps(c["reasons"], ensure_ascii=False), json.dumps(tender, ensure_ascii=False) if tender else None,
                 int(intl), why, str(simhash64(norm)), text_hash(norm), origin_key(ev), utcnow()))
            for e in events_from_item(dict(it, text=norm), fields, tender, source_id):
                key = f"{source_id}:{ext_id}:{e['event_type']}"
                cur = self.db.execute(
                    "INSERT OR IGNORE INTO events(source_id, snapshot_id, dedup_key, entity_key, entity_name, event_type,"
                    " ladder, direction, mode, commodity, hs, quantity_t, event_date, publish_date, intent_or_realized,"
                    " url, detail_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (source_id, snapshot_id, key, e["entity_key"], e["entity_name"], e["event_type"], e["ladder"],
                     e["direction"], e["mode"], e["commodity"], e["hs"], e["quantity_t"], e["event_date"],
                     e["publish_date"], e["intent_or_realized"], e["url"], json.dumps(e["detail"], ensure_ascii=False)))
                stats["events"] += cur.rowcount
            stats["new"] += 1
        self.db.commit()
        self.store.audit("pipeline", "ingest", {"source": source_id, "snapshot": snapshot_id, **stats})
        return stats

    def _behaviour(self, phones: list, pub: dt.date | None) -> dict:
        if not phones:
            return {}
        since = ((pub or dt.date.today()) - dt.timedelta(days=7)).isoformat()
        rows = self.db.execute("SELECT fields_json FROM evidence WHERE published_at >= ? AND fields_json LIKE ?",
                               (since, f'%"{phones[0]}"%')).fetchall()
        routes = set()
        for r in rows:
            f = json.loads(r["fields_json"])
            routes.add(((f.get("origin") or {}).get("value"), (f.get("destination") or {}).get("value")))
        return {"ads_7d": len(rows) + 1, "routes_7d": len(routes)}

    # ------------------------------------------------------------------ opportunities
    def _ev_dicts(self, where: str, args: tuple = ()) -> list[dict]:
        out = []
        for r in self.db.execute(f"SELECT * FROM evidence WHERE {where}", args):
            d = dict(r)
            d["fields"] = json.loads(d["fields_json"])
            d["simhash"] = int(d["simhash"])
            d["published"] = _date(d["published_at"])
            out.append(d)
        return out

    def build_opportunities(self) -> dict:
        dcfg = self.cfg.get("dedup", {})
        new = self._ev_dicts("opp_id IS NULL AND international=1 AND klass IN ('DEMAND_SHIPPER','DEMAND_BROKER')")
        if not new:
            return {"new_evidence": 0, "opportunities_created": 0, "merged": 0}
        window = (dt.date.today() - dt.timedelta(days=dcfg.get("window_days", 30))).isoformat()
        old = self._ev_dicts("opp_id IS NOT NULL AND (published_at IS NULL OR published_at >= ?) AND opp_id IN "
                             "(SELECT opp_id FROM opportunities WHERE status='open')", (window,))
        uf, pool = UnionFind(), old + new
        for e in pool:
            uf.find(e["evidence_id"])
        first_of: dict = {}
        for e in old:  # evidence already in one opportunity stays together
            if e["opp_id"] in first_of:
                uf.union(first_of[e["opp_id"]], e["evidence_id"])
            else:
                first_of[e["opp_id"]] = e["evidence_id"]
        pairs = [(a, b) for a in new for b in old]
        pairs += [(new[i], new[j]) for i in range(len(new)) for j in range(i + 1, len(new))]
        for a, b in pairs:
            verdict, sim = same_item(a, b, dcfg)
            if verdict == "merge":
                uf.union(a["evidence_id"], b["evidence_id"])
            elif verdict == "candidate":
                self.db.execute("INSERT INTO verifications(opp_id, check_type, result, detail, checked_at) VALUES(?,?,?,?,?)",
                                (b.get("opp_id"), "dedup_candidate", f"{sim:.2f}",
                                 f"evidence {a['evidence_id']} ~ {b['evidence_id']}", utcnow()))
        by_id = {e["evidence_id"]: e for e in pool}
        created = merged = 0
        for root, members in uf.groups().items():
            evs = [by_id[m] for m in members]
            opp_ids = {e["opp_id"] for e in evs if e.get("opp_id")}
            fresh = [e for e in evs if not e.get("opp_id")]
            if not fresh:
                continue
            if opp_ids:
                opp_id = sorted(opp_ids)[0]
                merged += len(fresh)
            else:
                first = min(evs, key=lambda e: e["evidence_id"])
                opp_id = "OPP-" + dt.date.today().strftime("%Y%m%d") + "-" + hashlib.sha256(
                    f"{first['source_id']}:{first['external_id']}".encode()).hexdigest()[:8]
                self.db.execute("INSERT OR IGNORE INTO opportunities(opp_id, created_at, status) VALUES(?,?,'open')",
                                (opp_id, utcnow()))
                created += 1
            for e in fresh:
                self.db.execute("UPDATE evidence SET opp_id=? WHERE evidence_id=?", (opp_id, e["evidence_id"]))
        self.db.commit()
        self.store.audit("pipeline", "build_opportunities", {"new": len(new), "created": created, "merged": merged})
        return {"new_evidence": len(new), "opportunities_created": created, "merged": merged}

    @staticmethod
    def merge_fields(evs: list[dict]) -> dict:
        """Each field from the best-tier, then most recent, evidence; provenance kept per field."""
        order = sorted(evs, key=lambda e: (TIER_RANK.get(e["tier"], 9), -(e["evidence_id"])))
        out: dict = {}
        for e in order:
            for k, v in e["fields"].items():
                if k not in out:
                    out[k] = {"value": v, "evidence_id": e["evidence_id"], "source_id": e["source_id"]}
        return out

    # ------------------------------------------------------------------ scoring
    def score(self, now: dt.date | None = None) -> dict:
        now = now or dt.date.today()
        sc, w = self.cfg["scoring"], self.cfg["scoring"]["weights"]
        vcfg = self.cfg.get("verification", {})
        sanc = [{"name": r["name"], "name_norm": r["name_norm"], "list_name": r["list_name"], "tokens": _tokens(r["name"])}
                for r in self.db.execute("SELECT * FROM sanctions")]
        first_seen = self.store.phone_first_seen()
        age_sys = self.store.system_age_days(now)
        n = 0
        for o in self.db.execute("SELECT * FROM opportunities WHERE status='open'").fetchall():
            evs = self._ev_dicts("opp_id=?", (o["opp_id"],))
            if not evs:
                continue
            merged = self.merge_fields(evs)
            fields = {k: v["value"] for k, v in merged.items()}
            best = min(evs, key=lambda e: TIER_RANK.get(e["tier"], 9))
            r_src = max(self._reliability(e) for e in evs)
            n_ind = len({e["origin_key"] for e in evs})
            official = any(e["tier"] == "A" and e["kind"] == "tender" and
                           ("setad_no" in e["fields"] or "tender_no" in e["fields"]) for e in evs)
            human_ok = self.db.execute("SELECT 1 FROM feedback WHERE opp_id=? AND label='VALID_CURRENT'", (o["opp_id"],)).fetchone()
            nid = (fields.get("national_id") or {}).get("value")
            issuer = (fields.get("issuer_name") or {}).get("value")
            org = self.store.org_lookup(nid, issuer)
            v_iss, checks, ctxf = issuer_checks(fields, best["tier"], org, official)
            if human_ok:
                v_iss = 1.0
                checks.append({"check": "human_verified", "result": "verified", "score": 1.0, "detail": "تأیید با تماس انسانی"})
            pubs = [e["published"] for e in evs if e["published"]]
            first_pub = min(pubs) if pubs else None
            comp = completeness(fields)
            cons, violated = consistency(fields, first_pub)
            text = "\n".join(e["norm_text"] for e in evs)
            flags = risk_flags(text, fields, {"phone_first_seen": first_seen, "now": now, "system_age_days": age_sys,
                                              "cfg": vcfg, **ctxf})
            dest_c = (fields.get("destination") or {}).get("country")
            names = [x for x in [issuer, (org or {}).get("name")] if x]
            compliance, hits = sanctions_screen(names, sanc, dest_c, vcfg)
            feat = {"R_source": r_src, "V_issuer": v_iss, "N_independent": n_ind, "Completeness": comp,
                    "Consistency": cons, "RiskFlags": len(flags)}
            p, parts = p_valid(feat, w)
            deadline = (fields.get("deadline") or {}).get("value")
            mode = (fields.get("mode") or {}).get("value")
            is_tender = any(e["kind"] == "tender" for e in evs)
            age = (now - first_pub).days if first_pub else 0
            f = freshness(mode, age, sc["half_life_days"], is_tender=is_tender,
                          deadline_passed=bool(deadline and dt.date.fromisoformat(deadline) < now))
            val = value_score(fields, self.cfg.get("value", {}))
            mult = self._regime_multiplier(mode, now)
            val = round(val * mult, 3)
            score = round(p * f * val, 4)
            route = route_opportunity(o["opp_id"], p, val, compliance, sc["routing"])
            expl = explain(score, p, f, val, parts, feat, checks, flags + violated, compliance, deadline)
            if route == "direct" and best["tier"] in set(sc["routing"].get("never_direct_tiers", [])) and not human_ok:
                route = "human_review"   # messenger-only evidence is never shown as verified without a call
                expl = f"فقط شواهد رده {best['tier']}: بدون تأیید تماس نمایش مستقیم ندارد — " + expl
            self.db.execute(
                "UPDATE opportunities SET updated_at=?, fields_json=?, n_evidence=?, n_independent=?, best_tier=?, r_source=?,"
                " v_issuer=?, completeness=?, consistency=?, risk_flags=?, compliance=?, compliance_hits=?, p_valid=?,"
                " freshness=?, value=?, score=?, route=?, explanation=?, model_version=?, weights_version=? WHERE opp_id=?",
                (utcnow(), json.dumps(merged, ensure_ascii=False), len(evs), n_ind, best["tier"], round(r_src, 4), v_iss,
                 comp, cons, json.dumps(flags + violated, ensure_ascii=False), compliance,
                 json.dumps(hits, ensure_ascii=False), round(p, 4), round(f, 4), val, score, route, expl,
                 self.model_version, sc.get("weights_version", "manual-1"), o["opp_id"]))
            self.db.execute("DELETE FROM verifications WHERE opp_id=? AND check_type!='dedup_candidate'", (o["opp_id"],))
            for c in checks:
                self.db.execute("INSERT INTO verifications(opp_id, check_type, result, detail, checked_at) VALUES(?,?,?,?,?)",
                                (o["opp_id"], c["check"], c["result"], c["detail"], utcnow()))
            n += 1
        self.db.commit()
        self.store.audit("pipeline", "score", {"opportunities": n, "model": self.model_version,
                                               "weights": sc.get("weights_version", "manual-1"), "date": now.isoformat()})
        return {"scored": n}

    def _reliability(self, e: dict) -> float:
        s = self.store.source(e["source_id"])
        src_mean = beta_mean(s["alpha0"], s["beta0"], s["pos"], s["neg"])
        if not e.get("publisher"):
            return src_mean
        p = self.db.execute("SELECT * FROM publishers WHERE publisher_key=?", (e["publisher"],)).fetchone()
        return publisher_reliability(src_mean, p["pos"], p["neg"]) if p else src_mean

    def _regime_multiplier(self, mode: str | None, now: dt.date) -> float:
        reg = current_regime(self.cfg.get("regimes", []), now)
        return float((reg or {}).get("value_multiplier", {}).get(mode or "unknown", 1.0))

    # ------------------------------------------------------------------ propensity
    def propensity(self, now: dt.date | None = None) -> int:
        now = now or dt.date.today()
        events = [dict(r) for r in self.db.execute("SELECT * FROM events")]
        orgs = [dict(r) for r in self.db.execute("SELECT * FROM organizations")]
        rows = compute_propensity(events, now, self.cfg.get("propensity", {}), orgs)
        self.db.execute("DELETE FROM propensity")
        for r in rows:
            self.db.execute("INSERT INTO propensity VALUES(?,?,?,?,?,?,?,?)",
                            (r["entity_key"], r["entity_name"], r["score"], r["n_events"], r["top_events"],
                             r["horizon"], r["direction"], utcnow()))
        self.db.commit()
        self.store.audit("pipeline", "propensity", {"entities": len(rows), "date": now.isoformat()})
        return len(rows)

    # ------------------------------------------------------------------ feedback loop
    def label(self, opp_id: str, label: str, reviewer: str, notes: str = "") -> None:
        label = label.upper()
        if label not in LABELS:
            raise ValueError(f"label must be one of {sorted(LABELS)}")
        if not self.db.execute("SELECT 1 FROM opportunities WHERE opp_id=?", (opp_id,)).fetchone():
            raise KeyError(opp_id)
        self.db.execute("INSERT INTO feedback(opp_id, label, reviewer, notes, created_at) VALUES(?,?,?,?,?)",
                        (opp_id, label, reviewer, notes, utcnow()))
        evs = self._ev_dicts("opp_id=?", (opp_id,))
        dpos = 1.0 if label in ("VALID_CURRENT", "VALID_EXPIRED", "WON") else 0.0
        dneg = 1.0 if label == "FAKE" else 0.0
        for sid in {e["source_id"] for e in evs}:
            self.db.execute("UPDATE sources SET pos=pos+?, neg=neg+? WHERE source_id=?", (dpos, dneg, sid))
        for pub in {e["publisher"] for e in evs if e.get("publisher")}:
            pneg = dneg + (0.5 if label == "BROKER" else 0.0)
            self.db.execute("UPDATE publishers SET pos=pos+?, neg=neg+?, brokers=brokers+? WHERE publisher_key=?",
                            (dpos, pneg, 1.0 if label == "BROKER" else 0.0, pub))
        status = {"VALID_EXPIRED": "closed_expired", "FAKE": "closed_fake", "WON": "closed_won"}.get(label, "open")
        self.db.execute("UPDATE opportunities SET status=? WHERE opp_id=?", (status, opp_id))
        if label == "BROKER":
            self.db.execute("UPDATE evidence SET klass='DEMAND_BROKER' WHERE opp_id=?", (opp_id,))
        self.db.commit()
        self.store.audit(reviewer, "label", {"opp_id": opp_id, "label": label, "notes": notes})

    def decay(self, factor: float) -> None:
        """Monthly forgetting: observed counts fade, priors stay."""
        for t in ("sources", "publishers"):
            self.db.execute(f"UPDATE {t} SET pos=pos*?, neg=neg*?", (factor, factor))
        self.db.commit()
        self.store.audit("system", "decay", {"factor": factor})


def current_regime(regimes: list, now: dt.date) -> dict | None:
    cur = None
    for r in regimes:
        start, end = _date(r.get("from")), _date(r.get("to"))
        if start and start <= now and (end is None or now <= end):
            if cur is None or start >= _date(cur["from"]):
                cur = r
    return cur
