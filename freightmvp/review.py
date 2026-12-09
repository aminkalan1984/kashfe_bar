"""Local review-queue web app with one-click labeling.

  python -m freightmvp review                 -> http://127.0.0.1:8765

Shows every open, not-yet-labeled opportunity routed to legal review, human review or the random
audit sample: evidence text with the extracted fields highlighted, the score explanation, risk
flags, the phone numbers in the ad and the company's OFFICIAL contacts (the call protocol says to
call the official number). One click records a label through the same path as the `label`
command, so source reliability, publisher reliability and the audit log are updated.

Security: binds to 127.0.0.1 by default; every POST must carry a random token generated at
start-up and embedded in the page; redirects only go to local paths; all text is HTML-escaped.
"""
from __future__ import annotations

import html
import json
import os
from urllib.parse import parse_qs, urlencode, urlparse

from .score import ROUTE_FA

RV_LABELS = [("VALID_CURRENT", "معتبر و جاری", "ok"), ("WON", "قرارداد بسته شد", "ok"),
             ("VALID_EXPIRED", "معتبر ولی منقضی", "mid"), ("BROKER", "واسطه", "mid"),
             ("UNREACHABLE", "تماس ممکن نشد", "neutral"), ("FAKE", "جعلی", "bad")]
RV_ROUTES = ("legal_review", "human_review", "audit_sample")

RV_CSS = """body{font-family:Vazirmatn,Tahoma,sans-serif;direction:rtl;margin:0;background:#f7f9fb;color:#1b2733}
header{background:#1F3A5F;color:#fff;padding:10px 18px;display:flex;gap:14px;align-items:center;flex-wrap:wrap;position:sticky;top:0;z-index:2}
header a{color:#fff}header input{font-family:inherit;padding:4px}
main{padding:14px 18px;max-width:1200px}.msg{background:#e8f5e9;border-right:5px solid #2e7d32;padding:8px 12px;margin-bottom:12px}
.card{background:#fff;border:1px solid #d9e1ea;border-radius:6px;margin-bottom:16px;padding:12px 14px}
.top{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}.score{font-size:20px;font-weight:bold;color:#1F3A5F}
.tag{display:inline-block;padding:1px 9px;border-radius:10px;font-size:12px;color:#fff}
.human_review{background:#E07A1F}.legal_review{background:#8e24aa}.audit_sample{background:#607d8b}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:6px 18px;margin:8px 0;font-size:13px}
.k{color:#5b6b7b}.small{font-size:12px;color:#5b6b7b}.mono{font-family:Consolas,monospace;direction:ltr;unicode-bidi:embed}
.flags{color:#c62828;font-size:13px}.expl{font-size:12px;background:#f5f7fa;padding:6px 8px;border-radius:4px}
.ev{border-top:1px dashed #d9e1ea;margin-top:8px;padding-top:6px}.ev .t{white-space:pre-wrap;line-height:2;font-size:14px}
mark{background:#FDE3C8;border-radius:3px}.call{background:#EAF0F7;padding:6px 8px;border-radius:4px;font-size:13px;margin-top:6px}
form.lab{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:10px}
form.lab input[name=notes]{flex:1;min-width:200px;padding:5px;font-family:inherit}
button{font-family:inherit;font-size:13px;padding:6px 12px;border-radius:4px;border:1px solid #c9d3df;cursor:pointer;background:#fff}
button.ok{background:#2e7d32;color:#fff;border-color:#2e7d32}button.bad{background:#c62828;color:#fff;border-color:#c62828}
button.mid{background:#E07A1F;color:#fff;border-color:#E07A1F}.empty{padding:30px;text-align:center;color:#5b6b7b}"""

