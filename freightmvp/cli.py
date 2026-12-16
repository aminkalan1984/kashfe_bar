"""Command line interface.

  python -m freightmvp init
  python -m freightmvp import --source tg_channels --file result.json
  python -m freightmvp collect [--source codal]
  python -m freightmvp load-orgs --file orgs.csv
  python -m freightmvp load-sanctions --list ofac --file sdn.csv
  python -m freightmvp process
  python -m freightmvp queue
  python -m freightmvp label OPP-... VALID_CURRENT --reviewer ali --notes "تماس با شماره رسمی"
  python -m freightmvp report
  python -m freightmvp audit-verify
  python -m freightmvp decay --factor 0.98
  python -m freightmvp label-sample --n 500 [--prefill] [--exclude labeling/*/tasks.jsonl]
  python -m freightmvp label-eval --gold gold_batch_ali.json [--gold more.json]
  python -m freightmvp label-agree --a gold_ali.json --b gold_sara.json
  python -m freightmvp codal-inspect --file report.xls
  python -m freightmvp import-codal-monthly --file report.xls --symbol فولاد [--company ...] [--period-end 1405/08/30]
  python -m freightmvp codal-monthly [--limit 20]
  python -m freightmvp label-split --gold gold_*.json
  python -m freightmvp label-eval --gold gold_*.json --split tune|holdout|all --extractor rules|hybrid|llm
  python -m freightmvp llm-try --text "..."
  python -m freightmvp import-shipments --file shipments.csv --source customs
  python -m freightmvp leadtime --horizon 180 [--codal-monthly-outcome] [--sources codal,ime]
  python -m freightmvp review [--port 8765]
  python -m freightmvp app [--port 8780] [--open]          # سامانه کشف بار هوشمند (web UI)
  python -m freightmvp tg-import --file channels.xlsx
  python -m freightmvp tg-collect --mode full|update [--channels asanbar,bargostar] [--method auto|web|api]
  python -m freightmvp tg-export [--out file.xlsx] [--from 1405/09/01] [--to ...] [--freight-only]
  python -m freightmvp tg-login | tg-status
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import re
import sys
from pathlib import Path

import yaml

from .adapters import ADAPTERS, decode, load_ofac_sdn_csv, load_un_consolidated_xml
from .extract import Gazetteer
from . import alerts, codal_monthly, labeling, leadtime, llm, llm_check, markets, metrics, schedule, source_audit
from .adapters import jalali_or_iso
from .normalize import fold
from .pipeline import Pipeline
from .report import build_report
from .score import ROUTE_FA
from .store import Store, utcnow


def load_cfg(path: str) -> tuple[dict, Path]:
    p = Path(path).resolve()
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    data_dir = os.environ.get("FREIGHT_DATA_DIR")
    if data_dir:
        d = Path(data_dir).resolve()
        cfg["paths"]["db"] = str(d / "freight.db")
        cfg["paths"]["raw_dir"] = str(d / "raw")
        if "llm" in cfg:
            cfg["llm"]["cache"] = str(d / "llm_cache.db")
    return cfg, p.parent


def _open(cfg: dict, root: Path) -> tuple[Store, Pipeline]:
    P = cfg["paths"]
    store = Store(root / P["db"], root / P["raw_dir"])
    return store, Pipeline(cfg, store, Gazetteer(root / P["gazetteer"]))


def _src_cfg(cfg: dict, sid: str) -> dict:
    for s in cfg["sources"]:
        if s["id"] == sid:
            return s
    sys.exit(f"source '{sid}' not in config.yaml")


def cmd_init(cfg, root, a):
    store, _ = _open(cfg, root)
    for s in cfg["sources"]:
        store.upsert_source(s["id"], s.get("name", s["id"]), s["tier"], s["adapter"], s["alpha0"], s["beta0"])
    store.audit("cli", "init_sources", {"n": len(cfg["sources"])})
    print(f"initialised {len(cfg['sources'])} sources -> {root / cfg['paths']['db']}")


def cmd_import(cfg, root, a):
    store, pipe = _open(cfg, root)
    src = dict(_src_cfg(cfg, a.source))
    if a.published_at:
        src["published_at"] = a.published_at
    if a.url:
        src["doc_url"] = a.url
    ad = ADAPTERS[a.adapter or src["adapter"]]
    body = Path(a.file).read_bytes()
    ext = Path(a.file).suffix.lstrip(".") or "bin"
    sid = store.save_snapshot(a.source, f"file://{Path(a.file).name}", body, ext=ext)
    items = ad["parse"](body, src, a.file)
    print(a.source, pipe.ingest(a.source, items, sid))


def cmd_collect(cfg, root, a):
    from .fetch import Fetcher, RateLimited
    store, pipe = _open(cfg, root)
    f = Fetcher(store, cfg["fetch"])
    for s in cfg["sources"]:
        if not s.get("online") or (a.source and s["id"] != a.source):
            continue
        ad = ADAPTERS[s["adapter"]]
        try:
            ids = ad["collect"](f, s)
        except RateLimited as e:
            print(f"{s['id']}: {e}")
            continue
        for sid in ids:
            row = store.snapshot(sid)
            print(s["id"], row["url"], pipe.ingest(s["id"], ad["parse"](store.read_snapshot(sid), s, row["url"]), sid))
        if not ids:
            print(f"{s['id']}: nothing new")


def cmd_load_orgs(cfg, root, a):
    """CSV columns: national_id, name, listed_codal, codal_symbol, official_phones (;-separated),
    official_emails (;-separated), official_domain, source."""
    store, _ = _open(cfg, root)
    n = 0
    for r in csv.DictReader(io.StringIO(decode(Path(a.file).read_bytes()))):
        store.db.execute(
            "INSERT OR REPLACE INTO organizations(national_id, name, name_norm, listed_codal, codal_symbol, official_phones,"
            " official_emails, official_domain, source) VALUES(?,?,?,?,?,?,?,?,?)",
            (r.get("national_id") or None, r["name"], fold(r["name"]), int(r.get("listed_codal") or 0), r.get("codal_symbol"),
             r.get("official_phones"), (r.get("official_emails") or "").lower(), (r.get("official_domain") or "").lower(),
             r.get("source") or Path(a.file).name))
        n += 1
    store.db.commit()
    store.audit("cli", "load_orgs", {"file": Path(a.file).name, "rows": n})
    print(f"loaded {n} organizations")


def cmd_load_sanctions(cfg, root, a):
    store, _ = _open(cfg, root)
    body = Path(a.file).read_bytes()
    rows = load_ofac_sdn_csv(body, a.programs.split(",") if a.programs else None) if a.list == "ofac" else load_un_consolidated_xml(body)
    name = rows[0]["list_name"] if rows else a.list
    store.db.execute("DELETE FROM sanctions WHERE list_name=?", (name,))
    store.db.executemany("INSERT INTO sanctions(list_name, name, name_norm, kind, ref, loaded_at) VALUES(?,?,?,?,?,?)",
                         [(r["list_name"], r["name"], fold(r["name"]), r["kind"], r["ref"], utcnow()) for r in rows])
    store.db.commit()
    store.audit("cli", "load_sanctions", {"list": name, "rows": len(rows), "file": Path(a.file).name})
    print(f"loaded {len(rows)} names from {name}")


def _date_arg(a) -> dt.date:
    return dt.date.fromisoformat(a.date) if getattr(a, "date", None) else dt.date.today()


def cmd_process(cfg, root, a):
    _, pipe = _open(cfg, root)
    now = _date_arg(a)
    print("opportunities:", pipe.build_opportunities())
    print("scoring:", pipe.score(now))
    print("forecast entities:", pipe.propensity(now))


def cmd_queue(cfg, root, a):
    store, _ = _open(cfg, root)
    rows = store.db.execute("SELECT opp_id, score, p_valid, route, explanation FROM opportunities WHERE status='open'"
                            " AND route IN ('human_review','legal_review','audit_sample') ORDER BY route, score DESC").fetchall()
    for r in rows:
        print(f"{r['opp_id']}  {ROUTE_FA.get(r['route'])}  score={r['score']:.3f}  P={r['p_valid']:.2f}\n    {r['explanation']}")
    print(f"{len(rows)} item(s) in queue")


def cmd_label(cfg, root, a):
    _, pipe = _open(cfg, root)
    pipe.label(a.opp_id, a.label, a.reviewer, a.notes or "")
    print("recorded; run `process` to rescore")


def cmd_report(cfg, root, a):
    store, _ = _open(cfg, root)
    out = build_report(store, cfg, a.out or (root / cfg["paths"]["report"]), _date_arg(a))
    print(f"report -> {out}")


def cmd_audit(cfg, root, a):
    store, _ = _open(cfg, root)
    ok, n, bad = store.verify_audit()
    bad_snaps = []
    for r in store.db.execute("SELECT snapshot_id FROM snapshots"):
        try:
            store.read_snapshot(r["snapshot_id"])
        except (ValueError, FileNotFoundError):
            bad_snaps.append(r["snapshot_id"])
    print(f"audit chain: {'OK' if ok else 'BROKEN at entry ' + str(bad)} ({n} entries); "
          f"raw snapshots altered or missing: {bad_snaps or 'none'}")
    sys.exit(0 if ok and not bad_snaps else 1)


def cmd_decay(cfg, root, a):
    _, pipe = _open(cfg, root)
    pipe.decay(a.factor)
    print(f"decayed observed counts by {a.factor}")


def _doc_ids(paths: list) -> set:
    ids = set()
    for p in paths or []:
        txt = Path(p).read_text(encoding="utf-8")
        if p.endswith(".jsonl"):
            ids |= {json.loads(x)["doc_id"] for x in txt.splitlines() if x.strip()}
        else:
            ids |= {x["doc_id"] for x in json.loads(txt).get("labels", [])}
    return ids


def cmd_label_sample(cfg, root, a):
    store, pipe = _open(cfg, root)
    out = labeling.sample_batch(store, pipe.gaz, root / cfg["paths"]["gazetteer"], a.out or (root / "labeling"),
                                n=a.n, kinds=tuple(a.kinds.split(",")), seed=a.seed, uncertain_share=a.uncertain,
                                min_per_stratum=a.min_stratum, exclude=_doc_ids(a.exclude), prefill=a.prefill,
                                name=a.name)
    m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    print(f"batch {m['batch_id']}: {m['n']} documents from a pool of {m['pool']} "
          f"({m['uncertain_picked']} uncertain) -> {out / 'label.html'}")


def _llm(cfg, root, pipe):
    c = cfg.get("llm", {})
    try:
        return llm.build_extractor(c, pipe.gaz, root / c.get("cache", "data/llm_cache.db"))
    except ValueError as e:
        sys.exit(str(e))


def cmd_label_eval(cfg, root, a):
    _, pipe = _open(cfg, root)
    gold = labeling.load_gold(a.gold)
    lc = cfg.get("labeling", {})
    ext = _llm(cfg, root, pipe) if a.extractor != "rules" else None
    res = labeling.evaluate(gold, pipe.gaz, n_boot=a.boot, extractor=ext, mode=a.extractor, split=a.split,
                            holdout_share=lc.get("holdout_share", 0.2), salt=lc.get("split_salt", "freight-gold-v1"))
    fp = labeling.rules_fingerprint(root / cfg["paths"]["gazetteer"]) + (f"+{ext.model_id}" if ext else "")
    out = labeling.write_eval(res, a.out or (root / "labeling" / "eval" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")),
                              fp, a.gold, None if a.no_history else root / "labeling" / "eval_history.csv",
                              show_errors=a.split != "holdout" or a.show_holdout_errors)
    km = res["key_micro"]["f1"]
    print(f"{res['n_docs']} documents · key-field F1 {km if km is None else round(km, 3)} · "
          f"macro-F1 {res['classes']['macro_f1'] if res['classes']['macro_f1'] is None else round(res['classes']['macro_f1'], 3)}"
          f" · acceptance {'PASS' if all(res['acceptance'].values()) else 'FAIL'} -> {out}")


def cmd_label_split(cfg, root, a):
    lc = cfg.get("labeling", {})
    gold = labeling.load_gold(a.gold)
    s = labeling.split_summary(gold, lc.get("holdout_share", 0.2), lc.get("split_salt", "freight-gold-v1"))
    for k in ("tune", "holdout"):
        print(f"{k}: {s[k]['n']} documents · " + ", ".join(f"{c}={n}" for c, n in sorted(s[k]["classes"].items(), key=str)))


def _llm_msg(body: str) -> str:
    try:
        err = (json.loads(body or "{}") or {}).get("error") or ""
        return str(err.get("message") if isinstance(err, dict) else err)[:400]
    except ValueError:
        return (body or "")[:200]


def _llm_config_set(path: str, model: str) -> None:
    """Set llm.model and llm.enabled: true in config.yaml, keeping its comments."""
    p = Path(path)
    lines = p.read_text(encoding="utf-8").splitlines()
    out, in_llm = [], False
    for ln in lines:
        if ln.startswith("llm:"):
            in_llm = True
            out.append(ln)
            continue
        if in_llm and ln and not ln[0].isspace() and not ln.startswith("#"):
            in_llm = False
        if in_llm and re.match(r"^  enabled:\s", ln):
            ln = re.sub(r"^(  enabled:\s*)\S+", r"\1true", ln)
        elif in_llm and re.match(r"^  model:\s", ln):
            ln = re.sub(r"^(  model:\s*)\S+", lambda m: m.group(1) + model, ln)
        out.append(ln)
    p.write_text("\n".join(out) + "\n", encoding="utf-8")


def cmd_llm_check(cfg, root, a):
    """Test the model (or all llm.candidates), then switch the LLM on with the first ready one."""
    if a.model:
        res = llm_check.check(cfg.get("llm", {}), a.model, a.text)
        batch = {"results": [res], "pick": res if res["state"] == "ready" else None}
    else:
        batch = llm_check.check_all(cfg.get("llm", {}), None, a.text)
    pick = batch["pick"]
    shown = pick or (batch["results"][0] if batch["results"] else {})
    store, _ = _open(cfg, root)
    store.set_meta("llm_last_check", json.dumps({
        "base_url": shown.get("base_url"), "model": shown.get("model"), "has_key": shown.get("has_key"),
        "state": shown.get("state"), "reason": shown.get("reason"), "probe_status": shown.get("probe_status"),
        "models_status": shown.get("models_status"), "model_listed": shown.get("model_listed"),
        "message": _llm_msg(shown.get("probe_body") or ""), "checked_at": utcnow()}, ensure_ascii=False))
    if pick:
        store.set_meta("llm_enabled", "1")
    store.close()
    if not batch["results"]:
        print("no model to test: set llm.model or llm.candidates in config.yaml")
        sys.exit(2)
    for r in batch["results"]:
        print(llm_check.report(r))
        print()
    if pick:
        if not a.model:
            _llm_config_set(a.config, pick["model"])
            print(f"LLM is ON with model {pick['model']}. config.yaml updated and llm_enabled set to 1.")
        else:
            print(f"model {pick['model']} works; run llm-check without --model to switch the LLM on")
        sys.exit(0)
    print("no tested model is ready; the LLM stays off")
    sys.exit(2)


def cmd_llm_try(cfg, root, a):
    from .extract import extract, validate_fields
    from .normalize import normalize_text
    _, pipe = _open(cfg, root)
    ext = _llm(cfg, root, pipe)
    text = a.text if a.text else Path(a.file).read_text(encoding="utf-8")
    norm, idx = normalize_text(text)
    rules, _ = validate_fields(norm, idx, extract(norm, None, pipe.gaz))
    fields, log, cls = ext.apply(norm, rules, None, "hybrid")
    print("llm class:", cls)
    for k, v in fields.items():
        items = v if isinstance(v, list) else [v]
        print(f"  {k}: {[i['value'] for i in items]}  ({items[0]['method']}, «{items[0]['text']}»)")
    for x in log:
        print("  log:", x)
    print("stats:", ext.stats)


def cmd_import_shipments(cfg, root, a):
    store, _ = _open(cfg, root)
    n, skipped = leadtime.import_shipments(store, Path(a.file).read_bytes(), a.source)
    print(f"imported {n} shipment(s), skipped {skipped} row(s) without entity or date")


def cmd_leadtime(cfg, root, a):
    store, _ = _open(cfg, root)
    db = store.db
    orgs = leadtime.lt_orgs(db)
    outcomes = leadtime.load_outcomes(db, orgs, codal_monthly=a.codal_monthly_outcome)
    events = leadtime.load_events(db, orgs, types=set(a.types.split(",")) if a.types else None,
                                  sources=set(a.sources.split(",")) if a.sources else None,
                                  skip_codal_monthly=a.codal_monthly_outcome)
    if not outcomes:
        sys.exit("no shipment outcomes: run import-shipments, or use --codal-monthly-outcome")
    until = dt.date.fromisoformat(a.until) if a.until else None
    rows, detail = leadtime.entity_analysis(events, outcomes, a.horizon, until, controls=a.controls, seed=a.seed,
                                            min_n=a.min_n)
    dates = [s[0] for v in outcomes.values() for s in v] + [e["t0"] for e in events]
    agg = leadtime.aggregate_analysis(events, outcomes, until or max(s[0] for v in outcomes.values() for s in v),
                                      min(dates), direction=a.direction, maxlag=a.lags)
    params = {"horizon": a.horizon, "controls": a.controls, "min_n": a.min_n, "alpha": 0.05, "min_lift": 1.2,
              "until": str(until or max(s[0] for v in outcomes.values() for s in v)),
              "outcome_desc": "جدول shipments" + (" + صادرات و واردات گزارش ماهانه کدال (رویدادهای خود گزارش ماهانه کنار گذاشته شدند)"
                                                  if a.codal_monthly_outcome else "")}
    out = leadtime.write_leadtime(rows, detail, agg, a.out or (root / "out" / "leadtime" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")), params)
    store.audit("leadtime", "run", {k: v for k, v in params.items() if k != "outcome_desc"})
    for r in rows:
        print(f"{r['event_type']:<28} n={r['n_evaluable']:<4} lift={r['lift'] if r['lift'] is None else round(r['lift'], 2)} "
              f"median={r['lead_median']}d -> {r['verdict']}")
    print(f"report -> {out}")


def _registry(cfg: dict, root: Path) -> dict:
    p = root / cfg.get("audit", {}).get("registry", "data/source_registry.yaml")
    return source_audit.load_registry(p) if p.exists() else {"node": "outside", "sources": []}


def cmd_source_audit(cfg, root, a):
    store, _ = _open(cfg, root)
    reg = _registry(cfg, root)
    node = a.node or reg.get("node", "outside")
    acfg = cfg.get("audit", {})
    rows = source_audit.audit(store, reg, node=node, ua=acfg.get("user_agent", source_audit.UA),
                              timeout=a.timeout, only=a.source, proxy=cfg.get("fetch", {}).get("proxy"))
    if not rows:
        sys.exit("no registry entries to audit; check audit.registry in config.yaml")
    source_audit.save(store, rows, node)
    for r in rows:
        print(f"{r['verdict']:<13} {r['http_status'] if r['http_status'] is not None else '-':>3} {r['url']}"
              f"{('  ' + r['error'][:70]) if r['error'] else ''}")
    counts: dict = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print(f"node={node}: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))


def cmd_source_access(cfg, root, a):
    store, _ = _open(cfg, root)
    reg = _registry(cfg, root)
    node = a.node or reg.get("node", "outside")
    rows = source_audit.latest(store, node)
    for r in rows:
        print(f"{(r['source_id'] or ''):<16} {r['verdict']:<13} robots={r['robots'] or '-':<10} "
              f"cond={r['conditional']:<17} {r['url']}")
    print(f"{len(rows)} URL(s) audited from node={node}")


def cmd_schedule(cfg, root, a):
    store, _ = _open(cfg, root)
    now = dt.datetime.fromisoformat(a.now) if a.now else dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    rows = schedule.rebuild(store, cfg, _registry(cfg, root), now)
    for r in sorted(rows, key=lambda x: (x["blocked"] is not None, -x["priority"]))[:a.limit]:
        every = r["interval_s"] / 60
        print(f"{r['source_id']:<16} n={r['n_visits']:<3} x={r['n_changes']:<3} λ={r['lambda_hat']:.3f}/h "
              f"every={every:>6.1f}min prio={r['priority']:.2f} due={r['due_at'][:16]} "
              f"{('BLOCKED:' + r['blocked']) if r['blocked'] else ''}")
    print(f"{len(rows)} URL(s) scheduled; {len(schedule.due(store, now))} due now")


def cmd_crawl_due(cfg, root, a):
    from .fetch import Fetcher, RateLimited
    store, pipe = _open(cfg, root)
    now = dt.datetime.fromisoformat(a.now) if a.now else dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    reg = _registry(cfg, root)
    schedule.rebuild(store, cfg, reg, now)
    online = {s["id"]: s for s in cfg["sources"] if s.get("online") and ADAPTERS.get(s["adapter"], {}).get("collect")}
    todo, seen = [], set()
    for row in schedule.due(store, now):
        s = online.get(row["source_id"])
        if s and s["id"] not in seen:
            seen.add(s["id"])
            todo.append(s)
        if len(todo) >= a.limit:
            break
    if not todo:
        blocked = [r for r in schedule.plan(store, now) if r["blocked"]]
        print(f"nothing due from this node ({len(blocked)} URL(s) blocked by the access audit: "
              + ", ".join(sorted({r['source_id'] or r['url'] for r in blocked})) + ")")
        return
    f = Fetcher(store, cfg["fetch"])
    for s in todo:
        ad = ADAPTERS[s["adapter"]]
        try:
            ids = ad["collect"](f, s)
        except RateLimited as e:
            print(f"{s['id']}: {e}")
            continue
        for sid in ids:
            row = store.snapshot(sid)
            print(s["id"], row["url"], pipe.ingest(s["id"], ad["parse"](store.read_snapshot(sid), s, row["url"]), sid))
        if not ids:
            print(f"{s['id']}: nothing new")
    schedule.rebuild(store, cfg, reg, now)


def cmd_alerts(cfg, root, a):
    store, _ = _open(cfg, root)
    res = alerts.run(store, cfg.get("alerts") or {})
    if res.get("error"):
        print("error:", res["error"])
    print(f"enabled={res['enabled']} candidates={res['candidates']} sent={res['sent']} failed={res['failed']}")
    for c in res["channels"]:
        print(f"  {c['channel']:<9} {c['status']:<7} {c['error'] or ''}")


def cmd_alerts_test(cfg, root, a):
    store, _ = _open(cfg, root)
    res = alerts.test_channel(store, cfg.get("alerts") or {}, a.channel)
    print(("ok: " if res["ok"] else "failed: ") + (res.get("error") or "پیام آزمایشی ارسال شد"))
    sys.exit(0 if res["ok"] else 1)


def cmd_metrics(cfg, root, a):
    store, _ = _open(cfg, root)
    day = dt.date.fromisoformat(a.date) if a.date else dt.date.today()
    res = metrics.compute(store, day, root)
    out = metrics.write(res, a.out or (root / "out" / "metrics" / day.isoformat() / "metrics.md"))
    for k in ("precision_at_20", "discovery_latency_median_h", "fake_rate_direct", "calibration_brier",
              "calibration_ece", "conversion_rate"):
        v = res["metrics"].get(k)
        print(f"{k:<28} {('—' if v is None else (round(v, 3) if isinstance(v, float) else v))}")
    for w in res.get("warnings") or []:
        print("  warning:", w)
    print("report ->", out)


def cmd_review(cfg, root, a):
    from . import review
    store, pipe = _open(cfg, root)
    if a.host not in ("127.0.0.1", "localhost", "::1"):
        print("warning: the review app has no login; expose it only on a trusted network")
    srv, _ = review.make_server(pipe, store, a.host, a.port)
    print(f"review queue -> http://{a.host}:{a.port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        store.close()


def cmd_app(cfg, root, a):
    from .app import run_app
    run_app(cfg, root, a.host, a.port, a.open, not a.no_review, tuple(a.allow_host or ()))


def _tg_app(cfg, root):
    from .app import FreightApp
    return FreightApp(cfg, root)


def cmd_tg_import(cfg, root, a):
    from .telegram import tg_connect, tg_import_channels, tg_read_channel_file
    app = _tg_app(cfg, root)
    con = tg_connect(app.db_path)
    p = Path(a.file)
    st = tg_import_channels(con, tg_read_channel_file(p.read_bytes(), p.name))
    print(f"added {st['added']}, updated {st['updated']}, invalid {len(st['invalid'])} of {st['total']}")
    for x in st["invalid"]:
        print("  invalid:", x)


def cmd_tg_collect(cfg, root, a):
    from .telegram import tg_connect
    app = _tg_app(cfg, root)
    ids = None
    if a.channels or a.top:
        con = tg_connect(app.db_path)
        if a.top:
            ids = [r["ch_id"] for r in con.execute(
                "SELECT ch_id FROM tg_channels WHERE kind='public' AND COALESCE(username, '')<>''"
                " ORDER BY COALESCE(row_no, 999999), ch_id LIMIT ?", (a.top,))]
            con.close()
            if not ids:
                sys.exit("no public channel in the list; run `tg-import` first")
        else:
            want = [x.strip().lstrip("@").lower() for x in a.channels.split(",") if x.strip()]
            rows = {r["key"]: r["ch_id"] for r in con.execute("SELECT key, ch_id FROM tg_channels")}
            con.close()
            missing = [w for w in want if w not in rows]
            if missing:
                sys.exit(f"not in the channel list: {', '.join(missing)} (add them with tg-import or in the app)")
            ids = [rows[w] for w in want]
    app.jobs._log = lambda m: print(m, flush=True)
    app.jobs.state = {"running": True}
    app.jobs._run(a.mode, ids, a.method, "cli")
    if app.jobs.state.get("export"):
        print("excel:", app.export_dir / app.jobs.state["export"])


def cmd_tg_report(cfg, root, a):
    """Ad rate and discovery latency for each channel, measured from stored posts."""
    from . import tg_report
    from .telegram import tg_connect
    app = _tg_app(cfg, root)
    con = tg_connect(app.db_path)
    rows = tg_report.channel_stats(con, limit=a.top, window_h=a.window)
    con.close()
    if not rows:
        sys.exit("no channel in the list; run `tg-import --file data/channels.xlsx` first")
    out = Path(a.out) if a.out else root / "out" / "tg" / f"channels-{dt.datetime.now():%Y%m%d-%H%M%S}.md"
    res = tg_report.write(rows, out, window_h=a.window)
    tg_report.print_table(rows)
    rate = "—" if res["ad_rate"] is None else f"{res['ad_rate']:.1%}"
    lat = "—" if res["latency_med_min"] is None else f"{res['latency_med_min']:.1f} min"
    print(f"{res['channels']} channel(s), {res['posts']} posts, {res['freight']} freight ads, "
          f"ad rate {rate}, median latency {lat} (last {a.window}h, {res['latency_n']} posts)")
    print("report ->", out)


def cmd_tg_export(cfg, root, a):
    from .telegram import tg_connect
    from .tg_export import export_excel
    app = _tg_app(cfg, root)
    con = tg_connect(app.db_path)
    out = Path(a.out) if a.out else app.export_dir / f"kashf_bar_{dt.datetime.now():%Y%m%d_%H%M%S}.xlsx"
    r = export_excel(con, out, date_from=a.date_from, date_to=a.date_to, freight_only=a.freight_only, include_empty=a.empty)
    print(f"{r['file']}: {r['posts']} posts, {r['sheets']} channel sheets, {r['freight']} freight ads, {r['new']} new")


def cmd_tg_login(cfg, root, a):
    from .telegram import tg_api_available, tg_connect, tg_proxy_tuple, tg_settings
    app = _tg_app(cfg, root)
    con = tg_connect(app.db_path)
    s = tg_settings(con)
    ok, why = tg_api_available(s)
    if not ok:
        sys.exit(why + " — set api_id/api_hash in the app settings first")
    from telethon.sync import TelegramClient
    client = TelegramClient(str(app.session_path(s)), int(s["api_id"]), s["api_hash"], proxy=tg_proxy_tuple(s.get("proxy")))
    client.start()                      # asks for phone, code and 2FA password in this terminal
    me = client.get_me()
    name = " ".join(x for x in (me.first_name, me.last_name) if x) + (f" (@{me.username})" if me.username else "")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('tg_api_user', ?)", (name,))
    con.commit()
    client.disconnect()
    print("logged in as", name)


def cmd_tg_status(cfg, root, a):
    from .telegram import TG_STATUS_FA, tg_channels, tg_connect
    app = _tg_app(cfg, root)
    con = tg_connect(app.db_path)
    for c in tg_channels(con):
        print(f"{c['row_no'] or '':>4} {(c['username'] or c['key'])[:30]:30} {TG_STATUS_FA.get(c['status'], c['status']):18}"
              f" posts={c['n_posts']:<6} full={'y' if c['backfill_done'] else 'n'} {c['last_error'] or ''}")


def cmd_label_agree(cfg, root, a):
    res = labeling.agreement(labeling.load_gold([a.a]), labeling.load_gold([a.b]))
    out = labeling.write_agreement(res, a.out or (root / "labeling" / "agreement"))
    k = res["class_kappa"]
    print(f"{res['n_common']} common documents · class kappa {k if k is None else round(k, 3)} -> {out}")


def _cm_cfg(cfg: dict, root: Path) -> tuple[dict, dict]:
    c = cfg.get("codal_monthly", {})
    return c, codal_monthly.load_mapping(root / c.get("mapping_file", "data/codal_monthly.yaml"))


def cmd_codal_inspect(cfg, root, a):
    _, mapping = _cm_cfg(cfg, root)
    print(codal_monthly.inspect(Path(a.file).read_bytes(), mapping))


def _store_monthly(store, c, mapping, body, meta) -> None:
    parsed = codal_monthly.parse_report(body, mapping)
    summary = codal_monthly.summarize(parsed, mapping)
    meta["period_end"] = meta.get("period_end") or parsed["period_end"]
    if not meta["period_end"]:
        raise SystemExit("period end not found in the file; pass --period-end")
    ok = codal_monthly.store_report(store, parsed, summary, meta)
    n = codal_monthly.rebuild_events(store, meta["symbol"], c)
    print(f"{meta['symbol']} {meta['period_end']}: export {summary['export_t']:,.0f} t, production "
          f"{summary['production_t']:,.0f} t, imported raw materials {summary['rawmat_import_t']:,.0f} t"
          f"{'' if ok else ' (older than stored version, ignored)'} · {n} events")
    for w in summary["warnings"]:
        print("  warning:", w)


def cmd_import_codal_monthly(cfg, root, a):
    store, _ = _open(cfg, root)
    c, mapping = _cm_cfg(cfg, root)
    body = Path(a.file).read_bytes()
    sid = store.save_snapshot("codal", f"file://{Path(a.file).name}", body, ext=Path(a.file).suffix.lstrip(".") or "xls")
    _store_monthly(store, c, mapping, body, {"symbol": a.symbol, "company": a.company or a.symbol,
                   "period_end": jalali_or_iso(a.period_end)[:10] if a.period_end else None,
                   "published_at": jalali_or_iso(a.published_at) if a.published_at else utcnow()[:19],
                   "tracing_no": a.tracing_no or Path(a.file).name, "snapshot_id": sid})


def cmd_codal_monthly(cfg, root, a):
    """Download and read the Excel file of every monthly-activity letter already collected from Codal."""
    from urllib.parse import urljoin
    from .fetch import Fetcher, RateLimited
    store, _ = _open(cfg, root)
    c, mapping = _cm_cfg(cfg, root)
    codal_monthly.ensure_schema(store.db)
    src = _src_cfg(cfg, "codal")
    done = {r["tracing_no"] for r in store.db.execute("SELECT tracing_no FROM codal_monthly")}
    todo = []
    for e in store.db.execute("SELECT * FROM events WHERE source_id='codal' AND event_type='monthly_activity' ORDER BY publish_date DESC"):
        d = json.loads(e["detail_json"] or "{}")
        tracing = e["dedup_key"].split(":")[1]
        if d.get("excel_url") and tracing not in done:
            todo.append((tracing, e, d))
    f = Fetcher(store, cfg["fetch"])
    for tracing, e, d in todo[: a.limit]:
        url = urljoin(src.get("site_url", "https://www.codal.ir"), d["excel_url"])
        try:
            sid = f.get("codal", url, ext="xls")
        except RateLimited as err:
            print(f"stopped: {err}")
            break
        if not sid:
            continue
        try:
            _store_monthly(store, c, mapping, store.read_snapshot(sid),
                           {"symbol": e["entity_key"].split(":", 1)[1], "company": e["entity_name"],
                            "period_end": codal_monthly.period_end_from_text(d.get("title", "")),
                            "published_at": e["publish_date"], "tracing_no": tracing, "snapshot_id": sid})
        except (ValueError, RuntimeError) as err:
            print(f"{tracing}: could not read ({err}); run codal-inspect on snapshot {sid}")
    print(f"{min(len(todo), a.limit)} of {len(todo)} pending report(s) processed")


def cmd_market_probe(cfg, root, a):
    """Which Codal / bourse tool answers from this node, measured right now."""
    store, _ = _open(cfg, root)
    res = markets.probe(timeout=a.timeout, lib_timeout=a.lib_timeout, libs=not a.no_libs)
    markets.record(store, res)
    out = Path(a.out) if a.out else root / "out" / "market" / f"{utcnow()[:10]}-tool-probe.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(markets.report(res), encoding="utf-8")
    ok = sum(1 for r in res["hosts"] if r["verdict"] == "ok")
    print("\n".join(f"  {r['id']:<16} {r['verdict']:<12} {r['http_status'] or '-'}  {r['ms'] or '-'} ms"
                    for r in res["hosts"]))
    for r in res["libs"]:
        print(f"  lib {r['tool']:<12} {r['verdict']:<10} {r['ms']} ms  {str(r['detail'])[:90]}")
    print(f"{ok}/{len(res['hosts'])} endpoints answered · report -> {out}")


def cmd_codal_sync(cfg, root, a):
    """Find monthly-activity letters on Codal, download their Excel, store tonnage and events."""
    store, _ = _open(cfg, root)
    m = cfg.get("market", {})
    raw = a.symbols if a.symbols else ",".join(m.get("symbols") or [])
    symbols = [s.strip() for s in raw.split(",") if s.strip()]
    if not symbols:
        sys.exit("no symbols: pass --symbols فولاد,فملی or set market.symbols in config.yaml")
    st = markets.sync_monthly(store, cfg, root, symbols, limit=a.limit,
                              max_reports=a.max_reports or int(m.get("max_reports", 3)))
    for e in st["errors"]:
        print("  error:", e)
    print(f"letters={st['letters']} stored={st['stored']} skipped={st['skipped']} failed={st['failed']} "
          f"events={st['events']}")
    if st["blocked"]:
        print("Codal did not answer from this node: run this on the inside-Iran node (see `source-audit`).")
    elif st["stored"]:
        print("next: python -m freightmvp process   (rebuild opportunities and scores)")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="freightmvp", description="سامانه کشف بار هوشمند — Smart Freight Discovery")
    ap.add_argument("--config", default="config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    p = sub.add_parser("import"); p.add_argument("--source", required=True); p.add_argument("--file", required=True)
    p.add_argument("--adapter"); p.add_argument("--published-at", dest="published_at"); p.add_argument("--url")
    p = sub.add_parser("collect"); p.add_argument("--source")
    p = sub.add_parser("load-orgs"); p.add_argument("--file", required=True)
    p = sub.add_parser("load-sanctions"); p.add_argument("--list", choices=["ofac", "un"], required=True)
    p.add_argument("--file", required=True); p.add_argument("--programs", help="OFAC programs filter, e.g. IRAN,IRGC")
    p = sub.add_parser("process"); p.add_argument("--date")
    sub.add_parser("queue")
    p = sub.add_parser("label"); p.add_argument("opp_id")
    p.add_argument("label", choices=["VALID_CURRENT", "VALID_EXPIRED", "BROKER", "FAKE", "UNREACHABLE", "WON"])
    p.add_argument("--reviewer", required=True); p.add_argument("--notes")
    p = sub.add_parser("report"); p.add_argument("--out"); p.add_argument("--date")
    sub.add_parser("audit-verify")
    p = sub.add_parser("decay"); p.add_argument("--factor", type=float, default=0.98)
    p = sub.add_parser("label-sample"); p.add_argument("--n", type=int, default=500); p.add_argument("--seed", type=int, default=1)
    p.add_argument("--kinds", default="post,tender"); p.add_argument("--uncertain", type=float, default=0.2)
    p.add_argument("--min-stratum", dest="min_stratum", type=int, default=10); p.add_argument("--exclude", nargs="*")
    p.add_argument("--prefill", action="store_true", help="show system predictions (faster, but biases measurement)")
    p.add_argument("--name"); p.add_argument("--out")
    p = sub.add_parser("label-eval"); p.add_argument("--gold", nargs="+", required=True)
    p.add_argument("--boot", type=int, default=1000); p.add_argument("--out"); p.add_argument("--no-history", action="store_true")
    p.add_argument("--split", choices=["tune", "holdout", "all"], default="tune")
    p.add_argument("--extractor", choices=["rules", "hybrid", "llm"], default="rules")
    p.add_argument("--show-holdout-errors", dest="show_holdout_errors", action="store_true")
    p = sub.add_parser("review"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8765)
    p = sub.add_parser("app"); p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=8780)
    p.add_argument("--open", action="store_true", help="open the browser"); p.add_argument("--no-review", action="store_true")
    p.add_argument("--allow-host", dest="allow_host", action="append", metavar="HOST",
                   help="extra allowed Host header, wildcards ok (e.g. '*.example.com'); default: local only")
    p = sub.add_parser("tg-import"); p.add_argument("--file", required=True)
    p = sub.add_parser("tg-collect"); p.add_argument("--mode", choices=["full", "update"], default="update")
    p.add_argument("--channels", help="comma separated usernames; default: all enabled")
    p.add_argument("--top", type=int, help="first N public channels of the list (by row number)")
    p.add_argument("--method", choices=["auto", "web", "api"])
    p = sub.add_parser("tg-report"); p.add_argument("--top", type=int); p.add_argument("--window", type=int, default=24)
    p.add_argument("--out")
    p = sub.add_parser("source-audit"); p.add_argument("--node"); p.add_argument("--source", action="append")
    p.add_argument("--timeout", type=float, default=20.0)
    p = sub.add_parser("source-access"); p.add_argument("--node")
    sub.add_parser("alerts")
    p = sub.add_parser("alerts-test"); p.add_argument("--channel", choices=["telegram", "bale", "email", "webhook"], required=True)
    p = sub.add_parser("metrics"); p.add_argument("--date"); p.add_argument("--out")
    p = sub.add_parser("schedule"); p.add_argument("--now"); p.add_argument("--limit", type=int, default=40)
    p = sub.add_parser("crawl-due"); p.add_argument("--now"); p.add_argument("--limit", type=int, default=5)
    p = sub.add_parser("tg-export"); p.add_argument("--out"); p.add_argument("--from", dest="date_from")
    p.add_argument("--to", dest="date_to"); p.add_argument("--freight-only", action="store_true"); p.add_argument("--empty", action="store_true")
    sub.add_parser("tg-login"); sub.add_parser("tg-status")
    p = sub.add_parser("label-split"); p.add_argument("--gold", nargs="+", required=True)
    p = sub.add_parser("llm-check"); p.add_argument("--model"); p.add_argument("--text")
    p = sub.add_parser("llm-try"); p.add_argument("--text"); p.add_argument("--file")
    p = sub.add_parser("import-shipments"); p.add_argument("--file", required=True); p.add_argument("--source", default="import")
    p = sub.add_parser("leadtime"); p.add_argument("--horizon", type=int, default=180); p.add_argument("--until")
    p.add_argument("--types"); p.add_argument("--sources"); p.add_argument("--direction", choices=["export", "import"])
    p.add_argument("--controls", type=int, default=20); p.add_argument("--seed", type=int, default=1)
    p.add_argument("--min-n", dest="min_n", type=int, default=30); p.add_argument("--lags", type=int, default=6)
    p.add_argument("--codal-monthly-outcome", dest="codal_monthly_outcome", action="store_true"); p.add_argument("--out")
    p = sub.add_parser("codal-inspect"); p.add_argument("--file", required=True)
    p = sub.add_parser("import-codal-monthly"); p.add_argument("--file", required=True); p.add_argument("--symbol", required=True)
    p.add_argument("--company"); p.add_argument("--period-end", dest="period_end"); p.add_argument("--published-at", dest="published_at")
    p.add_argument("--tracing-no", dest="tracing_no")
    p = sub.add_parser("codal-monthly"); p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("market-probe"); p.add_argument("--timeout", type=float, default=8.0)
    p.add_argument("--lib-timeout", dest="lib_timeout", type=float, default=45.0)
    p.add_argument("--no-libs", dest="no_libs", action="store_true", help="skip the library calls")
    p.add_argument("--out")
    p = sub.add_parser("codal-sync"); p.add_argument("--symbols", help="comma separated; default market.symbols")
    p.add_argument("--limit", type=int, default=10); p.add_argument("--max-reports", dest="max_reports", type=int)
    p = sub.add_parser("label-agree"); p.add_argument("--a", required=True); p.add_argument("--b", required=True); p.add_argument("--out")
    a = ap.parse_args(argv)
    cfg, root = load_cfg(a.config)
    {"init": cmd_init, "import": cmd_import, "collect": cmd_collect, "load-orgs": cmd_load_orgs,
     "load-sanctions": cmd_load_sanctions, "process": cmd_process, "queue": cmd_queue, "label": cmd_label,
     "report": cmd_report, "audit-verify": cmd_audit, "decay": cmd_decay, "label-sample": cmd_label_sample,
     "label-eval": cmd_label_eval, "label-agree": cmd_label_agree, "codal-inspect": cmd_codal_inspect,
     "import-codal-monthly": cmd_import_codal_monthly, "codal-monthly": cmd_codal_monthly, "label-split": cmd_label_split,
     "llm-try": cmd_llm_try, "import-shipments": cmd_import_shipments, "leadtime": cmd_leadtime, "review": cmd_review,
     "app": cmd_app, "tg-import": cmd_tg_import, "tg-collect": cmd_tg_collect, "tg-export": cmd_tg_export,
     "tg-report": cmd_tg_report,
     "tg-login": cmd_tg_login, "tg-status": cmd_tg_status, "source-audit": cmd_source_audit,
     "source-access": cmd_source_access, "schedule": cmd_schedule, "crawl-due": cmd_crawl_due,
     "llm-check": cmd_llm_check, "alerts": cmd_alerts, "alerts-test": cmd_alerts_test,
     "metrics": cmd_metrics, "market-probe": cmd_market_probe, "codal-sync": cmd_codal_sync}[a.cmd](cfg, root, a)


if __name__ == "__main__":
    main()
