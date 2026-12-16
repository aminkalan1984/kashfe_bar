"""Tests for the phase-1 MVP. Run:  python -m pytest -q   (from the freight_mvp folder)"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import random
import shutil
from pathlib import Path

import yaml

from freightmvp.classify import classify_post, classify_tender, is_international
from freightmvp.dedup import field_similarity, hamming, simhash64
from freightmvp.extract import Gazetteer, extract, merge_external_fields, validate_fields
from freightmvp.normalize import find_dates, jalali_to_gregorian, normalize_text, raw_span
from freightmvp.score import beta_mean, freshness, logit, p_valid
from freightmvp.store import Store
from freightmvp.fetch import Fetcher, RateLimited
from freightmvp.adapters import parse_table_rows
from freightmvp import codal_monthly, labeling, leadtime, llm, review
from freightmvp.telegram import (TgRunner, tg_connect, tg_g2j, tg_import_channels, tg_make_classifier, tg_parse_link,
                                 tg_parse_preview, tg_read_channel_file, tg_save_settings, tg_settings, tg_count)
from freightmvp.tg_export import export_excel
from freightmvp.app import FreightApp
from freightmvp.pipeline import Pipeline
from freightmvp.verify import consistency

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
W = {"w0": -1.0, "w1": 1.0, "w2": 2.0, "w3": 0.8, "w4": 1.0, "w5": 1.0, "w6": 1.5}


def gaz():
    return Gazetteer(ROOT / "data" / "gazetteer.yaml")


def test_normalize_and_spans():
    raw = "حمل ۵۰۰ تن  پلي‌اتیلن\u200f از بندرعباس"
    norm, idx = normalize_text(raw)
    assert "500" in norm and "پلی" in norm and "\u200f" not in norm
    s = norm.index("بندرعباس")
    a, b = raw_span(idx, s, s + len("بندرعباس"))
    assert raw[a:b] == "بندرعباس"


def test_jalali():
    assert jalali_to_gregorian(1405, 9, 17) == dt.date(2026, 12, 8)
    assert jalali_to_gregorian(1404, 1, 1) == dt.date(2025, 3, 21)
    assert jalali_to_gregorian(1403, 12, 30) == dt.date(2025, 3, 20)  # leap year
    d = find_dates("مهلت ارسال پیشنهاد 1405/09/30", dt.date(2026, 12, 8))
    assert d[0]["date"] == dt.date(2026, 12, 21)


def test_extract_demand_ad():
    raw = ("نیازمند حمل ۵۰۰ تن گرانول پلی اتیلن از بندرعباس به مرسین، حمل دریایی FOB. کد تعرفه ۳۹۰۱۲۰ "
           "شرکت پتروپارس نوین (سهامی خاص) شناسه ملی ۱۴۰۰۵۶۷۸۹۱۲ تماس ۰۹۱۲۳۴۵۶۷۸۹")
    norm, idx = normalize_text(raw)
    f, dropped = validate_fields(norm, idx, extract(norm, dt.date(2026, 12, 8), gaz()))
    assert not dropped
    assert f["origin"]["value"] == "bandar_abbas" and f["destination"]["value"] == "mersin"
    assert f["quantity_t"]["value"] == 500 and f["mode"]["value"] == "sea" and f["incoterm"]["value"] == "FOB"
    assert f["commodity"]["value"] == "polyethylene" and f["hs_code"]["value"] == "390120"
    assert f["national_id"]["value"] == "14005678912" and f["phones"][0]["value"] == "09123456789"
    assert f["issuer_name"]["text"].endswith("(سهامی خاص)")
    for k, v in f.items():  # every field points to real text
        for item in (v if isinstance(v, list) else [v]):
            a, b = item["raw_span"]
            assert raw[a:b]


def test_anti_hallucination():
    norm, _ = normalize_text("حمل ۲۰ تن سیمان از تهران به کابل")
    merged, log = merge_external_fields(norm, {}, {"weight": {"value": "700", "span": [0, 5]},
                                                   "commodity_raw": {"value": "سیمان", "span": [norm.index("سیمان"), norm.index("سیمان") + 5]}})
    assert "weight" not in merged and log[0]["action"] == "dropped_no_span"
    assert merged["commodity_raw"]["method"] == "external"


def test_classify():
    g = gaz()
    for text, want in [("کامیون یخچالی آماده بارگیری از تهران به اربیل، پذیرش بار", "SUPPLY_OR_OTHER"),
                       ("نیازمند حمل ۵۰۰ تن پلی اتیلن از بندرعباس به مرسین", "DEMAND_SHIPPER")]:
        n, _ = normalize_text(text)
        assert classify_post(n, extract(n, None, g))["class"] == want
    # Load-board layout: route plus wanted fleet, no demand verb. 'صاحب بار' only labels the shipper.
    n, _ = normalize_text("بارگیری: 1404/05/13 | از: مشهد(خراسان رضوی) | به: بندرعباس(هرمزگان) |\n"
                          "ناوگان: تریلی (کفی 12.20) | بار: ندارد | 👤 صاحب بار: جواد")
    assert classify_post(n, extract(n, None, g))["class"] == "DEMAND_SHIPPER"
    # Driver chatter that only mentions a shipper is not demand.
    n, _ = normalize_text("وقتی تره بار برا تهران زدی و صاحب بار میگه زود بیا")
    assert classify_post(n, extract(n, None, g))["class"] == "SUPPLY_OR_OTHER"

    # A fleet catalogue lists the truck types a board accepts. 'ترانزیت چادری' or 'کانتینر بر'
    # in that list must not make a domestic route look international.
    n, _ = normalize_text("از: مشهد(خراسان رضوی)\nبه: بندرعباس(هرمزگان)\n"
                          "ناوگان: تریلی (کفی 12.20 , ترانزیت چادری 12.20 , تیغه کانتینر بر , خودرو بر)\n"
                          " , تک (مسقف , کفی)\n\nبار: ندارد | تناژ: 25")
    f = extract(n, None, g)
    assert is_international(n, f)[0] is False
    n, _ = normalize_text("ترانزیت محموله از بندرعباس به مقصد گمرک بازرگان")
    assert is_international(n, extract(n, None, g))[0] is True

    # A container alone is not international evidence: it needs a port, border, customs or foreign place.
    n, _ = normalize_text("از: دلیجان(مرکزی)\nبه: سلفچگان(قم)\nبار: کانتینر سایز 40 فوت خالی | تناژ: 0")
    assert is_international(n, extract(n, None, g))[0] is False
    n, _ = normalize_text("از: تهران به بندرعباس | بار: کانتینر 40 فوت")
    assert is_international(n, extract(n, None, g))[0] is True
    n, _ = normalize_text("از: تهران به مرسین | بار: کانتینر 40 فوت")
    assert is_international(n, extract(n, None, g))[0] is True

    # A border-crossing town counts as international evidence through location_countries().
    from freightmvp.classify import location_countries
    for text in ("آذرشهر  دوغارون  ناوگان: ترانزیت  1 دستگاه  تناژ:12تن",
                 "تهران ← بازرگان بارگیر: وانت نوع وانت: نیسان"):
        n, _ = normalize_text(text)
        f = extract(n, None, g)
        assert is_international(n, f, None)[0] is False
        assert location_countries(f, g) == {"IR", "AF"} or location_countries(f, g) == {"IR", "TR"}
        assert is_international(n, f, location_countries(f, g))[0] is True
    # The Telegram classifier passes the location countries too.
    n, _ = normalize_text("تهران ← بازرگان بارگیر: وانت")
    assert json.loads(tg_make_classifier(g)(n, None)["fields"])["international"] is True
    # An Iranian province name with a country name inside it stays domestic.
    n, _ = normalize_text("از مبدا: استان آذربایجان شرقی - بستان آباد به مقصد: استان آذربایجان شرقی - تبریز")
    f = extract(n, None, g)
    assert "c_azerbaijan" not in [x["value"] for x in f["locations"]]
    assert is_international(n, f, location_countries(f, g))[0] is False

    n, _ = normalize_text("مناقصه عمومی حمل دریایی کانتینری اوره")
    assert classify_tender(n, {})["class"] == "DEMAND_SHIPPER"
    n, _ = normalize_text("مناقصه خرید ۴ دستگاه سوییچ original مدل Switch-Cisco-C9200L")
    c = classify_tender(n, {})
    assert c["class"] == "SUPPLY_OR_OTHER" and c["tender"]["foreign_procurement"]


def test_dedup():
    a = "نیازمند حمل ۵۰۰ تن پلی اتیلن از بندرعباس به مرسین تماس ۰۹۱۲۳۴۵۶۷۸۹ فوری"
    b = "نیازمند حمل ۵۰۰ تن پلی اتیلن از بندرعباس به مرسین تماس ۰۹۱۲۳۴۵۶۷۸۹ فوری!!"
    assert hamming(simhash64(a), simhash64(b)) <= 3
    g = gaz()
    fa = extract(normalize_text(a)[0], None, g)
    fb = extract(normalize_text("بار ۴۸۰ تن پلی اتیلن بندرعباس به مرسین ۰۹۱۲۳۴۵۶۷۸۹")[0], None, g)
    assert field_similarity(fa, fb, dt.date(2026, 12, 7), dt.date(2026, 12, 8)) == 1.0


def test_scoring_matches_design_examples():
    r_a = beta_mean(2, 8, 15, 25)
    assert abs(r_a - 0.34) < 1e-9
    p, _ = p_valid({"R_source": r_a, "V_issuer": 0.4, "N_independent": 1, "Completeness": 0.7,
                    "Consistency": 0.9, "RiskFlags": 1}, W)
    f = freshness("road", 1, {"road": 2.5})
    assert abs(p - 0.448) < 0.001 and abs(f - 0.758) < 0.001 and abs(p * f * 0.9 - 0.306) < 0.001
    r_b = beta_mean(9, 1, 50, 2)
    p, _ = p_valid({"R_source": r_b, "V_issuer": 1.0, "N_independent": 1, "Completeness": 0.9,
                    "Consistency": 1.0, "RiskFlags": 0}, W)
    assert abs(p - 0.998) < 0.001 and abs(p * 1.0 * 0.7 - 0.699) < 0.001
    assert abs(logit(0.5)) < 1e-9 and freshness("sea", 0, {}, deadline_passed=True) == 0.0


def test_consistency_rules():
    f = {"mode": {"value": "air"}, "quantity_t": {"value": 500}}
    c, why = consistency(f, None)
    assert c == 0.0 and why


def test_audit_chain_detects_tampering(tmp_path):
    s = Store(tmp_path / "t.db", tmp_path / "raw")
    s.audit("x", "a", {"k": 1})
    s.audit("x", "b", {"k": 2})
    assert s.verify_audit()[0]
    s.db.execute("UPDATE audit_log SET action='changed' WHERE entry_id=2")
    s.db.commit()
    ok, _, bad = s.verify_audit()
    assert not ok and bad == 2


def test_end_to_end(tmp_path):
    from freightmvp import cli
    work = tmp_path / "w"
    (work / "data").mkdir(parents=True)
    shutil.copyfile(ROOT / "data" / "gazetteer.yaml", work / "data" / "gazetteer.yaml")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    (work / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    run = lambda *a: cli.main(["--config", str(work / "config.yaml"), *a])
    run("init")
    run("load-orgs", "--file", str(FIX / "orgs.csv"))
    run("load-sanctions", "--list", "ofac", "--file", str(FIX / "sdn_sample.csv"))
    run("import", "--source", "tg_channels", "--file", str(FIX / "telegram_export.json"))
    run("import", "--source", "company_tenders", "--file", str(FIX / "tender_freight.txt"), "--published-at", "2026-12-06")
    run("import", "--source", "ime", "--file", str(FIX / "ime_export.csv"))
    run("import", "--source", "news", "--file", str(FIX / "news.csv"))
    shutil.copyfile(FIX / "codal_search.json", work / "codal.json")
    run("import", "--source", "codal", "--file", str(work / "codal.json"))
    run("process", "--date", "2026-12-08")
    run("report", "--date", "2026-12-08")
    s = Store(work / "data" / "freight.db", work / "data" / "raw")
    opps = {r["opp_id"]: dict(r) for r in s.db.execute("SELECT * FROM opportunities")}
    assert len(opps) == 3          # PE ad (2 evidence merged), broker-like ad, freight tender
    pe = [o for o in opps.values() if o["n_evidence"] == 2][0]
    assert pe["n_independent"] == 1 and pe["v_issuer"] >= 0.8
    tender = [o for o in opps.values() if o["best_tier"] == "A"][0]
    assert tender["v_issuer"] == 1.0 and tender["route"] == "direct"
    risky = [o for o in opps.values() if "پیش" in (o["risk_flags"] or "")][0]
    assert risky["p_valid"] < 0.4
    assert s.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] >= 8
    assert not s.db.execute("SELECT 1 FROM events WHERE source_id='tg_channels' AND ladder=0").fetchone()
    merged = s.db.execute("SELECT n_events FROM propensity WHERE entity_name='پتروشیمی نمونه'").fetchall()
    assert len(merged) == 1 and merged[0]["n_events"] == 3   # Codal + IME events of one company
    assert s.verify_audit()[0]
    assert (work / "out" / "report.html").exists()
    assert pe["route"] == "human_review" and "رده D" in pe["explanation"]   # strict messenger rule
    run("label", pe["opp_id"], "VALID_CURRENT", "--reviewer", "test")
    src = s.db.execute("SELECT pos FROM sources WHERE source_id='tg_channels'").fetchone()
    assert src["pos"] == 1.0
    run("process", "--date", "2026-12-08")
    assert s.db.execute("SELECT route FROM opportunities WHERE opp_id=?", (pe["opp_id"],)).fetchone()["route"] == "direct"


class _Resp:
    def __init__(self, status, body=b"", headers=None):
        self.status_code, self.content, self.headers = status, body, headers or {}
        self.text = body.decode("utf-8", "replace")


class _FakeSession:
    """Scripted responses: robots.txt is open, then the given sequence for the page."""
    def __init__(self, seq):
        self.seq, self.headers, self.proxies, self.sent = list(seq), {}, {}, []

    def get(self, url, timeout=None):
        return _Resp(200, b"User-agent: *\nAllow: /\n", {"Content-Type": "text/plain"})

    def request(self, method, url, params=None, data=None, headers=None, timeout=None):
        self.sent.append(headers or {})
        return self.seq.pop(0)


def test_fetcher_conditional_and_rate_limit(tmp_path):
    s = Store(tmp_path / "f.db", tmp_path / "raw")
    f = Fetcher(s, {"min_delay_s": 0, "retries": 1})
    f.session = _FakeSession([_Resp(200, b"<html>v1</html>", {"ETag": '"e1"'}),
                              _Resp(304),
                              _Resp(200, b"<html>v1</html>"),
                              _Resp(429, b"", {"Retry-After": "120"})])
    url = "https://example.ir/list"
    assert f.get("src", url) is not None                 # first fetch archived
    assert f.get("src", url) is None                     # 304 Not Modified
    assert f.session.sent[1].get("If-None-Match") == '"e1"'
    assert f.get("src", url) is None                     # same bytes -> no new snapshot
    try:
        f.get("src", url)
        raise AssertionError("429 not raised")
    except RateLimited:
        pass
    try:                                                 # host stays paused, no request sent
        f.get("src", url)
        raise AssertionError("pause not applied")
    except RateLimited:
        pass
    assert s.db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 1


def test_table_rows_parser():
    html = ("<table><tr><th>خلاصه</th><th>کد</th><th>تاریخ</th></tr>"
            "<tr><td><a href='/t/1'>مناقصه حمل کانتینری از بندرعباس به جبل علی</a></td><td>11515497</td><td>1405/09/11</td></tr>"
            "<tr><td>آگهی بدون کد</td><td>-</td><td>-</td></tr></table>").encode()
    items = parse_table_rows(html, {"id": "parsnamad"}, "https://example.ir/tender.html")
    assert len(items) == 1 and items[0]["external_id"] == "11515497"
    assert items[0]["published_at"] == "2026-12-02" and items[0]["url"] == "https://example.ir/t/1"


def _gold(doc_id, text, cls, intl, fields, kind="post"):
    return {"doc_id": doc_id, "status": "done", "text": text, "kind": kind, "class": cls,
            "international": intl, "fields": fields, "labeler": "t"}


def test_label_eval_counts():
    g = gaz()
    ad = ("نیازمند حمل ۵۰۰ تن پلی اتیلن از بندرعباس به مرسین، حمل دریایی. تماس ۰۹۱۲۳۴۵۶۷۸۹")
    sup = "کامیون یخچالی آماده بارگیری از تهران به اربیل، پذیرش بار"
    gold = [_gold("a", ad, "DEMAND_SHIPPER", True, {"origin": "bandar_abbas", "destination": "mersin",
                  "commodity": "polyethylene", "quantity_t": "۵۰۰", "mode": "sea", "phones": "+98 912 345 6789"}),
            _gold("b", sup, "SUPPLY_OR_OTHER", True, {"origin": "tehran", "destination": "other:سلیمانیه", "mode": "road"}),
            {"doc_id": "c", "status": "skip"}]
    r = labeling.evaluate(gold, g, n_boot=50)
    assert r["n_docs"] == 2 and r["n_skipped"] == 1
    assert r["fields"]["origin"]["tp"] == 2 and r["fields"]["phones"]["f1"] == 1.0
    assert r["fields"]["quantity_t"]["f1"] == 1.0                 # Persian digits in gold
    d = r["fields"]["destination"]                                 # erbil predicted, gold other:...
    assert (d["tp"], d["fp"], d["fn"]) == (1, 1, 1)
    assert r["classes"]["accuracy"] == 1.0 and r["classes"]["macro_f1"] == 1.0
    assert r["gazetteer_gaps"] == {"destination: سلیمانیه": 1}
    assert any(e["doc_id"] == "b" and e["field"] == "destination" and e["error"] == "wrong" for e in r["errors"])
    lo, hi = r["fields"]["origin"]["f1_ci"]
    assert lo <= 1.0 <= hi + 1e-9


def test_value_normalization():
    assert labeling.nv("set", "0912 345 6789، 00989123456780") == frozenset({"09123456789", "09123456780"})
    assert labeling.nv("date", "۱۴۰۵/۰۹/۳۰") == "2026-12-21"
    assert labeling.nv("cont", "2 × 40 hc") == "2x40HC"
    assert labeling.equal("fuzzy", labeling.nv("fuzzy", "شرکت پتروپارس نوین (سهامی خاص)"), labeling.nv("fuzzy", "پتروپارس نوین"))


def test_kappa_and_agreement():
    assert abs(labeling.cohen_kappa([("S", "S"), ("S", "S"), ("D", "D"), ("D", "S")]) - 0.5) < 1e-9
    a = [_gold("1", "x", "DEMAND_SHIPPER", True, {"origin": "tehran"}), _gold("2", "y", "SUPPLY_OR_OTHER", False, {})]
    b = [_gold("1", "x", "DEMAND_SHIPPER", True, {"origin": "TEHRAN"}), _gold("2", "y", "DEMAND_BROKER", False, {})]
    r = labeling.agreement(a, b)
    assert r["n_common"] == 2 and r["fields"]["origin"] == 1.0 and r["class_agreement"] == 0.5
    assert any(d["item"] == "class" for d in r["disagreements"])


def test_label_sample_batch(tmp_path):
    from freightmvp import cli
    work = tmp_path / "w"
    (work / "data").mkdir(parents=True)
    shutil.copyfile(ROOT / "data" / "gazetteer.yaml", work / "data" / "gazetteer.yaml")
    (work / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    run = lambda *a: cli.main(["--config", str(work / "config.yaml"), *a])
    run("init")
    run("import", "--source", "tg_channels", "--file", str(FIX / "telegram_export.json"))
    run("import", "--source", "company_tenders", "--file", str(FIX / "tender_freight.txt"))
    run("label-sample", "--n", "10", "--name", "b1", "--min-stratum", "1")
    out = work / "labeling" / "b1"
    tasks = [json.loads(x) for x in (out / "tasks.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(tasks) == 5                      # 6 texts, one exact re-post removed
    assert all("pred" not in t for t in tasks)  # blind by default
    html = (out / "label.html").read_text(encoding="utf-8")
    assert "__DATA__" not in html and '"batch_id": "b1"' in html
    run("label-sample", "--n", "10", "--name", "b2", "--prefill", "--exclude", str(out / "tasks.jsonl"))
    assert not (work / "labeling" / "b2" / "tasks.jsonl").read_text(encoding="utf-8").strip()
    gold = {"batch_id": "b1", "labeler": "t", "labels": [dict(t, status="done", class_="x") for t in tasks]}
    for lab, t in zip(gold["labels"], tasks):
        lab.pop("class_")
        lab["class"] = "DEMAND_SHIPPER" if "نیاز" in t["text"] or "مناقصه" in t["text"] else "SUPPLY_OR_OTHER"
        lab["international"] = True
        lab["fields"] = {}
    gp = work / "gold.json"
    gp.write_text(json.dumps(gold, ensure_ascii=False), encoding="utf-8")
    run("label-eval", "--gold", str(gp), "--boot", "20", "--out", str(work / "ev"))
    assert (work / "ev" / "eval_report.md").exists() and (work / "ev" / "errors.csv").exists()
    assert (work / "labeling" / "eval_history.csv").exists()


def test_label_eval_on_sample_gold():
    r = labeling.evaluate(labeling.load_gold([FIX / "gold_sample.json"]), gaz(), n_boot=50)
    assert r["n_docs"] == 5 and r["key_micro"]["f1"] == 1.0
    cls_err = [e for e in r["errors"] if e["field"] == "class"]
    assert len(cls_err) == 1 and cls_err[0]["gold"] == "DEMAND_BROKER"
    assert r["classes"]["per_class"]["DEMAND_SHIPPER"]["recall"] == 1.0


CM_MAP = ROOT / "data" / "codal_monthly.yaml"
CM_EXPECT = {"export_t": 16500.0, "domestic_t": 84000.0, "production_t": 107000.0, "sales_t": 100500.0,
             "export_amount": 5500000.0, "rawmat_import_t": 3500.0, "rawmat_import_amount": 3900000.0}


def _cm_summary(body):
    m = codal_monthly.load_mapping(CM_MAP)
    p = codal_monthly.parse_report(body, m)
    return p, codal_monthly.summarize(p, m)


def test_codal_monthly_html():
    p, s = _cm_summary((FIX / "codal_monthly_sample.xls").read_bytes())
    assert p["format"] == "html" and p["period_end"] == "2026-11-21"
    for k, v in CM_EXPECT.items():
        assert s[k] == v, k
    assert s["non_mass_export"] and not s["warnings"] and not s["derived"]


def _xlsx_like_sample(path):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["گزارش فعالیت ماهانه دوره 1 ماهه منتهی به 1405/08/30"])
    ws.append(["وضعیت تولید و فروش"])
    ws.append(["نام محصول", "واحد", "دوره یک ماهه منتهی به 1405/08/30", None, None, None])
    ws.append([None, None, "مقدار تولید", "مقدار فروش", "نرخ فروش (ریال)", "مبلغ فروش (میلیون ریال)"])
    ws.merge_cells("A3:A4"); ws.merge_cells("B3:B4"); ws.merge_cells("C3:F3")
    for r in [["فروش داخلی:"], ["ورق گرم", "تن", 100000, 80000, 300000000, 24000000],
              ["شمش فولاد", "هزار تن", 5, 4, 300000000, 1200000], ["فروش صادراتی:"],
              ["ورق گرم", "تن", None, 15000, 320000000, 4800000], ["کلاف", "کیلوگرم", 2000000, 1500000, 400000, 600000],
              ["قطعات ریختهگری", "دستگاه", 60, 50, 2000000000, 100000], ["جمع فروش صادراتی", None, None, None, None, 5500000],
              [], ["خرید و مصرف مواد اولیه"],
              ["نام مواد اولیه", "واحد", "مقدار خرید", "نرخ خرید (ریال)", "مبلغ خرید (میلیون ریال)"],
              ["مواد اولیه داخلی:"], ["سنگ آهن", "تن", 150000, 60000000, 9000000], ["مواد اولیه وارداتی:"],
              ["فروآلیاژ", "تن", 3000, 800000000, 2400000], ["الکترود گرافیتی", "کیلوگرم", 500000, 3000000, 1500000]]:
        ws.append(r)
    wb.save(path)


def test_codal_monthly_xlsx(tmp_path):
    f = tmp_path / "m.xlsx"
    _xlsx_like_sample(f)
    p, s = _cm_summary(f.read_bytes())
    assert p["format"] == "xlsx" and p["period_end"] == "2026-11-21"
    for k, v in CM_EXPECT.items():
        assert s[k] == v, k


def test_codal_monthly_derived_and_subtotal_warning():
    html = ("<p>منتهی به 1405/08/30</p><table><tr><td rowspan=2>نام محصول</td><td rowspan=2>واحد</td>"
            "<td colspan=2>از ابتدای سال مالی تا تاریخ 1405/08/30</td><td colspan=2>از ابتدای سال مالی تا پایان ماه قبل</td></tr>"
            "<tr><td>مقدار فروش</td><td>مبلغ فروش</td><td>مقدار فروش</td><td>مبلغ فروش</td></tr>"
            "<tr><td colspan=6>فروش صادراتی</td></tr><tr><td>اوره</td><td>تن</td><td>9000</td><td>900</td><td>7000</td><td>700</td></tr>"
            "<tr><td>جمع فروش صادراتی</td><td></td><td>9000</td><td>999</td><td>7000</td><td>700</td></tr></table>").encode()
    p, s = _cm_summary(html)
    assert s["export_t"] == 2000.0 and s["derived"]
    assert any("جمع" in w for w in s["warnings"])          # subtotal 999-700 = 299, rows 900-700 = 200


def test_codal_monthly_events():
    cfg = {"history_months": 3, "rise_ratio": 1.25, "drop_ratio": 0.6, "min_export_t": 500, "inventory_share": 0.15}
    base = {"production_t": 0.0, "sales_t": 0.0, "rawmat_import_t": 0.0, "rawmat_import_amount": 0.0}
    hist = [dict(base, period_end=f"2026-0{m}-30", export_t=e) for m, e in [(5, 1000), (6, 1000), (7, 1000), (8, 2000), (9, 400)]]
    hist[3].update(production_t=5000, sales_t=3000, rawmat_import_amount=10)
    types = [(e["event_date"], e["event_type"]) for e in codal_monthly.derive_events(hist, cfg)]
    assert ("2026-08-30", "codal_export_rising") in types and ("2026-08-30", "codal_inventory_build") in types
    assert ("2026-09-30", "codal_export_drop") in types and ("2026-08-30", "codal_rawmat_import") in types
    assert not any(t == "codal_export_rising" for d, t in types if d < "2026-08-30")


def test_codal_monthly_cli(tmp_path):
    from freightmvp import cli
    work = tmp_path / "w"
    (work / "data").mkdir(parents=True)
    for n in ("gazetteer.yaml", "codal_monthly.yaml"):
        shutil.copyfile(ROOT / "data" / n, work / "data" / n)
    (work / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    run = lambda *a: cli.main(["--config", str(work / "config.yaml"), *a])
    run("init")
    f = str(FIX / "codal_monthly_sample.xls")
    run("codal-inspect", "--file", f)
    run("import-codal-monthly", "--file", f, "--symbol", "فولاد", "--company", "فولاد نمونه",
        "--published-at", "1405/09/10", "--tracing-no", "T1")
    run("import-codal-monthly", "--file", f, "--symbol", "فولاد", "--published-at", "1405/09/12", "--tracing-no", "T2")
    s = Store(work / "data" / "freight.db", work / "data" / "raw")
    rows = s.db.execute("SELECT tracing_no, export_t FROM codal_monthly").fetchall()
    assert len(rows) == 1 and rows[0]["tracing_no"] == "T2" and rows[0]["export_t"] == 16500.0   # revision replaced
    ev = {r["event_type"] for r in s.db.execute("SELECT event_type FROM events WHERE entity_key='codal:فولاد'")}
    assert {"codal_export_volume", "codal_rawmat_import"} <= ev
    run("process", "--date", "2026-12-08")
    run("report", "--date", "2026-12-08")
    assert "تناژ صادرات" in (work / "out" / "report.html").read_text(encoding="utf-8")
    assert s.db.execute("SELECT COUNT(*) FROM propensity WHERE entity_key='codal:فولاد'").fetchone()[0] == 1


# ------------------------------------------------------------------ gold split
def test_gold_split_is_stable_and_sized():
    ids = [f"src:{i}" for i in range(2000)]
    sp = [labeling.assign_split(i) for i in ids]
    assert 0.17 < sp.count("holdout") / len(sp) < 0.23
    assert sp == [labeling.assign_split(i) for i in ids]                     # deterministic
    assert labeling.assign_split("x", salt="a") in ("tune", "holdout")
    gold = labeling.load_gold([FIX / "gold_sample.json"])
    tune = labeling.evaluate(gold, gaz(), n_boot=20, split="tune", holdout_share=0.5)
    hold = labeling.evaluate(gold, gaz(), n_boot=20, split="holdout", holdout_share=0.5)
    assert tune["n_docs"] + hold["n_docs"] == 5


def test_holdout_hides_errors(tmp_path):
    gold = labeling.load_gold([FIX / "gold_sample.json"])
    res = labeling.evaluate(gold, gaz(), n_boot=20, split="holdout", holdout_share=1.0)
    hist = tmp_path / "h.csv"
    labeling.write_eval(res, tmp_path / "e1", "fp", ["g.json"], hist, show_errors=False)
    assert not (tmp_path / "e1" / "errors.csv").exists()
    res = labeling.evaluate(gold, gaz(), n_boot=20, split="holdout", holdout_share=1.0)
    labeling.write_eval(res, tmp_path / "e2", "fp", ["g.json"], hist, show_errors=False)
    assert "1 بار پیش" in (tmp_path / "e2" / "eval_report.md").read_text(encoding="utf-8")


# ------------------------------------------------------------------ LLM extraction
LLM_TEXT = "۳ کامیون سیب درختی از ارومیه برای هرات. تماس ۰۹۱۴۱۱۱۲۲۳۳"
LLM_REPLY = json.dumps({"class": {"value": "DEMAND_SHIPPER", "quote": "سیب درختی"}, "fields": {
    "origin": {"value": "ارومیه", "quote": "ارومیه"},
    "destination": {"value": "هرات", "quote": "هرات"},
    "quantity_t": {"value": 75, "quote": "۳ کامیون"},                 # 75 is not in the quote -> dropped
    "commodity": {"value": "سیب", "quote": "سیب درختی"},
    "issuer_name": {"value": "شرکت آلفا", "quote": "شرکت آلفا"},       # invented -> dropped
    "mode": {"value": "road", "quote": "کامیون"},
    "phones": {"value": ["09141112233", "09120000000"], "quote": "۰۹۱۴۱۱۱۲۲۳۳"}}}, ensure_ascii=False)


class _FakeLLM:
    def __init__(self, reply):
        self.reply, self.calls = reply, 0

    def __call__(self, messages):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _ext(reply, tmp_path=None):
    fake = _FakeLLM(reply)
    e = llm.build_extractor({"model": "fake", "classify_below_confidence": 0.7}, gaz(),
                            (tmp_path / "c.db") if tmp_path else None, transport=fake)
    return e, fake


def test_llm_anti_hallucination_and_merge(tmp_path):
    e, fake = _ext("```json\n" + LLM_REPLY + "\n```", tmp_path)
    norm, idx = normalize_text(LLM_TEXT)
    rules, _ = validate_fields(norm, idx, extract(norm, None, gaz()))
    assert "destination" not in rules and rules["origin"]["value"] == "urmia"
    f, log, cls = e.apply(norm, rules, None, "hybrid")
    assert f["destination"]["value"] == "herat" and f["destination"]["country"] == "AF" and f["destination"]["method"] == "llm"
    assert f["origin"]["method"] == "rule"                               # rules win
    assert "quantity_t" not in f and "issuer_name" not in f
    assert f["commodity"]["value"].startswith("other:")                  # not in gazetteer
    assert [p["value"] for p in f["phones"]] == ["09141112233"]
    acts = {(x["field"], x["action"]) for x in log}
    assert ("quantity_t", "dropped_value_not_in_quote") in acts and ("issuer_name", "dropped_quote_not_in_text") in acts
    assert cls == "DEMAND_SHIPPER"
    kept, dropped = validate_fields(norm, idx, f)                         # spans are real
    assert not dropped and LLM_TEXT[slice(*kept["destination"]["raw_span"])] == "هرات"
    e.apply(norm, rules, None, "hybrid")
    assert fake.calls == 1 and e.stats["cache_hits"] == 1                # cached, sent once
    e2, fake2 = _ext("unused", tmp_path)                                  # persistent cache
    e2.apply(norm, rules, None, "hybrid")
    assert fake2.calls == 0


def test_llm_failure_keeps_rules():
    e, _ = _ext(RuntimeError("down"))
    norm, idx = normalize_text(LLM_TEXT)
    rules, _ = validate_fields(norm, idx, extract(norm, None, gaz()))
    f, log, cls = e.apply(norm, rules, None, "hybrid")
    assert f == rules and cls is None and e.stats["failures"] == 1
    e, _ = _ext("not json at all")
    assert e.apply(norm, rules, None, "hybrid")[0] == rules


def test_llm_measured_with_labeling():
    gold = [_gold("x1", LLM_TEXT, "DEMAND_SHIPPER", True,
                  {"origin": "urmia", "destination": "herat", "mode": "road", "phones": "09141112233"})]
    r_rules = labeling.evaluate(gold, gaz(), n_boot=10)
    e, _ = _ext(LLM_REPLY)
    r_h = labeling.evaluate(gold, gaz(), n_boot=10, extractor=e, mode="hybrid")
    assert r_rules["fields"]["destination"]["fn"] == 1 and r_h["fields"]["destination"]["tp"] == 1
    assert r_h["extractor"] == "hybrid" and r_h["llm_stats"]["calls"] == 1
    r_l = labeling.evaluate(gold, gaz(), n_boot=10, extractor=e, mode="llm")
    assert r_l["fields"]["origin"]["tp"] == 1 and r_l["fields"]["commodity"]["fp"] == 1


def test_llm_in_pipeline(tmp_path):
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    s = Store(tmp_path / "p.db", tmp_path / "raw")
    for src in cfg["sources"]:
        s.upsert_source(src["id"], src["name"], src["tier"], src["adapter"], src["alpha0"], src["beta0"])
    e, _ = _ext(LLM_REPLY)
    p = Pipeline(cfg, s, gaz(), llm=e)
    st = p.ingest("tg_channels", [{"kind": "post", "external_id": "1", "text": LLM_TEXT, "published_at": "2026-12-07"}])
    f = json.loads(s.db.execute("SELECT fields_json FROM evidence").fetchone()[0])
    assert f["destination"]["value"] == "herat" and st["llm_added"] >= 1 and p.model_version.endswith("fake/llm-1")


# ------------------------------------------------------------------ lead time
def _synthetic(seed=3):
    rng = random.Random(seed)
    start = dt.date(2023, 1, 1)
    events, outcomes = [], {}
    for i in range(60):
        ent = f"org:e{i}"
        ships = [start + dt.timedelta(days=rng.randrange(1000)) for _ in range(3)]
        for _ in range(2):
            t0 = start + dt.timedelta(days=rng.randrange(700))
            events.append({"entity": ent, "name": ent, "type": "signal", "t0": t0, "direction": "export", "source": "x", "entity_level": True})
            if rng.random() < 0.85:
                ships.append(t0 + dt.timedelta(days=rng.randint(20, 40)))
            t1 = start + dt.timedelta(days=rng.randrange(700))
            events.append({"entity": ent, "name": ent, "type": "noise", "t0": t1, "direction": "export", "source": "x", "entity_level": True})
        outcomes[ent] = sorted((d, "export", 100.0, "test") for d in ships)
    return events, outcomes, start


def test_leadtime_detects_leading_signal():
    events, outcomes, start = _synthetic()
    rows, detail = leadtime.entity_analysis(events, outcomes, horizon=60, until=start + dt.timedelta(days=1000),
                                            controls=20, seed=1, n_boot=200)
    R = {r["event_type"]: r for r in rows}
    assert R["signal"]["verdict"] == "leading" and R["signal"]["lift"] > 2 and R["signal"]["lift_ci"][0] > 1
    assert 20 <= R["signal"]["lead_median"] <= 45
    assert R["noise"]["verdict"] != "leading" and 0.5 < R["noise"]["lift"] < 1.6
    assert len(detail) == 240


def test_leadtime_statistics():
    assert abs(leadtime.f_sf(4.96, 1, 10) - 0.05) < 0.003
    assert abs(leadtime.binom_sf(8, 10, 0.5) - 56 / 1024) < 1e-9
    assert leadtime.km_quantiles([(10, True), (20, True), (30, False), (40, True)])[0.5] == 20
    q = leadtime.bh([0.01, 0.04, None, 0.03])
    assert q[2] is None and abs(q[0] - 0.03) < 1e-9
    rng = random.Random(5)
    x = [float(rng.randint(0, 10)) for _ in range(60)]
    y = [5.0, 5.0] + [3 * x[t - 2] + rng.gauss(0, 1) for t in range(2, 60)]
    F, p = leadtime.lt_granger(x, y, 3)
    assert p < 1e-6
    xw, yw = leadtime.lt_prewhiten(x, y)
    ccf = [(k, leadtime.lt_corr(xw[: len(xw) - k] if k else xw, yw[k:])) for k in range(0, 5)]
    assert max(ccf[1:], key=lambda c: c[1])[0] == 2


def test_leadtime_cli(tmp_path):
    from freightmvp import cli
    work = tmp_path / "w"
    (work / "data").mkdir(parents=True)
    for n in ("gazetteer.yaml", "codal_monthly.yaml"):
        shutil.copyfile(ROOT / "data" / n, work / "data" / n)
    (work / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    run = lambda *a: cli.main(["--config", str(work / "config.yaml"), *a])
    run("init")
    run("load-orgs", "--file", str(FIX / "orgs.csv"))
    shutil.copyfile(FIX / "codal_search.json", work / "codal.json")
    run("import", "--source", "codal", "--file", str(work / "codal.json"))
    (work / "ship.csv").write_text("date,codal_symbol,name,direction,mode,quantity_t,ref\n"
                                   "1405/10/20,شپترو,,export,sea,3000,a\n2027-03-01,,پتروشیمی نمونه,import,sea,500,b\n"
                                   "2027-04-01,,شرکت ناشناخته,export,road,20,c\n,,x,export,,1,d\n", encoding="utf-8")
    run("import-shipments", "--file", str(work / "ship.csv"), "--source", "test")
    s = Store(work / "data" / "freight.db", work / "data" / "raw")
    assert s.db.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 3
    orgs = leadtime.lt_orgs(s.db)
    out = leadtime.load_outcomes(s.db, orgs)
    ev = leadtime.load_events(s.db, orgs)
    key = [e["entity"] for e in ev if e["type"] == "capital_increase"][0]
    assert len(out[key]) == 2                          # symbol and name resolve to the same company
    run("leadtime", "--horizon", "120", "--min-n", "1", "--controls", "5", "--out", str(work / "lt"))
    rep = (work / "lt" / "leadtime_report.md").read_text(encoding="utf-8")
    assert "capital_increase" in rep and (work / "lt" / "leadtime_events.csv").exists()


# ------------------------------------------------------------------ review queue
def _review_setup(tmp_path):
    from freightmvp import cli
    work = tmp_path / "w"
    (work / "data").mkdir(parents=True)
    shutil.copyfile(ROOT / "data" / "gazetteer.yaml", work / "data" / "gazetteer.yaml")
    (work / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    run = lambda *a: cli.main(["--config", str(work / "config.yaml"), *a])
    run("init")
    run("load-orgs", "--file", str(FIX / "orgs.csv"))
    run("import", "--source", "tg_channels", "--file", str(FIX / "telegram_export.json"))
    run("import", "--source", "company_tenders", "--file", str(FIX / "tender_freight.txt"), "--published-at", "2026-12-06")
    run("process", "--date", "2026-12-08")
    cfg = yaml.safe_load((work / "config.yaml").read_text(encoding="utf-8"))
    store = Store(work / "data" / "freight.db", work / "data" / "raw")
    return store, Pipeline(cfg, store, gaz())


def test_review_queue_and_one_click_label(tmp_path):
    store, pipe = _review_setup(tmp_path)
    items = review.queue_items(store)
    assert len(items) == 1 and items[0]["opp"]["route"] == "human_review"     # tier-D only -> review
    opp = items[0]["opp"]["opp_id"]
    page = review.render_page(store, "tok", {}, "سلام <b>")
    assert opp in page and "VALID_CURRENT" in page and "<mark" in page and "value='tok'" in page
    assert "09123456789" in page and "شماره رسمی" in page                       # ad phone and official phone
    assert "سلام &lt;b&gt;" in page                                            # escaped
    form = {"token": "tok", "opp_id": opp, "label": "VALID_CURRENT", "reviewer": "ali", "notes": "تماس با شماره رسمی"}
    assert review.handle_post(pipe, "bad", "/label", form)[0] == 403
    assert review.handle_post(pipe, "tok", "/label", dict(form, reviewer=" "))[0] == 400
    assert review.handle_post(pipe, "tok", "/label", dict(form, label="NOPE"))[0] == 400
    assert review.handle_post(pipe, "tok", "/label", dict(form, opp_id="OPP-x"))[0] == 400
    assert review.handle_post(pipe, "tok", "/label", form)[0] == 303
    fb = store.db.execute("SELECT label, reviewer, notes FROM feedback WHERE opp_id=?", (opp,)).fetchone()
    assert (fb["label"], fb["reviewer"]) == ("VALID_CURRENT", "ali")
    assert not review.queue_items(store) and review.queue_items(store, include_labeled=True)
    assert review.handle_post(pipe, "tok", "/rescore", {"token": "tok"})[0] == 303
    assert store.db.execute("SELECT route FROM opportunities WHERE opp_id=?", (opp,)).fetchone()["route"] == "direct"
    assert review.handle_post(pipe, "tok", "/other", {"token": "tok"})[0] == 404
    assert review.safe_back("//evil.example") == "/" and review.safe_back("/?route=human_review") == "/?route=human_review"
    assert "صف خالی است" in review.render_page(store, "tok", {"route": "legal_review"})


# ------------------------------------------------------------------ Telegram collector (سامانه کشف بار هوشمند)


class _NS:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)

from urllib.parse import parse_qs as _pq, urlparse as _up

FREIGHT_TXT = "نیازمند حمل ۵۰۰ تن گرانول پلی اتیلن از بندرعباس به مرسین، حمل دریایی FOB. تماس ۰۹۱۲۳۴۵۶۷۸۹"


def _tg_html(user, title, posts, before=None, after=None, subs="12.3K"):
    msgs = "".join(
        f'<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="{user}/{p["id"]}">'
        f'<div class="tgme_widget_message_bubble"><div class="tgme_widget_message_author accent_color"><a class="tgme_widget_message_owner_name" href="https://t.me/{user}"><span dir="auto">{title}</span></a></div>'
        f'<div class="tgme_widget_message_text js-message_text" dir="auto">{p["html"]}</div>'
        f'<div class="tgme_widget_message_footer compact js-message_footer"><div class="tgme_widget_message_info short js-message_info">'
        f'<span class="tgme_widget_message_views">{p.get("views", "1.2K")}</span><span class="tgme_widget_message_meta">{"edited " if p.get("edited") else ""}'
        f'<a class="tgme_widget_message_date" href="https://t.me/{user}/{p["id"]}"><time datetime="{p["date"]}" class="time">10:00</time></a></span></div></div></div></div></div>'
        for p in posts)
    more = (f'<a class="tme_messages_more js-messages_more" data-after="{after}" href="/s/{user}?after={after}"></a>' if after else "") + \
           (f'<a class="tme_messages_more js-messages_more" data-before="{before}" href="/s/{user}?before={before}"></a>' if before else "")
    return (f'<html><body><div class="tgme_channel_info"><div class="tgme_channel_info_header"><div class="tgme_channel_info_header_title"><span dir="auto">{title}</span></div></div>'
            f'<div class="tgme_channel_info_counters"><div class="tgme_channel_info_counter"><span class="counter_value">{subs}</span> <span class="counter_type">subscribers</span></div></div>'
            f'<div class="tgme_channel_info_description">کانال آزمایشی</div></div><section class="tgme_channel_history js-message_history">{more}{msgs}</section></body></html>')


class FakeTelegramWeb:
    """Simulates t.me/s pagination: 20 posts per page, ?before=<id> returns older posts."""

    def __init__(self):
        self.channels, self.calls = {}, []

    def add(self, user, ids, title="کانال آزمایشی"):
        ch = self.channels.setdefault(user, {"title": title, "posts": {}})
        for i in ids:
            d = (dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc) + dt.timedelta(hours=i)).isoformat()
            ch["posts"][i] = {"id": i, "date": d, "html": f"پست شماره {i}<br>خط دوم <a href=\"https://example.com/{i}\">پیوند</a>"}
        return ch

    def get(self, url, timeout=None, headers=None):
        self.calls.append(url)
        u = _up(url)
        if u.path == "/robots.txt":
            return _NS(status_code=200, text="User-agent: *\nDisallow: /a/\n", headers={})
        user = u.path.split("/")[2]
        ch = self.channels.get(user)
        if ch == "group":
            return _NS(status_code=200, headers={}, text='<div class="tgme_page"><div class="tgme_page_title"><span>گروه بار</span></div><div class="tgme_page_extra">1 234 members, 56 online</div></div>')
        if ch is None:
            return _NS(status_code=200, headers={}, text='<div class="tgme_page"><div class="tgme_page_description">If you have Telegram, you can contact</div></div>')
        ids = sorted(ch["posts"])
        b = _pq(u.query).get("before")
        sel = [i for i in ids if b is None or i < int(b[0])][-20:]
        older = bool(sel) and sel[0] > ids[0]
        html = _tg_html(user, ch["title"], [ch["posts"][i] for i in sel], before=sel[0] if older else None,
                        after=sel[-1] if b else None)
        return _NS(status_code=200, text=html, headers={})


def _tg_fast(con, **kw):
    s = dict(delay_s=0.5, jitter_s=0, respect_robots=True, pipeline_ingest=False, auto_export=False)
    s.update(kw)
    tg_save_settings(con, s)
    s = tg_settings(con)
    s["delay_s"] = 0
    return s


def test_tg_links_dates_and_channel_list():
    assert tg_parse_link("https://t.me/s/barabaad")["key"] == "barabaad"
    assert tg_parse_link("@AsanBar")["key"] == "asanbar"
    assert tg_parse_link("https://t.me/joinchat/CuOrvEJ9DMwtGhydJ8nPAA")["kind"] == "invite"
    assert tg_parse_link("https://t.me/+AbCdEf123")["invite_hash"] == "AbCdEf123"
    assert tg_parse_link("https://t.me/dispwatch_bot")["kind"] == "bot"
    assert tg_parse_link("https://example.com/x")["kind"] == "invalid"
    assert tg_count("1.2K") == 1200 and tg_count("12 345 members") == 12345 and tg_count("3.4M") == 3400000
    assert tg_g2j(2026, 12, 8) == (1405, 9, 17) and tg_g2j(2026, 3, 21) == (1405, 1, 1)
    rows = tg_read_channel_file((ROOT / "data" / "channels.xlsx").read_bytes(), "channels.xlsx")
    assert len(rows) == 186
    con = tg_connect(":memory:")
    st = tg_import_channels(con, rows)
    assert st["added"] == 186 and not st["invalid"]
    kinds = {r["kind"]: r["n"] for r in con.execute("SELECT kind, COUNT(*) n FROM tg_channels GROUP BY kind")}
    assert kinds == {"public": 182, "invite": 3, "bot": 1}
    r = con.execute("SELECT * FROM tg_channels WHERE key='asanbar'").fetchone()
    assert r["row_no"] == 1 and r["section"].startswith("۱") and r["declared_type"] == "کانال"
    assert tg_import_channels(con, rows)["updated"] == 186


def test_tg_preview_parser():
    html = """<html><body><div class="tgme_channel_info"><div class="tgme_channel_info_header_title"><span>اعلام بار</span></div>
    <div class="tgme_channel_info_counter"><span class="counter_value">12.3K</span><span class="counter_type">subscribers</span></div></div>
    <section class="tgme_channel_history js-message_history">
    <a class="tme_messages_more js-messages_more" data-after="12" href="/s/x?after=12"></a>
    <a class="tme_messages_more js-messages_more" data-before="10" href="/s/x?before=10"></a>
    <div class="tgme_widget_message service_message js-widget_message" data-post="x/10"><div class="tgme_widget_message_text js-message_text">Channel photo updated</div>
      <a class="tgme_widget_message_date"><time datetime="2026-12-01T08:00:00+00:00"></time></a></div>
    <div class="tgme_widget_message js-widget_message" data-post="x/11">
      <div class="tgme_widget_message_forwarded_from accent_color">Forwarded from <a class="tgme_widget_message_forwarded_from_name" href="https://t.me/other/5"><span>Other</span></a></div>
      <a class="tgme_widget_message_reply" href="https://t.me/x/9"><div class="tgme_widget_message_text js-message_reply_text">متن پاسخ قدیمی</div></a>
      <a class="tgme_widget_message_photo_wrap" href="https://t.me/x/11" style="width:800px;background-image:url('https://cdn4.telesco.pe/file/a.jpg')"></a>
      <div class="tgme_widget_message_text js-message_text" dir="auto">بار داریم <b>۲۴ تن</b><br>از تبریز به اربیل <a href="https://bar.example/1">جزئیات</a> #بار <i class="emoji"><b>🚚</b></i></div>
      <div class="tgme_widget_message_document_wrap"><div class="tgme_widget_message_document_title">price.pdf</div><div class="tgme_widget_message_document_extra">1.2 MB</div></div>
      <span class="tgme_widget_message_views">1.2K</span>
      <span class="tgme_widget_message_meta"><span class="tgme_widget_message_from_author">علی</span>edited <a class="tgme_widget_message_date" href="https://t.me/x/11"><time datetime="2026-12-01T09:30:00+00:00"></time></a></span>
    </div>
    <div class="tgme_widget_message js-widget_message" data-post="x/12"><div class="tgme_widget_message_poll"><div class="tgme_widget_message_poll_question">نرخ؟</div>
      <div class="tgme_widget_message_poll_option_text">بالا</div></div><a class="tgme_widget_message_date"><time datetime="2026-12-01T10:00:00Z"></time></a></div>
    </section></body></html>"""
    r = tg_parse_preview(html, "x")
    assert r["info"]["title"] == "اعلام بار" and r["info"]["subscribers"] == 12300 and r["before"] == 10
    p = {x["msg_id"]: x for x in r["posts"]}
    assert set(p) == {10, 11, 12} and p[10]["media_type"] == "service"
    m = p[11]
    assert m["text"].startswith("بار داریم ۲۴ تن\nاز تبریز به اربیل") and "متن پاسخ" not in m["text"] and "🚚" in m["text"]
    assert m["links"] == ["https://bar.example/1"] and m["hashtags"] == ["#بار"] and m["reply_to"] == 9
    assert m["views"] == 1200 and m["edited"] == 1 and m["author"] == "علی" and m["date"] == "2026-12-01 09:30:00"
    assert m["forwarded_from"].startswith("Other") and "document" in m["media_type"] and "photo" in m["media_type"]
    assert any("a.jpg" in x for x in m["media"]) and any("price.pdf" in x for x in m["media"])
    assert p[12]["media_type"] == "poll" and "نرخ؟" in p[12]["media"][0]


def test_tg_web_full_resume_update_and_excel(tmp_path):
    con = tg_connect(tmp_path / "t.db")
    fake = FakeTelegramWeb()
    ch = fake.add("testbar", [i for i in range(1, 56) if i != 13])            # 54 posts, one deleted
    ch["posts"][55]["html"] = FREIGHT_TXT
    ch["posts"][54]["html"] = "=HYPERLINK(\"http://evil\",\"x\")\x07"           # formula injection + control char
    fake.channels["groupbar"] = "group"
    tg_import_channels(con, [{"link": "@testbar", "name": "بار آزمایشی", "section": "۱ - داخلی ایران"},
                             {"link": "https://t.me/groupbar"}, {"link": "https://t.me/nosuchchan"},
                             {"link": "https://t.me/joinchat/ABCDEF"}, {"link": "https://t.me/x_bot"}])
    s = _tg_fast(con, max_pages_per_run=2, method="auto")
    con.close()
    cls = tg_make_classifier(gaz())
    run = lambda mode, **kw: TgRunner(tmp_path / "t.db", dict(s, **kw), cls, log=lambda m: None, web_session=fake,
                                      sleep=lambda x: None).run(mode, None)
    r1 = run("full")
    con = tg_connect(tmp_path / "t.db")
    st = {c["key"]: c for c in map(dict, con.execute("SELECT * FROM tg_channels"))}
    t = st["testbar"]
    assert t["n_posts"] == 40 and t["status"] == "partial" and not t["backfill_done"]       # page cap 2 -> resumable
    assert st["groupbar"]["status"] == "no_preview" and st["nosuchchan"]["status"] == "not_found"
    assert st["invite:ABCDEF"]["status"] == "needs_api" and st["x_bot"]["status"] == "skipped"
    assert r1["new"] == 40 and r1["errors"] == 4
    s["max_pages_per_run"] = 0
    r2 = run("full")
    t = dict(con.execute("SELECT * FROM tg_channels WHERE key='testbar'").fetchone())
    assert t["n_posts"] == 54 and t["backfill_done"] == 1 and t["status"] == "ok" and r2["new"] == 14
    assert (t["hi_mark"], t["lo_mark"], t["min_id"], t["max_id"]) == (55, 1, 1, 55)
    fr = con.execute("SELECT klass, fields FROM tg_posts WHERE msg_id=55").fetchone()
    assert fr["klass"].startswith("DEMAND") and json.loads(fr["fields"])["destination"]
    # new posts + an edit -> update reads only down to the last seen post
    fake.add("testbar", range(56, 81))
    ch["posts"][70]["html"] = "پست شماره 70 ویرایش‌شده"
    n_calls = len(fake.calls)
    r3 = run("update")
    tb = [c for c in fake.calls[n_calls:] if "testbar" in c]
    assert r3["new"] == 25 and len(tb) == 2                                      # 2 pages reach post 55
    ch["posts"][79]["html"] = "پست ۷۹ اصلاح شد"
    ch["posts"][79]["edited"] = True
    r4 = run("update")
    assert r4["new"] == 0 and r4["updated"] == 1
    v = con.execute("SELECT text, edited FROM tg_posts WHERE msg_id=79").fetchone()
    assert v["text"] == "پست ۷۹ اصلاح شد" and v["edited"] == 1
    assert con.execute("SELECT COUNT(*) c FROM tg_post_versions").fetchone()["c"] == 1
    # Excel
    from openpyxl import load_workbook
    out = export_excel(con, tmp_path / "out.xlsx")
    wb = load_workbook(out["file"])
    names = wb.sheetnames
    assert names[:4] == ["راهنما", "فهرست کانال‌ها", "تازه‌ها", "آگهی‌های بار"] and len(names) == 5
    ws = wb[names[4]]
    assert ws.max_row == 80 and ws.sheet_view.rightToLeft and ws.cell(2, 1).value == 80        # newest first
    cell = [c for c in ws.iter_rows(min_row=2) if c[0].value == 54][0][4]
    assert cell.data_type == "s" and cell.value.startswith("=HYPERLINK") and "\x07" not in cell.value
    assert wb["فهرست کانال‌ها"].max_row == 6 and wb["فهرست کانال‌ها"].cell(2, 22).hyperlink is not None
    assert wb["آگهی‌های بار"].max_row >= 2 and wb["تازه‌ها"].cell(2, 1).value is not None
    only = export_excel(con, tmp_path / "fr.xlsx", freight_only=True, date_from="1405/08/01")
    assert only["posts"] >= 1 and only["posts"] < 80


def _tl_msg(i, text):
    return _NS(id=i, date=dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=i),
               message=text, views=None, forwards=None, replies=None, post_author=None,
               sender=_NS(first_name="رضا", last_name=None, username="reza", title=None), sender_id=7,
               fwd_from=None, reply_to_msg_id=None, edit_date=None, grouped_id=None, photo=None,
               document=None, poll=None, geo=None, venue=None, web_preview=None, action=None)


class _FakeTL:
    """Minimal async stand-in for a Telethon client."""

    def __init__(self, n):
        self.msgs = {i: _tl_msg(i, f"پیام گروه {i}") for i in range(1, n + 1)}

    async def connect(self):
        return True

    async def is_user_authorized(self):
        return True

    async def disconnect(self):
        return None

    async def get_entity(self, username):
        return _NS(id=555, username=username, title="گروه بار", megagroup=True, participants_count=900)

    async def __call__(self, req):
        raise RuntimeError("not supported in fake")

    async def iter_messages(self, entity, limit=None, min_id=0, offset_id=0):
        ids = sorted((i for i in self.msgs if i > min_id and (not offset_id or i < offset_id)), reverse=True)
        for i in ids[:limit] if limit else ids:
            yield self.msgs[i]


def test_tg_api_method_with_fake_client(tmp_path):
    con = tg_connect(tmp_path / "t.db")
    tg_import_channels(con, [{"link": "@cargogroup"}])
    s = _tg_fast(con, method="api")
    con.close()
    fake = _FakeTL(230)
    run = lambda mode: TgRunner(tmp_path / "t.db", s, None, log=lambda m: None, api_client_factory=lambda: fake).run(mode)
    r = run("update")
    con = tg_connect(tmp_path / "t.db")
    c = con.execute("SELECT * FROM tg_channels").fetchone()
    assert r["new"] == 60 and (c["hi_mark"], c["lo_mark"], c["backfill_done"]) == (230, 171, 0)   # 3 pages x 20
    assert c["is_group"] == 1 and c["method"] == "api"
    assert run("full")["new"] == 170
    c = con.execute("SELECT * FROM tg_channels").fetchone()
    assert c["n_posts"] == 230 and c["backfill_done"] == 1 and c["status"] == "ok"
    for i in range(231, 241):
        fake.msgs[i] = _tl_msg(i, f"تازه {i}")
    fake.msgs[235].message = "تازه ۲۳۵ ویرایش"
    fake.msgs[235].edit_date = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    r = run("update")
    assert r["new"] == 10
    p = con.execute("SELECT author, edited, url FROM tg_posts WHERE msg_id=235").fetchone()
    assert p["author"] == "رضا (@reza)" and p["edited"] == 1 and p["url"] == "https://t.me/cargogroup/235"


def test_tg_app_end_to_end(tmp_path):
    work = tmp_path / "w"
    (work / "data").mkdir(parents=True)
    for f in ("gazetteer.yaml", "channels.xlsx"):
        shutil.copyfile(ROOT / "data" / f, work / "data" / f)
    (work / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    cfg = yaml.safe_load((work / "config.yaml").read_text(encoding="utf-8"))
    fake = FakeTelegramWeb()
    fake.add("testbar", range(1, 31))["posts"][30]["html"] = FREIGHT_TXT
    app = FreightApp(cfg, work, web_session=fake, sleep=lambda x: None)
    ok = lambda r: r[0] == 200 and r[1]                                          # noqa: E731
    assert len(ok(app.handle("GET", "/api/channels", {}, {}))["items"]) == 186         # default list imported
    assert app.handle("POST", "/api/settings", {}, {"proxy": "bad proxy"})[0] == 400
    assert app.handle("POST", "/api/settings", {}, {"method": "nope"})[0] == 400
    s = ok(app.handle("POST", "/api/settings", {}, {"api_hash": "secret", "delay_s": 0.5, "jitter_s": 0, "auto_export": True, "ingest_days": 400}))
    assert s["api_hash"] == "••••••••"
    assert ok(app.handle("POST", "/api/settings", {}, {"api_hash": "••••••••"}))
    con = tg_connect(app.db_path)
    assert tg_settings(con)["api_hash"] == "secret"
    con.close()
    assert app.handle("POST", "/api/channels/add", {}, {"link": "not a link"})[0] == 400
    assert ok(app.handle("POST", "/api/channels/add", {}, {"link": "https://t.me/testbar", "name": "آزمایشی"}))["added"] == 1
    assert app.handle("POST", "/api/channels/add", {}, {"link": "@testbar"})[0] == 400
    import base64 as _b64
    imp = ok(app.handle("POST", "/api/channels/import", {}, {"filename": "l.txt", "b64": _b64.b64encode("@cargo_one\nhttps://t.me/s/cargo_two کانال دو".encode()).decode()}))
    assert imp["added"] == 2
    tid = [c for c in app.channels() if c["key"] == "testbar"][0]["ch_id"]
    app.handle("POST", "/api/settings", {}, {"delay_s": 0.5})
    assert ok(app.handle("POST", "/api/jobs/start", {}, {"mode": "full", "ch_ids": [tid]}))["started"]
    app.jobs.thread.join(60)
    j = ok(app.handle("GET", "/api/job", {}, {}))
    assert not j["running"] and j["new"] == 30 and j.get("export", "").endswith(".xlsx") and j["log"]
    assert app.handle("POST", "/api/jobs/start", {}, {"mode": "bogus"})[0] == 400
    posts = ok(app.handle("GET", "/api/posts", {"q": "پلی اتیلن"}, {}))
    assert posts["total"] == 1 and posts["items"][0]["klass"].startswith("DEMAND") and posts["items"][0]["date_fa"].startswith("1405/")
    assert ok(app.handle("GET", "/api/posts", {"freight": "1"}, {}))["total"] == 1
    assert ok(app.handle("GET", "/api/posts", {"ch_id": str(tid), "size": "10", "page": "2"}, {}))["page"] == 2
    ov = ok(app.handle("GET", "/api/overview", {}, {}))
    assert ov["posts"]["total"] == 30 and ov["channels"]["with_posts"] == 1 and ov["runs"][0]["n_new"] == 30
    run_items = ok(app.handle("GET", f"/api/runs/{ov['runs'][0]['run_id']}", {}, {}))["items"]
    assert run_items[0]["status"] == "ok" and run_items[0]["n_new"] == 30
    # the freight ad reached the scoring pipeline and the review queue
    store = Store(app.db_path, app.raw_dir)
    assert store.db.execute("SELECT COUNT(*) c FROM evidence WHERE source_id='tg_channels'").fetchone()["c"] >= 1
    assert store.db.execute("SELECT COUNT(*) c FROM opportunities").fetchone()["c"] >= 1
    store.close()
    ex = ok(app.handle("POST", "/api/export", {}, {"ch_ids": [tid]}))
    assert ex["posts"] == 30 and ex["sheets"] == 1 and app.download_path(ex["name"]).exists()
    assert len(ok(app.handle("GET", "/api/exports", {}, {}))["items"]) == 2
    for bad in ("../config.yaml", "x.txt", "nope.xlsx"):
        try:
            app.download_path(bad)
            raise AssertionError(bad)
        except Exception as e:
            assert getattr(e, "code", None) == 404
    assert ok(app.handle("POST", "/api/channels/reset", {}, {"ch_ids": [tid]}))
    assert [c for c in app.channels() if c["ch_id"] == tid][0]["n_posts"] == 0
    assert app.handle("GET", "/api/nothing", {}, {})[0] == 404
    page = app.page()
    assert app.token in page and "سامانه کشف بار هوشمند" in page and "__TOKEN__" not in page
    assert app.handle("GET", "/api/tg/status", {}, {})[0] == 200
    llm = ok(app.handle("GET", "/api/llm", {}, {}))
    assert llm["model"] and llm["key_env"] == "LLM_API_KEY" and llm["enabled"] in (True, False)
    assert app.handle("POST", "/api/llm/toggle", {}, {"enabled": True})[0] in (400, 200)
    assert ok(app.handle("POST", "/api/llm/toggle", {}, {"enabled": False}))["enabled"] is False


def _opp(store, opp_id, score, route, fields, created="2026-12-09 08:00:00"):
    store.db.execute("INSERT OR REPLACE INTO opportunities(opp_id, created_at, fields_json, score, route, p_valid,"
                     " status, explanation, n_independent) VALUES(?,?,?,?,?,?, 'open', 'test', 1)",
                     (opp_id, created, json.dumps(fields, ensure_ascii=False), score, route, score,))
    store.db.execute("INSERT OR REPLACE INTO evidence(source_id, tier, external_id, kind, published_at, opp_id)"
                     " VALUES('tg_channels','D',?, 'post', ?, ?)", (opp_id, created, opp_id))
    store.db.commit()


def test_alerts_rules_dedup_and_hmac(tmp_path):
    import hashlib as hl
    import hmac as hm
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from freightmvp import alerts

    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            got.append((self.rfile.read(n), self.headers.get("X-Freight-Signature")))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    store = Store(tmp_path / "a.db", tmp_path / "raw")
    try:
        fields = {"origin": {"value": {"country": "IR", "name": "بندرعباس"}},
                  "destination": {"value": {"country": "TR", "name": "مرسین"}},
                  "commodity": {"value": "گرانول"}, "quantity_t": {"value": 500}}
        _opp(store, "OPP-A", 0.8, "direct", fields)
        _opp(store, "OPP-B", 0.2, "human_review", fields)          # below min score
        foreign = {"origin": {"value": {"country": "CN", "name": "شانگهای"}},
                   "destination": {"value": {"country": "TR", "name": "مرسین"}}}
        _opp(store, "OPP-C", 0.9, "direct", foreign)                # not Iran-related
        url = f"http://127.0.0.1:{srv.server_port}/hook"
        alerts.save_settings(store, {"enabled": True, "min_score": 0.4, "iran_only": True,
                                     "webhook_url": url, "webhook_secret": "s3cret"})
        cands = alerts.candidates(store, {}, dt.datetime(2026, 12, 9, 12, tzinfo=dt.timezone.utc))
        assert [c["opp_id"] for c in cands] == ["OPP-A"]
        res = alerts.run(store, {}, now=dt.datetime(2026, 12, 9, 12, tzinfo=dt.timezone.utc), retries=1)
        assert res["sent"] == 1 and res["failed"] == 0
        body, sig = got[0]
        assert sig == "sha256=" + hm.new(b"s3cret", body, hl.sha256).hexdigest()
        assert json.loads(body)["opp_id"] == "OPP-A"
        again = alerts.run(store, {}, now=dt.datetime(2026, 12, 9, 12, tzinfo=dt.timezone.utc), retries=1)
        assert again["candidates"] == 0 and len(got) == 1        # never sent twice
        store.db.execute("INSERT INTO feedback(opp_id, label, reviewer, created_at) VALUES('OPP-A','VALID_CURRENT','t',?)",
                         ("2026-12-09T12:30:00",))
        store.db.commit()
        conf = alerts.run(store, {}, now=dt.datetime(2026, 12, 9, 13, tzinfo=dt.timezone.utc), retries=1)
        assert conf["sent"] == 1 and json.loads(got[1][0])["kind"] == "confirmed"
        assert alerts.run(store, {}, now=dt.datetime(2026, 12, 9, 14, tzinfo=dt.timezone.utc), retries=1)["sent"] == 0
        assert alerts.test_channel(store, {}, "webhook")["ok"] is True
        assert alerts.in_quiet_hours(dt.datetime(2026, 12, 9, 20, tzinfo=dt.timezone.utc), [23, 7]) is True
    finally:
        srv.shutdown()
        srv.server_close()
        store.close()


def test_metrics_from_feedback(tmp_path):
    from freightmvp import metrics
    store = Store(tmp_path / "m.db", tmp_path / "raw")
    fields = {"origin": {"value": {"country": "IR"}}, "destination": {"value": {"country": "TR"}}}
    for i, (score, label) in enumerate([(0.9, "VALID_CURRENT"), (0.8, "FAKE"), (0.7, "WON"), (0.3, None)]):
        _opp(store, f"OPP-{i}", score, "direct", fields, created=f"2026-12-09 0{i + 1}:00:00")
        if label:
            store.db.execute("INSERT INTO feedback(opp_id, label, reviewer, created_at) VALUES(?,?,?,?)",
                             (f"OPP-{i}", label, "t", "2026-12-09T10:00:00"))
    store.db.commit()
    res = metrics.compute(store, dt.date(2026, 12, 9))
    m = res["metrics"]
    assert m["precision_at_20"] == 2 / 4 and m["precision_n"] == 4
    assert abs(m["fake_rate_direct"] - 1 / 3) < 1e-9
    assert m["calibration_brier"] is not None and 0 <= m["calibration_brier"] <= 1
    assert abs(m["conversion_rate"] - 1 / 2) < 1e-9       # WON / (VALID_CURRENT, WON)
    out = metrics.write(res, tmp_path / "metrics.md")
    assert "Precision@20" in out.read_text(encoding="utf-8")
    store.close()


def test_pipeline_llm_switch_from_store(tmp_path):
    from freightmvp.pipeline import Pipeline
    store = Store(tmp_path / "p.db", tmp_path / "raw")
    cfg = {"llm": {"enabled": True, "base_url": "http://127.0.0.1:9/v1", "model": "test-model",
                    "api_key_env": "FREIGHT_NO_SUCH_KEY"}}
    pipe = Pipeline(cfg, store, None)
    assert pipe.llm is not None and "test-model" in pipe.model_version
    store.set_meta("llm_enabled", "0")            # the app switch wins over config.yaml
    assert Pipeline(cfg, store, None).llm is None
    store.set_meta("llm_enabled", "1")
    assert Pipeline(cfg, store, None).llm is not None
    assert Pipeline({"llm": {"enabled": True}}, store, None).llm is None   # no endpoint: rules only
    store.close()


def test_llm_check_states():
    from freightmvp.llm_check import check, report, status_of
    assert status_of(200, '{"choices":[]}')[0] == "ready"
    assert status_of(403, '{"error":{"code":"region_not_supported"}}')[0] == "region_blocked"
    assert status_of(401, '{"error":{"code":"invalid_api_key"}}')[0] == "bad_key"
    assert status_of(429, "")[0] == "quota" and status_of(0, "Timeout")[0] == "offline"
    # no key in the environment -> bad_key without any network call
    res = check({"base_url": "https://example.test/api/v1", "model": "m", "api_key_env": "FREIGHT_NO_SUCH_KEY"})
    assert res["state"] == "bad_key" and res["has_key"] is False
    assert "MISSING" in report(res)
    res = check({"model": "m"})
    assert res["state"] == "error" and "base_url" in res["reason"]


def test_lambda_estimator_and_interval():
    from freightmvp.schedule import interval_s, lambda_hat, priority_now
    lam = lambda_hat(100, 5, 10.0)          # 5 changes seen in 1000 visit-hours
    assert 0.004 < lam < 0.007
    assert 3600 < interval_s(lam, 0.05) < 86400
    lam_fast = lambda_hat(20, 19, 1.0)      # changes almost every visit
    assert lam_fast > 2 and interval_s(lam_fast, 0.05) < 120
    assert interval_s(100.0, 0.05) == 60
    assert interval_s(0.0) == 86400 and interval_s(1000.0) == 60
    assert lambda_hat(0, 0, 10.0) is None
    assert priority_now(1.0, 0.1, 0) == 0 and priority_now(1.0, 0.1, 10_000_000) > 0.9


def test_schedule_rebuild_and_due(tmp_path):
    from freightmvp import schedule
    store = Store(tmp_path / "s.db", tmp_path / "raw")
    url = "https://example.test/tenders"
    t0 = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    for i in range(10):
        store.db.execute("INSERT INTO fetch_log(url, source_id, visited_at, changed) VALUES(?,?,?,?)",
                         (url, "src_a", (t0 + dt.timedelta(hours=6 * i)).isoformat(), 1 if i in (3, 7) else 0))
    store.db.commit()
    reg = {"node": "outside", "sources": [{"id": "src_a", "tier": "A", "node": "any", "urls": [url]}]}
    cfg = {"schedule": {"p": 0.05, "dt_min_s": 60, "dt_max_s": 86400, "ewma_alpha": 0.5}}
    now = t0 + dt.timedelta(hours=6 * 10)
    rows = schedule.rebuild(store, cfg, reg, now)
    row = [r for r in rows if r["url"] == url][0]
    assert row["n_visits"] == 10 and row["n_changes"] == 2
    assert 0 < row["lambda_hat"] < 1 and 60 <= row["interval_s"] <= 86400
    assert [r["url"] for r in schedule.due(store, now)] == [url]
    assert schedule.due(store, t0) == []
    store.close()


def test_source_audit_verdicts(tmp_path):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from freightmvp import source_audit

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                body, code = b"User-agent: *\nDisallow: /private\n", 200
                self.send_response(code)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            elif self.path == "/ok":
                body, code = "<html><body>فهرست مناقصات حمل</body></html>".encode(), 200
            elif self.path == "/blocked":
                body, code = "دسترسی از خارج از کشور مجاز نیست".encode(), 403
            else:
                body, code = b"not found", 404
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("ETag", 'W/"1"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        import requests
        s = requests.Session()
        good = source_audit.check(s, base + "/ok", timeout=5)
        assert good["verdict"] == "ok" and good["robots"] == "allowed"
        assert good["conditional"] == "etag" and good["http_status"] == 200
        bad = source_audit.check(s, base + "/blocked", timeout=5)
        assert bad["verdict"] == "geo_blocked" and bad["geo_blocked"] is True
        missing = source_audit.check(s, base + "/nope", timeout=5)
        assert missing["verdict"] == "blocked" and missing["http_status"] == 404
        store = Store(tmp_path / "a.db", tmp_path / "raw")
        reg = {"node": "outside", "sources": [{"id": "x", "tier": "A", "node": "any", "urls": [base + "/ok"]}]}
        rows = source_audit.audit(store, reg, node="outside", timeout=5)
        source_audit.save(store, rows, "outside")
        latest = source_audit.latest(store, "outside")
        assert len(latest) == 1 and latest[0]["verdict"] == "ok" and latest[0]["source_id"] == "x"
        store.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_market_catalog_has_one_operational_engine():
    """The tool list must stay honest: one selected engine, and it must be installed here."""
    from freightmvp import markets
    ids = [t["id"] for t in markets.TOOLS]
    assert len(ids) == len(set(ids))
    selected = [t for t in markets.TOOLS if t["verdict"] == "selected"]
    assert len(selected) == 1 and selected[0]["license"] == "MIT"
    assert markets.SELECTED == selected[0]["id"]
    for t in markets.TOOLS:
        assert {"id", "name", "kind", "license", "verdict", "role"} <= set(t)
    assert any(h["id"] == "codal_search_api" for h in markets.HOST_PROBES)


def test_monthly_targets_pick_new_excel_letters_only():
    from freightmvp.markets import monthly_targets
    letters = [
        {"tracing_no": 3, "sent": "2026-12-01", "excel_url": "https://cdn.codal.ir/a.xls"},
        {"tracing_no": 2, "sent": "2026-11-01", "excel_url": "https://cdn.codal.ir/b.xls"},
        {"tracing_no": 1, "sent": "2026-10-01", "excel_url": None},          # HTML only: skip
        {"tracing_no": 2, "sent": "2026-11-01", "excel_url": "https://cdn.codal.ir/dup.xls"},
        {"tracing_no": 4, "sent": "2026-09-01", "excel_url": "https://cdn.codal.ir/old.xls"},
    ]
    got = [x["tracing_no"] for x in monthly_targets(letters, done={"4"})]
    assert got == [3, 2]                              # newest first, no duplicate, stored/HTML dropped


def test_probe_host_reads_a_real_answer(tmp_path):
    """A JSON endpoint counts, an HTML block page does not, and 403 is a geo-block."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from freightmvp import markets

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api":
                body, code, ctype = b'{"Letters": []}', 200, "application/json"
            elif self.path == "/login":
                body, code, ctype = b"<html>login</html>", 200, "text/html"
            else:
                body, code, ctype = b"no", 403, "text/html"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        assert markets.probe_host(base + "/api", timeout=5, expect="json")["verdict"] == "ok"
        not_json = markets.probe_host(base + "/login", timeout=5, expect="json")
        assert not_json["verdict"] == "blocked" and not_json["http_status"] == 200
        assert markets.probe_host(base + "/x", timeout=5)["verdict"] == "geo_blocked"
    finally:
        srv.shutdown()
        srv.server_close()