RV_JS = """(function(){
 function getName(){try{return localStorage.getItem('freight_reviewer')||'';}catch(e){return '';}}
 function setName(v){try{localStorage.setItem('freight_reviewer',v);}catch(e){}}
 var rv=document.getElementById('rv'); if(!rv) return;
 rv.value=getName();
 rv.addEventListener('input',function(){setName(rv.value.trim());});
 var forms=document.querySelectorAll('form.post');
 for(var k=0;k<forms.length;k++){(function(f){f.addEventListener('submit',function(e){
  var name=rv.value.trim();
  if(!name&&f.classList.contains('lab')){e.preventDefault();try{alert('نام بررسیکننده را بالای صفحه وارد کنید.');}catch(x){}rv.focus();return;}
  var h=f.querySelector('input[name=reviewer]'); if(h) h.value=name;});})(forms[k]);}
})();"""


def rv_e(x) -> str:
    return html.escape("" if x is None else str(x))


def rv_val(merged: dict, k: str):
    v = (merged.get(k) or {}).get("value")
    if isinstance(v, list):
        return [i.get("value") for i in v]
    return v.get("value") if isinstance(v, dict) else None


def rv_highlight(text: str, fields: dict) -> str:
    spans = []
    for k, v in (fields or {}).items():
        for item in (v if isinstance(v, list) else [v]):
            sp = (item or {}).get("span") if isinstance(item, dict) else None
            if sp and 0 <= sp[0] < sp[1] <= len(text):
                spans.append((sp[0], sp[1], k))
    out, pos = [], 0
    for s, e, k in sorted(spans):
        if s < pos:
            continue
        out.append(rv_e(text[pos:s]))
        out.append(f"<mark title='{rv_e(k)}'>{rv_e(text[s:e])}</mark>")
        pos = e
    out.append(rv_e(text[pos:]))
    return "".join(out)


def safe_back(back: str | None) -> str:
    back = back or "/"
    return back if back.startswith("/") and not back.startswith("//") and "\\" not in back else "/"


def queue_items(store, routes=RV_ROUTES, include_labeled: bool = False, limit: int = 200) -> list:
    db = store.db
    order = " ".join(f"WHEN '{r}' THEN {i}" for i, r in enumerate(RV_ROUTES))
    q = ",".join("?" * len(routes))
    rows = db.execute(f"SELECT * FROM opportunities WHERE status='open' AND route IN ({q})"
                      f" ORDER BY CASE route {order} ELSE 9 END, score DESC LIMIT ?", (*routes, limit)).fetchall()
    out = []
    for o in rows:
        fb = db.execute("SELECT label, reviewer, created_at FROM feedback WHERE opp_id=? ORDER BY id DESC LIMIT 1",
                        (o["opp_id"],)).fetchone()
        if fb and not include_labeled:
            continue
        evs = [dict(e) for e in db.execute(
            "SELECT evidence_id, source_id, tier, url, published_at, norm_text, fields_json, snapshot_id, klass"
            " FROM evidence WHERE opp_id=? ORDER BY evidence_id", (o["opp_id"],))]
        merged = json.loads(o["fields_json"] or "{}")
        nid, issuer = rv_val(merged, "national_id"), rv_val(merged, "issuer_name")
        org = store.org_lookup(nid, issuer)
        out.append({"opp": dict(o), "merged": merged, "evidence": evs, "org": org, "last": dict(fb) if fb else None})
    return out


