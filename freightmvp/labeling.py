"""Gold-standard labeling and accuracy measurement for extraction and classification.

label-sample : stratified sample of documents -> batch folder with tasks.jsonl and a
               self-contained, offline label.html (blind by default: no system predictions shown)
label-eval   : re-runs the CURRENT rules on the gold documents -> per-field precision / recall / F1
               with bootstrap confidence intervals, class confusion matrix, acceptance check,
               error list and an evaluation history keyed by a fingerprint of the rules
label-agree  : inter-annotator agreement (Cohen's kappa, per-field agreement) and disagreements
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import random
import re
from pathlib import Path

from .classify import classify_post, classify_tender, is_international, location_countries
from .extract import INCOTERMS, extract, validate_fields
from .normalize import find_dates, fold, normalize_text
from .store import utcnow

TOOL_VERSION = "label-0.1"
CLASSES = ["DEMAND_SHIPPER", "DEMAND_BROKER", "SUPPLY_OR_OTHER"]
CLASS_FA = {"DEMAND_SHIPPER": "تقاضای صاحب بار", "DEMAND_BROKER": "آگهی واسطه یا فورواردر",
            "SUPPLY_OR_OTHER": "عرضه ظرفیت یا نامرتبط"}
MODES = ["sea", "road", "rail", "air", "multimodal"]
FIELDS = [
    {"key": "origin", "fa": "مبدأ", "type": "loc", "key_field": True, "hint": "شناسه فرهنگنامه؛ اگر نیست: other:نام"},
    {"key": "destination", "fa": "مقصد", "type": "loc", "key_field": True, "hint": "شناسه فرهنگنامه؛ اگر نیست: other:نام"},
    {"key": "commodity", "fa": "کالا", "type": "com", "key_field": True, "hint": "شناسه فرهنگنامه؛ اگر نیست: other:نام"},
    {"key": "quantity_t", "fa": "وزن (تن)", "type": "num", "key_field": True, "hint": "فقط اگر وزن در متن آمده؛ عدد به تن"},
    {"key": "containers", "fa": "کانتینر", "type": "cont", "hint": "مثل 2x40HC یا 5x20 یا 3x"},
    {"key": "mode", "fa": "روش حمل", "type": "enum", "options": MODES, "key_field": True},
    {"key": "incoterm", "fa": "اینکوترمز", "type": "enum", "options": INCOTERMS},
    {"key": "hs_code", "fa": "کد HS", "type": "str"},
    {"key": "issuer_name", "fa": "نام صاحب بار یا خریدار", "type": "fuzzy", "hint": "همانطور که در متن آمده"},
    {"key": "national_id", "fa": "شناسه ملی", "type": "str"},
    {"key": "phones", "fa": "تلفنها", "type": "set", "key_field": True, "hint": "با کاما جدا کنید"},
    {"key": "setad_no", "fa": "شماره ستاد", "type": "str"},
    {"key": "tender_no", "fa": "شماره مناقصه", "type": "str"},
    {"key": "deadline", "fa": "مهلت (پیشنهاد یا اعتبار)", "type": "date", "hint": "YYYY-MM-DD یا ۱۴۰۵/۰۹/۳۰"},
    {"key": "ready_date", "fa": "تاریخ آمادگی بار", "type": "date", "hint": "YYYY-MM-DD یا ۱۴۰۵/۰۹/۱۵"},
]
KEY_FIELDS = [f["key"] for f in FIELDS if f.get("key_field")]
FTYPE = {f["key"]: f["type"] for f in FIELDS}
ACCEPT = {"field_f1": 0.85, "macro_f1": 0.85, "shipper_recall": 0.90}
GUIDE = [
    "فقط چیزی را وارد کنید که در متن آمده است. حدس نزنید و از دانش بیرونی استفاده نکنید.",
    "«تقاضای صاحب بار»: کسی که بار دارد یا سازمانی که حمل لازم دارد، خودش درخواست داده است (شامل مناقصه و استعلام حمل).",
    "«آگهی واسطه»: بار واقعی به نظر میرسد ولی آگهیدهنده واسطه یا فورواردر است و صاحب بار مشخص نیست.",
    "«عرضه یا نامرتبط»: عرضه کامیون، کشتی یا خدمات حمل، تبلیغ، یا مطلب نامرتبط. مناقصه غیرحمل هم در این دسته است.",
    "«بینالمللی»: مبدأ یا مقصد خارج از ایران، ترانزیت، یا صادرات و واردات صریح.",
    "مکان و کالا را با شناسه فرهنگنامه وارد کنید (از فهرست پیشنهادی). اگر در فهرست نیست: other:نام.",
    "روش حمل را فقط وقتی وارد کنید که صریح گفته شده یا وسیله نقلیه آن را روشن میکند (کامیون یعنی جادهای، واگن یعنی ریلی). «کانتینر» بهتنهایی کافی نیست.",
    "اگر فقط تعداد کانتینر آمده، وزن را خالی بگذارید.",
    "سند ناخوانا، تکراری یا خالی را «غیرقابل استفاده» بزنید.",
]


# ------------------------------------------------------------------ prediction
def _date(s):
    try:
        return dt.date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


def flatten(fields: dict) -> dict:
    out = {}
    for f in FIELDS:
        k = f["key"]
        v = fields.get(k)
        if v is None:
            continue
        if k == "phones":
            out[k] = ", ".join(p["value"] for p in v)
            continue
        val = v["value"] if isinstance(v, dict) else v
        if k == "containers":
            val = f"{val.get('count')}x{val.get('size') or ''}"
        out[k] = val
    return out


def _spans(fields: dict) -> list:
    out = []
    for f in FIELDS:
        v = fields.get(f["key"])
        for item in (v if isinstance(v, list) else [v] if v else []):
            out.append({"key": f["key"], "s": item["span"][0], "e": item["span"][1]})
    return out


def predict(text: str, kind: str, published, gaz, extractor=None, mode: str = "rules") -> dict:
    """mode: 'rules' | 'hybrid' (rules win, LLM fills gaps) | 'llm' (LLM fields only)."""
    norm, idx = normalize_text(text or "")
    pub = _date(published)
    fields, _ = validate_fields(norm, idx, extract(norm, pub, gaz))
    lclass = None
    if extractor is not None and mode in ("hybrid", "llm"):
        fields, _, lclass = extractor.apply(norm, fields, pub, mode)
        fields, _ = validate_fields(norm, idx, fields)
    c = classify_tender(norm, fields) if kind == "tender" else classify_post(norm, fields)
    if lclass and kind != "tender" and (mode == "llm" or c["confidence"] < extractor.classify_below):
        c = dict(c, **{"class": lclass})
    intl, _ = is_international(norm, fields, location_countries(fields, gaz))
    return {"class": c["class"], "international": intl, "fields": flatten(fields), "spans": _spans(fields)}


def rules_fingerprint(gazetteer_path) -> str:
    h = hashlib.sha256()
    here = Path(__file__).parent
    for p in [here / "normalize.py", here / "extract.py", here / "classify.py", Path(gazetteer_path)]:
        h.update(p.read_bytes() if p.exists() else b"")
    return h.hexdigest()[:12]


# ------------------------------------------------------------------ sampling
def sample_batch(store, gaz, gazetteer_path, out_dir, n=500, kinds=("post", "tender"), seed=1,
                 uncertain_share=0.2, min_per_stratum=10, exclude=(), prefill=False, name=None) -> Path:
    q = ",".join("?" * len(kinds))
    rows = [dict(r) for r in store.db.execute(
        f"SELECT source_id, tier, kind, external_id, published_at, norm_text, klass, class_conf, text_hash"
        f" FROM evidence WHERE kind IN ({q}) ORDER BY evidence_id", tuple(kinds))]
    exclude, seen, pool = set(exclude), set(), []
    for r in rows:
        r["doc_id"] = f"{r['source_id']}:{r['external_id']}"
        if r["text_hash"] in seen or not (r["norm_text"] or "").strip():
            continue
        seen.add(r["text_hash"])          # re-posts of an excluded text stay excluded too
        if r["doc_id"] not in exclude:
            pool.append(r)
    rng = random.Random(seed)
    n = min(n, len(pool))
    unc = [r for r in pool if (r["class_conf"] if r["class_conf"] is not None else 1) < 0.7]
    picked = rng.sample(unc, min(len(unc), round(n * uncertain_share)))
    ids = {r["doc_id"] for r in picked}
    strata: dict = {}
    for r in pool:
        if r["doc_id"] not in ids:
            strata.setdefault((r["tier"], r["klass"]), []).append(r)
    m, total = n - len(picked), sum(len(v) for v in strata.values())
    alloc = {k: min(len(v), max(min(min_per_stratum, len(v)), round(m * len(v) / total))) for k, v in strata.items()} if total else {}
    while sum(alloc.values()) > m:
        alloc[max(alloc, key=alloc.get)] -= 1
    chosen = []
    for k, v in strata.items():
        chosen += rng.sample(v, alloc[k])
    used = ids | {r["doc_id"] for r in chosen}
    left = [r for v in strata.values() for r in v if r["doc_id"] not in used]
    if len(chosen) < m:
        chosen += rng.sample(left, min(len(left), m - len(chosen)))
    batch = picked + chosen
    rng.shuffle(batch)

    batch_id = name or f"batch-{dt.date.today().isoformat()}-s{seed}"
    out = Path(out_dir) / batch_id
    out.mkdir(parents=True, exist_ok=True)
    tasks = []
    for r in batch:
        t = {"doc_id": r["doc_id"], "source_id": r["source_id"], "tier": r["tier"], "kind": r["kind"],
             "published_at": r["published_at"], "text": r["norm_text"]}
        if prefill:
            t["pred"] = predict(r["norm_text"], r["kind"], r["published_at"], gaz)
        tasks.append(t)
    with open(out / "tasks.jsonl", "w", encoding="utf-8") as f:
        for t in tasks:
            f.write(json.dumps(t, ensure_ascii=False) + "\n")
    data = {"batch_id": batch_id, "blind": not prefill, "tool_version": TOOL_VERSION,
            "classes": [{"id": c, "fa": CLASS_FA[c]} for c in CLASSES],
            "fields": [{k: v for k, v in f.items() if k != "key_field"} for f in FIELDS],
            "locations": [{"id": e["id"], "label": " / ".join(map(str, e["names"]))} for e in gaz.locations],
            "commodities": [{"id": e["id"], "label": " / ".join(map(str, e["names"]))} for e in gaz.commodities],
            "guide": GUIDE, "tasks": tasks}
    js = json.dumps(data, ensure_ascii=False).replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    tpl = (Path(__file__).parent / "label_ui.html").read_text(encoding="utf-8")
    (out / "label.html").write_text(tpl.replace("__DATA__", js), encoding="utf-8")
    counts: dict = {}
    for r in batch:
        k = f"{r['tier']}|{r['klass']}"
        counts[k] = counts.get(k, 0) + 1
    manifest = {"batch_id": batch_id, "created_at": utcnow(), "n": len(batch), "pool": len(pool), "seed": seed,
                "kinds": list(kinds), "uncertain_picked": len(picked), "strata": counts, "prefill": prefill,
                "rules_fingerprint": rules_fingerprint(gazetteer_path), "tool_version": TOOL_VERSION}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    store.audit("labeling", "sample", {k: manifest[k] for k in ("batch_id", "n", "seed", "prefill")})
    return out


# ------------------------------------------------------------------ comparison
def nv(ftype: str, v):
    """Normalize a gold or predicted value for comparison. Empty -> None."""
    if v is None:
        return None
    s = normalize_text(str(v))[0].strip()
    if not s:
        return None
    if ftype == "num":
        try:
            return float(s.replace(",", ""))
        except ValueError:
            return None
    if ftype == "set":
        out = set()
        for p in re.split(r"[,;،/]+|\s+و\s+", s):   # separators between numbers; spaces inside a number are fine
            d = re.sub(r"\D", "", p)
            if not d:
                continue
            if d.startswith("0098"):
                d = "0" + d[4:]
            elif d.startswith("98") and len(d) == 12:
                d = "0" + d[2:]
            elif len(d) == 10 and d.startswith("9"):
                d = "0" + d
            out.add(d)
        return frozenset(out) or None
    if ftype == "date":
        m = re.search(r"\d{4}-\d{2}-\d{2}", s)
        if m:
            return m.group(0)
        d = find_dates(s)
        return d[0]["date"].isoformat() if d else s
    if ftype == "cont":
        m = re.search(r"(\d+)\s*[xX×*]\s*(\d{2})?\s*(HC)?", s, re.I)
        return f"{int(m.group(1))}x{m.group(2) or ''}{'HC' if m.group(3) else ''}" if m else s.upper()
    if ftype == "str":
        return re.sub(r"[\s\-/_.]", "", fold(s))
    return fold(s)


_STOP = {"شرکت", "سهامی", "خاص", "عام", "و", "co", "ltd", "company"}


def _tok(s: str) -> set:
    return {t for t in re.findall(r"\w+", s) if t not in _STOP and len(t) > 1}


def equal(ftype: str, a, b) -> bool:
    if ftype == "num":
        return abs(a - b) <= max(0.02 * abs(a), 1e-6)
    if ftype == "fuzzy":
        if a == b:
            return True
        ta, tb = _tok(a), _tok(b)
        return bool(ta and tb) and len(ta & tb) / len(ta | tb) >= 0.8
    return a == b


def _show(v) -> str:
    if v is None:
        return ""
    return ", ".join(sorted(v)) if isinstance(v, frozenset) else str(v)


def compare_doc(gold: dict, pred: dict) -> dict:
    res = {"doc_id": gold["doc_id"], "kind": gold.get("kind", "post"), "fields": {}, "errors": [],
           "class": (gold.get("class"), pred["class"]), "intl": (gold.get("international"), pred["international"])}
    gf, pf = gold.get("fields") or {}, pred["fields"]
    for f in FIELDS:
        k, t = f["key"], f["type"]
        g, p = nv(t, gf.get(k)), nv(t, pf.get(k))
        if t == "set":
            G, P = g or frozenset(), p or frozenset()
            tp, fp, fn = len(G & P), len(P - G), len(G - P)
        elif g is None and p is None:
            tp = fp = fn = 0
        elif g is None:
            tp, fp, fn = 0, 1, 0
        elif p is None:
            tp, fp, fn = 0, 0, 1
        elif equal(t, g, p):
            tp, fp, fn = 1, 0, 0
        else:
            tp, fp, fn = 0, 1, 1
        res["fields"][k] = (tp, fp, fn)
        if fp or fn:
            etype = "missing" if p is None else "spurious" if g is None else "wrong"
            res["errors"].append({"doc_id": gold["doc_id"], "field": k, "error": etype, "gold": _show(g),
                                  "pred": _show(p), "text": (gold.get("text") or "")[:240].replace("\n", " ")})
    snippet = (gold.get("text") or "")[:240].replace("\n", " ")
    if gold.get("class") and gold["class"] != pred["class"]:
        res["errors"].append({"doc_id": gold["doc_id"], "field": "class", "error": "wrong", "gold": gold["class"],
                              "pred": pred["class"], "text": snippet})
    if gold.get("international") is not None and bool(gold["international"]) != bool(pred["international"]):
        res["errors"].append({"doc_id": gold["doc_id"], "field": "international", "error": "wrong",
                              "gold": str(bool(gold["international"])), "pred": str(bool(pred["international"])), "text": snippet})
    return res


def _f1(c) -> float | None:
    d = 2 * c[0] + c[1] + c[2]
    return 2 * c[0] / d if d else None


def _prf(c) -> dict:
    tp, fp, fn = c
    return {"tp": tp, "fp": fp, "fn": fn, "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None, "f1": _f1(c), "support": tp + fn}


def _ci(vals: list) -> tuple:
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return (None, None)
    return (vals[int(0.025 * (len(vals) - 1))], vals[int(0.975 * (len(vals) - 1))])


def _boot_counts(items: list, n_boot: int, rng) -> tuple:
    n = len(items)
    if not n:
        return (None, None)
    vals = []
    for _ in range(n_boot):
        s = [0, 0, 0]
        for _ in range(n):
            c = items[rng.randrange(n)]
            s[0] += c[0]; s[1] += c[1]; s[2] += c[2]
        vals.append(_f1(s))
    return _ci(vals)


def class_metrics(pairs: list) -> dict:
    conf = {g: {p: 0 for p in CLASSES} for g in CLASSES}
    for g, p in pairs:
        if g in conf and p in conf[g]:
            conf[g][p] += 1
    labels = [c for c in CLASSES if any(c in pr for pr in pairs)]
    per = {}
    for c in labels:
        tp = conf[c][c]
        fp = sum(conf[g][c] for g in CLASSES if g != c)
        fn = sum(conf[c][p] for p in CLASSES if p != c)
        per[c] = _prf((tp, fp, fn))
    f1s = [per[c]["f1"] for c in labels if per[c]["f1"] is not None]
    return {"confusion": conf, "per_class": per, "macro_f1": sum(f1s) / len(f1s) if f1s else None,
            "accuracy": sum(conf[c][c] for c in CLASSES) / len(pairs) if pairs else None, "n": len(pairs)}


def load_gold(paths: list) -> list:
    labels, seen = [], set()
    for p in paths:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        for lab in d.get("labels", d if isinstance(d, list) else []):
            lab.setdefault("labeler", d.get("labeler") if isinstance(d, dict) else None)
            if lab["doc_id"] in seen:
                continue
            seen.add(lab["doc_id"])
            labels.append(lab)
    return labels


def assign_split(doc_id: str, holdout_share: float = 0.2, salt: str = "freight-gold-v1") -> str:
    """Deterministic: a document is always in the same split, whatever batch or file it comes from."""
    h = int(hashlib.sha256(f"{salt}|{doc_id}".encode("utf-8")).hexdigest()[:8], 16) % 10000
    return "holdout" if h < holdout_share * 10000 else "tune"


def split_summary(gold: list, holdout_share: float, salt: str) -> dict:
    out = {"tune": {"n": 0, "classes": {}}, "holdout": {"n": 0, "classes": {}}}
    for g in gold:
        if g.get("status", "done") != "done":
            continue
        s = out[assign_split(g["doc_id"], holdout_share, salt)]
        s["n"] += 1
        s["classes"][g.get("class")] = s["classes"].get(g.get("class"), 0) + 1
    return out


def evaluate(gold: list, gaz, n_boot: int = 1000, seed: int = 7, extractor=None, mode: str = "rules",
             split: str = "all", holdout_share: float = 0.2, salt: str = "freight-gold-v1") -> dict:
    if split != "all":
        gold = [g for g in gold if assign_split(g["doc_id"], holdout_share, salt) == split]
    docs = [g for g in gold if g.get("status", "done") == "done" and g.get("text")]
    per_doc = [compare_doc(g, predict(g["text"], g.get("kind", "post"), g.get("published_at"), gaz, extractor, mode))
               for g in docs]
    rng = random.Random(seed)
    fields = {}
    for f in FIELDS:
        k = f["key"]
        items = [d["fields"][k] for d in per_doc]
        tot = tuple(sum(c[i] for c in items) for i in range(3))
        m = _prf(tot)
        m["f1_ci"] = _boot_counts(items, n_boot, rng) if tot != (0, 0, 0) else (None, None)
        fields[k] = m
    key_items = [tuple(sum(d["fields"][k][i] for k in KEY_FIELDS) for i in range(3)) for d in per_doc]
    key_tot = tuple(sum(c[i] for c in key_items) for i in range(3))
    pairs = [d["class"] for d in per_doc if d["class"][0]]
    cm = class_metrics(pairs)
    boots = []
    for _ in range(n_boot if pairs else 0):
        boots.append(class_metrics([pairs[rng.randrange(len(pairs))] for _ in pairs])["macro_f1"])
    cm["macro_f1_ci"] = _ci(boots)
    ip = [(bool(g), bool(p)) for g, p in (d["intl"] for d in per_doc) if g is not None]
    intl = _prf((sum(g and p for g, p in ip), sum(p and not g for g, p in ip), sum(g and not p for g, p in ip)))
    intl["accuracy"] = sum(g == p for g, p in ip) / len(ip) if ip else None
    by_kind = {}
    for kind in sorted({d["kind"] for d in per_doc}):
        sub = [d for d in per_doc if d["kind"] == kind]
        c = tuple(sum(d["fields"][k][i] for d in sub for k in KEY_FIELDS) for i in range(3))
        cp = [d["class"] for d in sub if d["class"][0]]
        by_kind[kind] = {"n": len(sub), "key_micro_f1": _f1(c),
                         "class_accuracy": sum(g == p for g, p in cp) / len(cp) if cp else None}
    gaps: dict = {}
    for g in docs:
        for k in ("origin", "destination", "commodity"):
            v = str((g.get("fields") or {}).get(k) or "")
            if v.lower().startswith("other:"):
                key = f"{k}: {v[6:].strip()}"
                gaps[key] = gaps.get(key, 0) + 1
    shipper = cm["per_class"].get("DEMAND_SHIPPER", {})
    checks = {f"F1 {k} ≥ {ACCEPT['field_f1']}": fields[k]["f1"] is not None and fields[k]["f1"] >= ACCEPT["field_f1"]
              for k in KEY_FIELDS if fields[k]["support"] or fields[k]["fp"]}
    checks[f"macro-F1 دستهها ≥ {ACCEPT['macro_f1']}"] = (cm["macro_f1"] or 0) >= ACCEPT["macro_f1"]
    checks[f"recall تقاضای صاحب بار ≥ {ACCEPT['shipper_recall']}"] = (shipper.get("recall") or 0) >= ACCEPT["shipper_recall"]
    return {"n_docs": len(docs), "n_skipped": len(gold) - len(docs), "split": split, "extractor": mode,
            "llm_stats": dict(extractor.stats) if extractor is not None else None, "fields": fields,
            "key_micro": _prf(key_tot) | {"f1_ci": _boot_counts(key_items, n_boot, rng)}, "classes": cm,
            "international": intl, "by_kind": by_kind, "gazetteer_gaps": dict(sorted(gaps.items(), key=lambda x: -x[1])),
            "acceptance": checks, "errors": [e for d in per_doc for e in d["errors"]],
            "labelers": sorted({str(g.get("labeler")) for g in docs})}


# ------------------------------------------------------------------ agreement
def cohen_kappa(pairs: list) -> float | None:
    if not pairs:
        return None
    cats = sorted({x for p in pairs for x in p}, key=str)
    n = len(pairs)
    po = sum(a == b for a, b in pairs) / n
    pe = sum((sum(a == c for a, _ in pairs) / n) * (sum(b == c for _, b in pairs) / n) for c in cats)
    return 1.0 if pe == 1 else (po - pe) / (1 - pe)


def agreement(a: list, b: list) -> dict:
    A = {x["doc_id"]: x for x in a if x.get("status", "done") == "done"}
    B = {x["doc_id"]: x for x in b if x.get("status", "done") == "done"}
    common = [d for d in A if d in B]
    cls = [(A[d].get("class"), B[d].get("class")) for d in common if A[d].get("class") and B[d].get("class")]
    itl = [(A[d].get("international"), B[d].get("international")) for d in common
           if A[d].get("international") is not None and B[d].get("international") is not None]
    fields, dis = {}, []
    for f in FIELDS:
        k, t = f["key"], f["type"]
        agree = 0
        for d in common:
            ga, gb = nv(t, (A[d].get("fields") or {}).get(k)), nv(t, (B[d].get("fields") or {}).get(k))
            same = (ga is None and gb is None) or (ga is not None and gb is not None and
                                                   (ga == gb if t == "set" else equal(t, ga, gb)))
            agree += same
            if not same:
                dis.append({"doc_id": d, "item": k, "a": _show(ga), "b": _show(gb)})
        fields[k] = agree / len(common) if common else None
    for d in common:
        if A[d].get("class") != B[d].get("class"):
            dis.append({"doc_id": d, "item": "class", "a": A[d].get("class"), "b": B[d].get("class")})
    return {"n_common": len(common), "class_kappa": cohen_kappa(cls),
            "class_agreement": sum(x == y for x, y in cls) / len(cls) if cls else None,
            "intl_kappa": cohen_kappa(itl), "fields": fields, "disagreements": dis}


# ------------------------------------------------------------------ reports
def _p(x) -> str:
    return "—" if x is None else f"{x:.2f}"


def _ci_s(ci) -> str:
    return "—" if not ci or ci[0] is None else f"{ci[0]:.2f} تا {ci[1]:.2f}"


def write_eval(res: dict, out_dir, fingerprint: str, gold_files: list, history: Path | None,
               show_errors: bool = True) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    errs = res.pop("errors")
    if show_errors:
        with open(out / "errors.csv", "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["doc_id", "field", "error", "gold", "pred", "text"])
            w.writeheader()
            w.writerows(errs)
    holdout_runs = 0
    if history and history.exists():
        with open(history, encoding="utf-8-sig") as f:
            holdout_runs = sum(1 for r in csv.DictReader(f) if r.get("split") == "holdout")
    res["holdout_runs_before"] = holdout_runs
    res["error_count"] = len(errs)
    res["rules_fingerprint"] = fingerprint
    res["evaluated_at"] = utcnow()
    (out / "metrics.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=list), encoding="utf-8")
    L = ["# گزارش سنجش دقت استخراج و دستهبندی", "",
         f"- زمان: {res['evaluated_at']} · نسخه قواعد: `{fingerprint}` · برچسبگذاران: {', '.join(res['labelers'])}",
         f"- اسناد سنجیده: {res['n_docs']} (غیرقابل استفاده: {res['n_skipped']}) · بخش: **{ {'tune': 'اصلاح (tune)', 'holdout': 'آزمون نهایی (holdout)', 'all': 'همه'}[res['split']] }** · استخراج: **{res['extractor']}**",
         "- پیشبینیها با **کد فعلی** دوباره ساخته شدهاند. بازهها اطمینان ۹۵٪ با بوتاسترپ روی اسناد هستند.",
         "- رفتار شماره تماس (تعداد آگهی یک شماره) در سنجش در دسترس نیست؛ دقت تشخیص واسطه در سامانه واقعی میتواند کمی بهتر باشد.", ""]
    if res["split"] == "holdout":
        L += [f"> این آزمون نهایی است و تا امروز {res['holdout_runs_before']} بار پیش از این اجرا شده. هر بار نگاه کردن ارزش آن را کم میکند؛ "
              "فقط پیش از تصمیمهای مهم (مثلاً تغییر نسخه قواعد در تولید) اجرا کنید." +
              ("" if show_errors else " فهرست خطاهای تکبهتک عمداً نوشته نشده تا قواعد با این اسناد اصلاح نشوند."), ""]
    if res.get("llm_stats"):
        st = res["llm_stats"]
        L += [f"- مدل زبانی: فراخوانی {st['calls']} · از حافظه {st['cache_hits']} · خطا {st['failures']} · فیلد افزوده {st['added']} · "
              f"فیلد ردشده با قانون ضدتوهم {st['dropped']} · اختلاف با قواعد {st['conflicts']}", ""]
    if res["n_docs"] < 100:
        L += ["> نمونه کمتر از ۱۰۰ سند است؛ بازهها پهناند و نتیجه را قطعی ندانید.", ""]
    L += ["## معیارهای پذیرش", "", "| معیار | نتیجه |", "|---|---|"]
    L += [f"| {k} | {'قبول' if v else 'رد'} |" for k, v in res["acceptance"].items()]
    km = res["key_micro"]
    L += ["", f"F1 کلی فیلدهای کلیدی ({', '.join(KEY_FIELDS)}): **{_p(km['f1'])}** (بازه {_ci_s(km['f1_ci'])})", "",
          "## فیلدها", "", "| فیلد | دقت | بازیابی | F1 | بازه F1 | درست | اضافی | جاافتاده | تعداد در برچسب |",
          "|---|---|---|---|---|---|---|---|---|"]
    for f in FIELDS:
        m = res["fields"][f["key"]]
        star = " ★" if f["key"] in KEY_FIELDS else ""
        L.append(f"| {f['fa']}{star} | {_p(m['precision'])} | {_p(m['recall'])} | {_p(m['f1'])} | {_ci_s(m['f1_ci'])} |"
                 f" {m['tp']} | {m['fp']} | {m['fn']} | {m['support']} |")
    L += ["", "★ فیلد کلیدی. «اضافی» یعنی سامانه مقداری داده که برچسب ندارد یا متفاوت است؛ «جاافتاده» یعنی برچسب مقدار دارد و سامانه نداده یا متفاوت داده (مقدار غلط در هر دو شمرده میشود).", "",
          "## دستهبندی", "", f"macro-F1: **{_p(res['classes']['macro_f1'])}** (بازه {_ci_s(res['classes']['macro_f1_ci'])}) · دقت کلی: {_p(res['classes']['accuracy'])} · تعداد: {res['classes']['n']}", "",
          "| دسته | دقت | بازیابی | F1 | تعداد |", "|---|---|---|---|---|"]
    for c, m in res["classes"]["per_class"].items():
        L.append(f"| {CLASS_FA[c]} | {_p(m['precision'])} | {_p(m['recall'])} | {_p(m['f1'])} | {m['support']} |")
    L += ["", "ماتریس درهمریختگی (سطر = برچسب، ستون = پیشبینی):", "", "| برچسب \\ پیشبینی | " + " | ".join(CLASS_FA[c] for c in CLASSES) + " |",
          "|---|" + "---|" * len(CLASSES)]
    for g in CLASSES:
        L.append(f"| {CLASS_FA[g]} | " + " | ".join(str(res["classes"]["confusion"][g][p]) for p in CLASSES) + " |")
    it = res["international"]
    L += ["", "## تشخیص بینالمللی", "", f"دقت کلی {_p(it['accuracy'])} · دقت {_p(it['precision'])} · بازیابی {_p(it['recall'])}", "",
          "## به تفکیک نوع سند", "", "| نوع | تعداد | F1 فیلدهای کلیدی | دقت دستهبندی |", "|---|---|---|---|"]
    L += [f"| {k} | {v['n']} | {_p(v['key_micro_f1'])} | {_p(v['class_accuracy'])} |" for k, v in res["by_kind"].items()]
    if res["gazetteer_gaps"]:
        L += ["", "## شکافهای فرهنگنامه (مقادیر other:)", "", "| مقدار | تعداد |", "|---|---|"]
        L += [f"| {k} | {v} |" for k, v in list(res["gazetteer_gaps"].items())[:30]]
    L += ["", (f"فهرست کامل {len(errs)} خطا در `errors.csv` است. هر خطا شناسه سند، فیلد، نوع خطا، مقدار برچسب و پیشبینی را دارد."
               if show_errors else f"{len(errs)} خطا (فهرست نوشته نشد).")]
    (out / "eval_report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    if history:
        history.parent.mkdir(parents=True, exist_ok=True)
        new = not history.exists()
        with open(history, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["evaluated_at", "rules_fingerprint", "split", "extractor", "n_docs", "key_micro_f1",
                            "macro_f1_class", "shipper_recall", "intl_accuracy", "gold_files"])
            w.writerow([res["evaluated_at"], fingerprint, res["split"], res["extractor"], res["n_docs"], _p(km["f1"]),
                        _p(res["classes"]["macro_f1"]),
                        _p(res["classes"]["per_class"].get("DEMAND_SHIPPER", {}).get("recall")),
                        _p(it["accuracy"]), ";".join(Path(g).name for g in gold_files)])
    return out / "eval_report.md"


def write_agreement(res: dict, out_dir) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "disagreements.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["doc_id", "item", "a", "b"])
        w.writeheader()
        w.writerows(res["disagreements"])
    L = ["# توافق دو برچسبگذار", "", f"اسناد مشترک: {res['n_common']}", "",
         f"- کاپای کوهن برای دسته: **{_p(res['class_kappa'])}** (توافق خام {_p(res['class_agreement'])})",
         f"- کاپای کوهن برای بینالمللی بودن: {_p(res['intl_kappa'])}", "",
         "کاپای بالای ۰٫۸ خوب است. زیر ۰٫۶ یعنی راهنمای برچسبگذاری مبهم است و پیش از ادامه باید روشن شود.", "",
         "| فیلد | نسبت توافق |", "|---|---|"]
    L += [f"| {f['fa']} | {_p(res['fields'][f['key']])} |" for f in FIELDS]
    L += ["", f"{len(res['disagreements'])} اختلاف در `disagreements.csv`؛ هر اختلاف را با هم بررسی و برچسب نهایی را توافقی تعیین کنید."]
    (out / "agreement_report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    return out / "agreement_report.md"
