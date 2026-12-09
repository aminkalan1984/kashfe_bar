"""Scoring: Bayesian source reliability, log-odds validity, freshness, value, routing and explanations."""
from __future__ import annotations

import hashlib
import math

LN2 = math.log(2)


def logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def beta_mean(alpha0: float, beta0: float, pos: float, neg: float) -> float:
    """R = (alpha + verified) / (alpha + beta + total_reviewed)."""
    return (alpha0 + pos) / (alpha0 + beta0 + pos + neg)


def publisher_reliability(source_mean: float, pos: float, neg: float, strength: float = 10.0) -> float:
    """A publisher (channel or phone) starts at its source's reliability, then learns from its own labels."""
    return beta_mean(source_mean * strength, (1 - source_mean) * strength, pos, neg)


def p_valid(feat: dict, w: dict) -> tuple[float, list[tuple[str, float]]]:
    """logit(P) = w0 + w1*logit(R) + w2*V + w3*ln(1+N) + w4*Completeness + w5*Consistency - w6*RiskFlags."""
    parts = [
        ("عرض از مبدأ", w["w0"]),
        ("اعتبار منبع", w["w1"] * logit(feat["R_source"])),
        ("احراز هویت صاحب بار", w["w2"] * feat["V_issuer"]),
        ("شواهد مستقل", w["w3"] * math.log(1 + feat["N_independent"])),
        ("کامل بودن فیلدها", w["w4"] * feat["Completeness"]),
        ("منطقی بودن داده", w["w5"] * feat["Consistency"]),
        ("نشانههای خطر", -w["w6"] * feat["RiskFlags"]),
    ]
    return sigmoid(sum(v for _, v in parts)), parts


def freshness(mode: str | None, age_days: float, half_lives: dict, *, is_tender: bool = False,
              deadline_passed: bool = False, closed: bool = False) -> float:
    if deadline_passed or closed:
        return 0.0
    if is_tender:
        return 1.0
    hl = half_lives.get(mode or "default", half_lives.get("default", 3.0))
    return math.exp(-LN2 * max(age_days, 0.0) / hl)


def value_score(fields: dict, cfg: dict) -> float:
    """Value = volume_norm * route_margin * capability_fit, each in [0, 1]."""
    q = (fields.get("quantity_t") or {}).get("value")
    if q is None:
        cont = (fields.get("containers") or {}).get("value") or {}
        teu = (fields.get("teu") or {}).get("value")
        if cont.get("count"):
            q = cont["count"] * cfg.get("tons_per_container", 20)
        elif teu:
            q = teu * cfg.get("tons_per_container", 20)
    cap = cfg.get("volume_cap_tons", 1000)
    vol = cfg.get("unknown_volume", 0.5) if q is None else min(1.0, math.log1p(q) / math.log1p(cap))
    o = (fields.get("origin") or {}).get("country")
    d = (fields.get("destination") or {}).get("country")
    lane = f"{o or '*'}-{d or '*'}"
    margins = cfg.get("route_margin", {})
    margin = margins.get(lane, margins.get(f"{o or '*'}-*", margins.get(f"*-{d or '*'}", margins.get("default", 0.7))))
    mode = (fields.get("mode") or {}).get("value")
    fit = cfg.get("capability_fit", {}).get(mode or "unknown", cfg.get("capability_fit", {}).get("default", 1.0))
    return round(vol * margin * fit, 3)


def route_opportunity(opp_id: str, p: float, value: float, compliance: str, th: dict) -> str:
    if compliance == "blocked":
        return "blocked"
    if compliance == "needs_review":
        return "legal_review"
    if p >= th.get("direct", 0.8):
        return "direct"
    if p >= th.get("review_low", 0.4):
        return "human_review" if value >= th.get("review_min_value", 0.5) else "archive"
    bucket = int(hashlib.sha256(opp_id.encode()).hexdigest(), 16) % 100
    return "audit_sample" if bucket < th.get("random_sample_pct", 5) else "archive"


ROUTE_FA = {"direct": "نمایش مستقیم (تأییدشده)", "human_review": "صف بررسی انسانی",
            "legal_review": "صف بررسی حقوقی", "audit_sample": "نمونه تصادفی کنترل کیفیت",
            "archive": "بایگانی", "blocked": "مسدود (انطباق)"}


def explain(score: float, p: float, f: float, value: float, parts: list, feat: dict, checks: list,
            flags: list, compliance: str, deadline: str | None) -> str:
    top = sorted(parts[1:], key=lambda x: -abs(x[1]))[:3]
    s = [f"امتیاز {score:.2f} (احتمال اعتبار {p:.2f}، تازگی {f:.2f}، ارزش {value:.2f})"]
    s.append(f"{feat['N_independent']} شاهد مستقل")
    s += [c["detail"] for c in checks if c.get("score", 0) > 0]
    s.append("پرچم خطر: " + ("، ".join(flags) if flags else "ندارد"))
    if compliance != "clear":
        s.append(f"انطباق: {compliance}")
    if deadline:
        s.append(f"مهلت: {deadline}")
    s.append("بیشترین اثر: " + "، ".join(f"{n} ({v:+.2f})" for n, v in top))
    return " — ".join(s)