def rv_card(it: dict, token: str, back: str) -> str:
    o, m = it["opp"], it["merged"]
    qty, cont = rv_val(m, "quantity_t"), rv_val(m, "containers")
    amount = f"{qty:g} تن" if isinstance(qty, (int, float)) else (
        f"{cont.get('count')} کانتینر {cont.get('size') or ''}" if isinstance(cont, dict) else "—")
    flags = json.loads(o["risk_flags"] or "[]")
    hits = json.loads(o["compliance_hits"] or "[]")
    phones = rv_val(m, "phones") or []
    org = it["org"]
    H = [f"<div class='card' id='{rv_e(o['opp_id'])}'><div class='top'><span class='score'>{(o['score'] or 0):.3f}</span>"
         f"<span class='tag {rv_e(o['route'])}'>{rv_e(ROUTE_FA.get(o['route'], o['route']))}</span>"
         f"<span class='small mono'>{rv_e(o['opp_id'])}</span>"
         f"<span class='small'>احتمال اعتبار {(o['p_valid'] or 0):.2f} · تازگی {(o['freshness'] or 0):.2f} · ارزش {(o['value'] or 0):.2f}"
         f" · {o['n_independent']} شاهد مستقل از {o['n_evidence']} · بهترین رده {rv_e(o['best_tier'])}</span></div>",
         "<div class='grid'>",
         f"<div><span class='k'>مسیر: </span>{rv_e(rv_val(m, 'origin') or '؟')} ← {rv_e(rv_val(m, 'destination') or '؟')}</div>",
         f"<div><span class='k'>کالا و مقدار: </span>{rv_e(rv_val(m, 'commodity') or '—')} · {rv_e(amount)}</div>",
         f"<div><span class='k'>روش حمل: </span>{rv_e(rv_val(m, 'mode') or '—')}</div>",
         f"<div><span class='k'>صاحب بار: </span>{rv_e(rv_val(m, 'issuer_name') or 'نامشخص')}"
         + (f" · شناسه ملی <span class='mono'>{rv_e(rv_val(m, 'national_id'))}</span>" if rv_val(m, 'national_id') else "") + "</div>",
         f"<div><span class='k'>مهلت: </span>{rv_e(rv_val(m, 'deadline') or '—')}</div>",
         f"<div><span class='k'>انطباق: </span>{rv_e(o['compliance'])}{(' — ' + rv_e('، '.join(hits))) if hits else ''}</div>",
         "</div>"]
    if flags:
        H.append(f"<div class='flags'>پرچم خطر: {rv_e('، '.join(flags))}</div>")
    H.append(f"<div class='expl'>{rv_e(o['explanation'])}</div>")
    official = [p for p in ((org or {}).get("official_phones") or "").split(";") if p]
    H.append("<div class='call'><b>تماس:</b> " + (
        f"شماره رسمی {rv_e((org or {}).get('name'))}: <span class='mono'>{rv_e('، '.join(official))}</span> (اول با این شماره تماس بگیرید)"
        if official else "شماره رسمی در ثبت سازمانها نیست؛ از روزنامه رسمی یا سایت رسمی شرکت پیدا کنید") +
        (f" · شماره آگهی: <span class='mono'>{rv_e('، '.join(phones))}</span>" if phones else "") + "</div>")
    for e in it["evidence"]:
        f = json.loads(e["fields_json"] or "{}")
        link = f" · <a href='{rv_e(e['url'])}' target='_blank' rel='noopener'>منبع</a>" if (e["url"] or "").startswith(("http://", "https://")) else ""
        H.append(f"<div class='ev'><div class='small'>شاهد {e['evidence_id']} · {rv_e(e['source_id'])} (رده {rv_e(e['tier'])}) · "
                 f"{rv_e((e['published_at'] or '')[:16])}{link}"
                 + (f" · snapshot {e['snapshot_id']}" if e["snapshot_id"] else "") + f"</div><div class='t'>{rv_highlight(e['norm_text'] or '', f)}</div></div>")
    if it["last"]:
        H.append(f"<div class='small'>آخرین برچسب: {rv_e(it['last']['label'])} توسط {rv_e(it['last']['reviewer'])} · {rv_e(it['last']['created_at'])}</div>")
    H.append(f"<form class='lab post' method='post' action='/label'><input type='hidden' name='token' value='{rv_e(token)}'>"
             f"<input type='hidden' name='opp_id' value='{rv_e(o['opp_id'])}'><input type='hidden' name='reviewer' value=''>"
             f"<input type='hidden' name='back' value='{rv_e(back)}'><input name='notes' placeholder='یادداشت: نتیجه تماس، شماره استفادهشده...'>")
    H += [f"<button class='{c}' name='label' value='{lab}'>{fa}</button>" for lab, fa, c in RV_LABELS]
    H.append("</form></div>")
    return "".join(H)