def test_probe_lib_cannot_hang_the_probe():
    from freightmvp import markets
    res = markets.probe_lib("slow", "import time; time.sleep(30)", timeout=1)
    assert res["verdict"] == "timeout" and res["ms"] < 5000
    assert markets.probe_lib("ok", "print('42')", timeout=20)["verdict"] == "ok"


def test_market_report_names_the_decision(tmp_path):
    from freightmvp import markets
    res = {"checked_at": "2026-12-09T00:00:00Z", "node": "outside",
           "hosts": [{"id": "codal_site", "url": "https://www.codal.ir", "verdict": "error",
                      "http_status": None, "ms": 10, "bytes": 0, "error": "ConnectTimeout"}],
           "libs": [{"tool": "alilnvest", "verdict": "ok", "ms": 12, "detail": "1.9.0"}]}
    md = markets.report(res)
    assert "Alilnvest-Codal" in md and "codal-sync" in md
    assert "https://www.codal.ir" in md and "ConnectTimeout" in md
    assert "گزارش ماهانه باید روی گره داخل ایران" in md


def test_tg_archive_hook_and_report(tmp_path):
    from freightmvp import tg_report
    con = tg_connect(tmp_path / "t.db")
    fake = FakeTelegramWeb()
    ch = fake.add("testbar", [1, 2, 3])
    ch["posts"][3]["html"] = FREIGHT_TXT
    tg_import_channels(con, [{"link": "@testbar", "name": "بار آزمایشی"}])
    s = _tg_fast(con)
    con.close()
    pages = []
    TgRunner(tmp_path / "t.db", s, tg_make_classifier(gaz()), log=lambda m: None, web_session=fake,
             sleep=lambda x: None, archive=lambda url, html: pages.append((url, len(html)))).run("full", None, "web")
    assert pages and all(u.startswith("https://t.me/s/testbar") for u, _ in pages) and all(n > 0 for _, n in pages)
    con = tg_connect(tmp_path / "t.db")
    rows = tg_report.channel_stats(con, window_h=100000)
    r = [x for x in rows if x["username"] == "testbar"][0]
    assert r["posts"] == 3 and r["freight"] == 1 and r["status"] == "ok"
    assert abs(r["ad_rate"] - 1 / 3) < 1e-9 and r["latency_recent_min"] >= 0
    out = tmp_path / "rep.md"
    res = tg_report.write(rows, out, window_h=100000)
    assert res["posts"] == 3 and res["freight"] == 1 and out.exists() and (tmp_path / "rep.json").exists()
    assert "@testbar" in out.read_text(encoding="utf-8")
    assert r["role"] == "primary" and r["rank"] == 1 and r["role_fa"] == "کانال اصلی"


def test_tg_channel_role_and_rank(tmp_path):
    from freightmvp.telegram import tg_channel_rank_key, tg_channel_role
    board = {"ch_id": 2, "row_no": 2, "name": "اعلام بار جاده‌ای", "category": "اعلام بار جاده‌ای", "n_freight": 0}
    board2 = {"ch_id": 3, "row_no": 3, "name": "Loads USA", "category": "لودبورد آمریکا", "n_freight": 50}
    primary = {"ch_id": 1, "row_no": 1, "name": "بارگستر", "category": "شرکت حمل و نقل", "n_freight": 55}
    news = {"ch_id": 4, "row_no": 4, "name": "تین نیوز", "category": "خبری", "n_freight": 0}
    assert tg_channel_role(board) == "load_board" and tg_channel_role(board2) == "load_board" and tg_channel_role(primary) == "primary"
    assert tg_channel_role(news) == "primary"
    order = sorted([board, board2, primary, news], key=tg_channel_rank_key)
    assert [c["ch_id"] for c in order] == [1, 4, 3, 2]