def render_page(store, token: str, params: dict | None = None, msg: str | None = None) -> str:
    params = params or {}
    route = params.get("route")
    routes = (route,) if route in RV_ROUTES else RV_ROUTES
    include = params.get("labeled") == "1"
    items = queue_items(store, routes, include)
    counts = {r: len(queue_items(store, (r,), False)) for r in RV_ROUTES}
    back = "/?" + urlencode({k: v for k, v in params.items() if k in ("route", "labeled")}) if params else "/"
    nav = " · ".join([f"<a href='/'>همه ({sum(counts.values())})</a>"] +
                     [f"<a href='/?route={r}'>{rv_e(ROUTE_FA[r])} ({counts[r]})</a>" for r in RV_ROUTES] +
                     ["<a href='/?labeled=1'>با برچسبشدهها</a>"])
    H = [f"<!doctype html><html lang='fa' dir='rtl'><head><meta charset='utf-8'><title>صف بررسی — سامانه کشف بار هوشمند</title><style>{RV_CSS}</style></head><body>",
         f"<header><b>سامانه کشف بار هوشمند · صف بررسی</b><span>{nav}</span>"
         "<label>بررسیکننده: <input id='rv' size='14'></label>"
         f"<form class='post' method='post' action='/rescore' style='margin:0'><input type='hidden' name='token' value='{rv_e(token)}'>"
         f"<input type='hidden' name='reviewer' value=''><input type='hidden' name='back' value='{rv_e(back)}'>"
         "<button>امتیازدهی دوباره</button></form></header><main>"]
    if msg:
        H.append(f"<div class='msg'>{rv_e(msg)}</div>")
    H.append("<p class='small'>پروتکل: با شماره رسمی شرکت تماس بگیرید، نه فقط شماره آگهی. برچسب «معتبر و جاری» فرصتهای رده D را بعد از امتیازدهی دوباره به نمایش مستقیم میبرد. "
             "نمونههای تصادفی کنترل کیفیت را هم مثل بقیه بررسی کنید؛ برای سنجش خطای سامانه لازماند.</p>")
    H += [rv_card(it, token, back) for it in items] or ["<div class='empty'>صف خالی است.</div>"]
    H.append(f"</main><script>{RV_JS}</script></body></html>")
    return "".join(H)


def handle_post(pipe, token: str, path: str, form: dict) -> tuple[int, str]:
    if form.get("token") != token:
        return 403, "توکن نامعتبر است؛ صفحه را دوباره باز کنید."
    if path == "/label":
        reviewer = (form.get("reviewer") or "").strip()
        if not reviewer:
            return 400, "نام بررسیکننده لازم است."
        try:
            pipe.label(form.get("opp_id", ""), form.get("label", ""), reviewer, (form.get("notes") or "").strip())
        except KeyError:
            return 400, "فرصت پیدا نشد."
        except ValueError as e:
            return 400, str(e)
        return 303, f"ثبت شد: {form.get('opp_id')} ← {form.get('label')}"
    if path == "/rescore":
        pipe.build_opportunities()
        n = pipe.score()["scored"]
        pipe.propensity()
        return 303, f"{n} فرصت دوباره امتیازدهی شد."
    return 404, "مسیر نامعتبر."


def make_server(pipe, store, host: str = "127.0.0.1", port: int = 8765, token: str | None = None):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    token = token or os.urandom(16).hex()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="text/html; charset=utf-8"):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path not in ("/", "/index.html"):
                return self._send(404, "not found", "text/plain; charset=utf-8")
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            msg = q.pop("msg", None)
            self._send(200, render_page(store, token, q, msg))

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 100_000:
                return self._send(413, "too large", "text/plain; charset=utf-8")
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8")).items()}
            code, msg = handle_post(pipe, token, urlparse(self.path).path, form)
            if code == 303:
                back = safe_back(form.get("back"))
                self.send_response(303)
                self.send_header("Location", back + ("&" if "?" in back else "?") + urlencode({"msg": msg}))
                self.end_headers()
            else:
                self._send(code, f"<!doctype html><meta charset='utf-8'><body dir='rtl' style='font-family:Tahoma'>"
                                 f"<p>{html.escape(msg)}</p><a href='/'>بازگشت</a></body>")

        def log_message(self, *args):
            pass

    return HTTPServer((host, port), Handler), token
