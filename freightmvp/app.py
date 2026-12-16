"""سامانه کشف بار هوشمند — local web application.

  python -m freightmvp app [--port 8780] [--open]

Dashboard, channel list (import from Excel), full extraction / update jobs with live progress and
cancel, post search, Excel export and download, settings, Telegram login for the API method, and a
link to the human review queue (served on port+1). Binds to 127.0.0.1; every /api call must carry
the random token embedded in the page, and the Host header must be local (DNS-rebinding guard).
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .extract import Gazetteer
from .store import utcnow
from .telegram import (TG_CLASS_FA, TG_KIND_FA, TG_ROLE_FA, TG_STATUS_FA, TgRunner, tg_api_available, tg_channel_rank_key,
                       tg_channel_role, tg_channels, tg_connect,
                       tg_import_channels, tg_items_for_pipeline, tg_jalali_str, tg_make_classifier, tg_mark_ingested,
                       tg_now, tg_parse_date, tg_parse_link, tg_proxy_tuple, tg_public_settings, tg_read_channel_file,
                       tg_refresh_counts, tg_save_settings, tg_settings, tg_tehran)
from .tg_export import export_excel

def _llm_message(body: str) -> str:
    """Short readable reason from an OpenAI-style error body."""
    try:
        err = (json.loads(body or "{}") or {}).get("error") or ""
        return str(err.get("message") if isinstance(err, dict) else err)[:400]
    except ValueError:
        return (body or "")[:200]


APP_TITLE = "سامانه کشف بار هوشمند"
APP_VERSION = "1.0"
REVIEW_ROUTES = ("legal_review", "human_review", "audit_sample")


class AppError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


class AppJobs:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.thread = None
        self.log = deque(maxlen=1000)
        self.state = {"running": False}
        self.seq = 0

    def _log(self, msg: str) -> None:
        t = tg_tehran(tg_now())
        self.seq += 1
        self.log.append({"i": self.seq, "t": f"{t:%H:%M:%S}", "m": msg})

    def _progress(self, p: dict) -> None:
        self.state.update(p)

    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self, mode: str, ch_ids=None, method=None, trigger="manual") -> dict:
        if mode not in ("full", "update"):
            raise AppError("نوع کار نامعتبر است")
        if method and method not in ("auto", "web", "api"):
            raise AppError("روش نامعتبر است")
        with self.lock:
            if self.running():
                raise AppError("یک کار استخراج در حال اجراست؛ صبر کنید یا آن را لغو کنید", 409)
            if self.app.login.busy:
                raise AppError("ورود به تلگرام در جریان است؛ پس از پایان آن دوباره تلاش کنید", 409)
            self.cancel.clear()
            self.state = {"running": True, "mode": mode, "method": method, "trigger": trigger,
                          "started": tg_now(), "done": 0, "channels": 0, "new": 0, "updated": 0, "errors": 0,
                          "current": None, "stage": "استخراج"}
            self.thread = threading.Thread(target=self._run, args=(mode, ch_ids, method, trigger), daemon=True)
            self.thread.start()
        return {"started": True}

    def _run(self, mode, ch_ids, method, trigger):
        app = self.app
        pipe = store = None
        try:
            con = tg_connect(app.db_path)
            s = tg_settings(con)
            con.close()
            s["session_path"] = str(app.session_path(s))
            classify = tg_make_classifier(Gazetteer(app.gaz_path))
            ingest = None
            if s.get("pipeline_ingest"):
                try:
                    from .pipeline import Pipeline
                    from .store import Store
                    store = Store(app.db_path, app.raw_dir)
                    pipe = Pipeline(app.cfg, store, Gazetteer(app.gaz_path))

                    def ingest(c, ch, run_id):
                        items = tg_items_for_pipeline(c, ch, run_id, int(s["ingest_days"]))
                        if items:
                            pipe.ingest("tg_channels", items)
                        tg_mark_ingested(c, ch["ch_id"], run_id)
                except Exception as e:
                    self._log(f"اتصال به موتور امتیازدهی ممکن نشد ({e}); فقط استخراج انجام می‌شود")
                    ingest = None
            runner = TgRunner(app.db_path, s, classify, self._log, self._progress, self.cancel,
                              web_session=app.web_session, api_client_factory=app.api_factory, ingest=ingest,
                              sleep=app.sleep, archive=app.archive_web)
            res = runner.run(mode, ch_ids or None, method, trigger)
            self.state.update(res)
            if pipe is not None and res.get("new"):
                self.state["stage"] = "امتیازدهی"
                try:
                    pipe.build_opportunities()
                    n = pipe.score()["scored"]
                    pipe.propensity()
                    self._log(f"امتیازدهی: {n} فرصت به‌روز شد (صف بررسی)")
                    try:
                        from . import alerts
                        al = alerts.run(store, app.cfg.get("alerts") or {})
                        if al.get("sent"):
                            self._log(f"هشدار: {al['sent']} پیام ارسال شد")
                        elif al.get("error"):
                            self._log(f"هشدار ارسال نشد: {al['error']}")
                    except Exception as e:
                        self._log(f"هشدار ناموفق: {e}")
                except Exception as e:
                    self._log(f"امتیازدهی ناموفق: {e}")
            if s.get("auto_export"):
                self.state["stage"] = "ساخت Excel"
                try:
                    out = app.export({})
                    c = tg_connect(app.db_path)
                    c.execute("UPDATE tg_runs SET export_file=? WHERE run_id=?", (out["name"], res["run_id"]))
                    c.commit()
                    c.close()
                    self.state["export"] = out["name"]
                    self._log(f"فایل Excel ساخته شد: {out['name']}")
                except Exception as e:
                    self._log(f"ساخت Excel ناموفق: {e}")
        except Exception as e:
            self._log(f"خطای کار: {type(e).__name__}: {e}")
            self.state["error"] = str(e)
        finally:
            if store is not None:
                store.close()
            self.state["running"] = False
            self.state["finished"] = tg_now()
            self.state["stage"] = None

    def status(self, after: int = 0) -> dict:
        st = dict(self.state)
        st["running"] = self.running() and st.get("running", False)
        st["log"] = [x for x in self.log if x["i"] > after][-300:]
        return st


class AppTgLogin:
    """Telegram login (api method) from the UI: phone -> code -> optional 2FA password."""

    def __init__(self, app):
        self.app = app
        self.loop = None
        self.client = None
        self.phone = None
        self.busy = False

    def _ensure_loop(self):
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
            threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def _run(self, coro, timeout=120):
        self._ensure_loop()
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def _settings(self):
        con = tg_connect(self.app.db_path)
        s = tg_settings(con)
        con.close()
        return s

    def _make(self, s):
        if self.app.login_factory:
            return self.app.login_factory()
        from telethon import TelegramClient
        return TelegramClient(str(self.app.session_path(s)), int(s["api_id"]), s["api_hash"],
                              proxy=tg_proxy_tuple(s.get("proxy")))

    def status(self) -> dict:
        s = self._settings()
        ok, why = tg_api_available(s)
        con = tg_connect(self.app.db_path)
        r = con.execute("SELECT value FROM meta WHERE key='tg_api_user'").fetchone()
        con.close()
        sess = Path(str(self.app.session_path(s)) + ".session")
        return {"available": ok, "reason": why, "user": r["value"] if r else None,
                "session_file": sess.exists(), "pending_code": self.client is not None}

    def send_code(self, phone: str) -> dict:
        phone = re.sub(r"[^\d+]", "", phone or "")
        if not re.fullmatch(r"\+?\d{8,15}", phone):
            raise AppError("شماره را با کد کشور وارد کنید، مثلاً ‎+98912xxxxxxx")
        if self.app.jobs.running():
            raise AppError("هنگام اجرای استخراج نمی‌توان وارد شد", 409)
        s = self._settings()
        ok, why = tg_api_available(s)
        if not ok:
            raise AppError(why)
        self.busy = True

        async def go():
            c = self._make(s)
            await c.connect()
            await c.send_code_request(phone)
            return c
        try:
            self.client = self._run(go())
            self.phone = phone
        except Exception as e:
            self.busy = False
            self.client = None
            raise AppError(f"ارسال کد ناموفق: {e}") from e
        return {"sent": True}

    def sign_in(self, code: str, password: str = "") -> dict:
        if self.client is None:
            raise AppError("ابتدا شماره را وارد کنید و کد بگیرید")
        c = self.client

        async def go():
            try:
                if code:
                    me = await c.sign_in(phone=self.phone, code=code.strip())
                else:
                    me = await c.sign_in(password=password)
            except Exception as e:
                if "SessionPasswordNeeded" in type(e).__name__:
                    if not password:
                        return {"need_password": True}
                    me = await c.sign_in(password=password)
                else:
                    raise
            name = " ".join(x for x in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if x)
            if getattr(me, "username", None):
                name += f" (@{me.username})"
            await c.disconnect()
            return {"user": name or "وارد شد"}
        try:
            r = self._run(go())
        except Exception as e:
            raise AppError(f"ورود ناموفق: {e}") from e
        if r.get("need_password"):
            return r
        con = tg_connect(self.app.db_path)
        con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('tg_api_user', ?)", (r["user"],))
        con.commit()
        con.close()
        self.client, self.busy = None, False
        return r

    def logout(self) -> dict:
        if self.app.jobs.running():
            raise AppError("هنگام اجرای استخراج نمی‌توان خارج شد", 409)
        s = self._settings()
        sess = Path(str(self.app.session_path(s)) + ".session")
        if sess.exists() and tg_api_available(s)[0]:
            async def go():
                c = self._make(s)
                await c.connect()
                if await c.is_user_authorized():
                    await c.log_out()
                else:
                    await c.disconnect()
            try:
                self._run(go(), 60)
            except Exception:
                pass
        if sess.exists():
            sess.unlink()
        con = tg_connect(self.app.db_path)
        con.execute("DELETE FROM meta WHERE key='tg_api_user'")
        con.commit()
        con.close()
        self.client, self.busy = None, False
        return {"logged_out": True}


class FreightApp:
    def __init__(self, cfg: dict, root: Path, *, web_session=None, api_factory=None, login_factory=None,
                 sleep=time.sleep, review_url: str | None = None):
        self.cfg, self.root = cfg, Path(root)
        P = cfg["paths"]
        self.db_path = self.root / P["db"]
        self.raw_dir = self.root / P["raw_dir"]
        self.gaz_path = self.root / P["gazetteer"]
        tcfg = cfg.get("telegram") or {}
        self.export_dir = self.root / tcfg.get("export_dir", "out/excel")
        self.default_list = self.root / tcfg.get("channel_list", "data/channels.xlsx")
        self.web_session, self.api_factory, self.login_factory, self.sleep = web_session, api_factory, login_factory, sleep
        self.review_url = review_url
        self.token = os.urandom(16).hex()
        self.jobs = AppJobs(self)
        self.login = AppTgLogin(self)
        self.sources_thread = None
        self.sources_state: dict = {"running": False}
        self.llm_thread = None
        self._last_auto = time.monotonic()
        self._last_alert = 0.0
        self.setup()

    # ---------------------------------------------------------------- setup
    def setup(self) -> None:
        from .store import Store
        store = Store(self.db_path, self.raw_dir)
        for s in self.cfg.get("sources", []):
            store.upsert_source(s["id"], s.get("name", s["id"]), s["tier"], s["adapter"], s["alpha0"], s["beta0"])
        store.close()
        con = tg_connect(self.db_path)
        if not con.execute("SELECT value FROM meta WHERE key='tg_settings'").fetchone():
            tg_save_settings(con, (self.cfg.get("telegram") or {}).get("defaults") or {})
        n = con.execute("SELECT COUNT(*) c FROM tg_channels").fetchone()["c"]
        if n == 0 and self.default_list.exists():
            tg_import_channels(con, tg_read_channel_file(self.default_list.read_bytes(), self.default_list.name))
        con.close()

    def session_path(self, s: dict) -> Path:
        p = Path(s.get("session") or "data/tg_session")
        return p if p.is_absolute() else self.root / p

    def archive_web(self, url: str, html: str) -> None:
        """Write-once copy of every t.me page we parse (spec §4-4 and §20)."""
        from .store import Store
        if getattr(self, "_archive_store", None) is None:
            self._archive_store = Store(self.db_path, self.raw_dir)
        self._archive_store.save_snapshot("tg_web", url, html.encode("utf-8"),
                                          content_type="text/html; charset=utf-8", ext="html")

    # ---------------------------------------------------------------- alerts
    def _alerts_tick(self) -> None:
        from . import alerts
        from .store import Store
        store = Store(self.db_path, self.raw_dir)
        try:
            s = alerts.settings(store, self.cfg.get("alerts") or {})
            if not s["enabled"] or time.monotonic() - self._last_alert < 300:
                return
            self._last_alert = time.monotonic()
            alerts.run(store, self.cfg.get("alerts") or {})
        finally:
            store.close()

    def alerts_state(self) -> dict:
        from . import alerts
        from .store import Store
        store = Store(self.db_path, self.raw_dir)
        try:
            s = alerts.settings(store, self.cfg.get("alerts") or {})
            ch = alerts.public_channels(store)
            recent = [dict(r) for r in store.db.execute(
                "SELECT opp_id, channel, kind, status, sent_at, error FROM alerts_sent ORDER BY id DESC LIMIT 40")]
            counts = {r["status"]: r["n"] for r in store.db.execute(
                "SELECT status, COUNT(*) n FROM alerts_sent GROUP BY status")}
        finally:
            store.close()
        return {"settings": s, "channels": ch, "recent": recent, "counts": counts}

    def alerts_save(self, b: dict) -> dict:
        from . import alerts
        from .store import Store
        store = Store(self.db_path, self.raw_dir)
        try:
            alerts.save_settings(store, b)
        finally:
            store.close()
        self._last_alert = 0.0
        return self.alerts_state()

    def alerts_test(self, channel: str) -> dict:
        from . import alerts
        from .store import Store
        store = Store(self.db_path, self.raw_dir)
        try:
            return alerts.test_channel(store, self.cfg.get("alerts") or {}, channel)
        finally:
            store.close()

    def alerts_run_now(self) -> dict:
        from . import alerts
        from .store import Store
        store = Store(self.db_path, self.raw_dir)
        try:
            res = alerts.run(store, self.cfg.get("alerts") or {})
        finally:
            store.close()
        self._last_alert = time.monotonic()
        return res

    def scheduler_tick(self) -> bool:
        self._alerts_tick()
        con = tg_connect(self.db_path)
        s = tg_settings(con)
        con.close()
        m = int(s.get("auto_update_min") or 0)
        if m <= 0 or self.jobs.running() or self.login.busy:
            return False
        if time.monotonic() - self._last_auto >= m * 60:
            self._last_auto = time.monotonic()
            self.jobs.start("update", None, None, "auto")
            return True
        return False

    # ---------------------------------------------------------------- export
    def export(self, b: dict) -> dict:
        con = tg_connect(self.db_path)
        try:
            ch_ids = [int(x) for x in b.get("ch_ids") or []] or None
            if b.get("section"):
                ch_ids = [c["ch_id"] for c in tg_channels(con, ch_ids) if c["section"] == b["section"]] or [-1]
            stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            name = f"kashf_bar_{stamp}.xlsx"
            n = 1
            while (self.export_dir / name).exists():
                name = f"kashf_bar_{stamp}_{n}.xlsx"
                n += 1
            res = export_excel(con, self.export_dir / name, ch_ids=ch_ids, date_from=b.get("date_from") or None,
                               date_to=b.get("date_to") or None, freight_only=bool(b.get("freight_only")),
                               include_empty=bool(b.get("include_empty")), title=APP_TITLE)
        finally:
            con.close()
        res["name"] = name
        res.pop("file", None)
        return res

    def exports(self) -> list:
        if not self.export_dir.exists():
            return []
        out = []
        for p in sorted(self.export_dir.glob("*.xlsx"), key=lambda x: x.stat().st_mtime, reverse=True)[:30]:
            st = p.stat()
            out.append({"name": p.name, "size": st.st_size,
                        "time": tg_jalali_str(dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), True)})
        return out

    def download_path(self, name: str) -> Path:
        if not re.fullmatch(r"[\w\-.]+\.xlsx", name or ""):
            raise AppError("نام فایل نامعتبر", 404)
        p = self.export_dir / name
        if not p.exists():
            raise AppError("فایل پیدا نشد", 404)
        return p

    # ---------------------------------------------------------------- read models
    def overview(self) -> dict:
        con = tg_connect(self.db_path)
        try:
            now = dt.datetime.now(dt.timezone.utc)
            d1 = (now - dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
            d7 = (now - dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
            d30 = (now - dt.timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
            ch = con.execute("SELECT COUNT(*) n, SUM(enabled) e, SUM(CASE WHEN n_posts>0 THEN 1 ELSE 0 END) withp,"
                             " MAX(last_update_at) lu FROM tg_channels").fetchone()
            status = {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) n FROM tg_channels GROUP BY status")}
            p = con.execute("SELECT COUNT(*) n, SUM(CASE WHEN date>=? THEN 1 ELSE 0 END) d1,"
                            " SUM(CASE WHEN klass LIKE 'DEMAND%' THEN 1 ELSE 0 END) f,"
                            " SUM(CASE WHEN klass LIKE 'DEMAND%' AND date>=? THEN 1 ELSE 0 END) f1 FROM tg_posts",
                            (d1, d1)).fetchone()
            daily = [dict(r) for r in con.execute(
                "SELECT substr(datetime(date, '+210 minutes'), 1, 10) d, COUNT(*) n,"
                " SUM(CASE WHEN klass LIKE 'DEMAND%' THEN 1 ELSE 0 END) f FROM tg_posts WHERE date>=? GROUP BY d ORDER BY d",
                (d30,))]
            for r in daily:
                y, m, d = map(int, r["d"].split("-"))
                from .telegram import tg_g2j
                jy, jm, jd = tg_g2j(y, m, d)
                r["j"] = f"{jm:02d}/{jd:02d}"
            top = [dict(r) for r in con.execute(
                "SELECT c.ch_id, COALESCE(c.title, c.name, c.username) title, c.username, COUNT(*) n,"
                " SUM(CASE WHEN p.klass LIKE 'DEMAND%' THEN 1 ELSE 0 END) f FROM tg_posts p JOIN tg_channels c"
                " ON c.ch_id=p.ch_id WHERE p.date>=? GROUP BY c.ch_id ORDER BY n DESC LIMIT 10", (d7,))]
            runs = [self._run_row(r) for r in con.execute("SELECT * FROM tg_runs ORDER BY run_id DESC LIMIT 8")]
            review = None
            try:
                q = ",".join("?" * len(REVIEW_ROUTES))
                review = con.execute(f"SELECT COUNT(*) c FROM opportunities o WHERE status='open' AND route IN ({q})"
                                     " AND NOT EXISTS (SELECT 1 FROM feedback f WHERE f.opp_id=o.opp_id)",
                                     REVIEW_ROUTES).fetchone()["c"]
            except Exception:
                pass
            return {"title": APP_TITLE, "version": APP_VERSION,
                    "channels": {"total": ch["n"], "enabled": ch["e"] or 0, "with_posts": ch["withp"] or 0,
                                 "status": {TG_STATUS_FA.get(k, k): v for k, v in status.items()}},
                    "posts": {"total": p["n"], "last24": p["d1"] or 0, "freight": p["f"] or 0, "freight24": p["f1"] or 0},
                    "last_update": tg_jalali_str(ch["lu"], True), "daily": daily, "top7": top, "runs": runs,
                    "review_open": review, "review_url": self.review_url}
        finally:
            con.close()

    @staticmethod
    def _run_row(r) -> dict:
        d = dict(r)
        d["started_fa"] = tg_jalali_str(d["started_at"], True)
        d["finished_fa"] = tg_jalali_str(d["finished_at"], True)
        d["mode_fa"] = "استخراج کامل" if d["mode"] == "full" else "به‌روزرسانی"
        return d

    def channels(self) -> list:
        con = tg_connect(self.db_path)
        try:
            out = []
            for c in tg_channels(con):
                c["status_fa"] = TG_STATUS_FA.get(c["status"], c["status"])
                c["kind_fa"] = TG_KIND_FA.get(c["kind"], c["kind"])
                c["last_post_fa"] = tg_jalali_str(c["last_post_at"], True)
                c["last_update_fa"] = tg_jalali_str(c["last_update_at"], True)
                c["first_post_fa"] = tg_jalali_str(c["first_post_at"])
                c["role"] = tg_channel_role(c)
                c["role_fa"] = TG_ROLE_FA.get(c["role"], c["role"])
                out.append(c)
            out.sort(key=tg_channel_rank_key)
            return out
        finally:
            con.close()

    def posts(self, q: dict) -> dict:
        con = tg_connect(self.db_path)
        try:
            from .normalize import fold
            where, args = ["1=1"], []
            if q.get("ch_id"):
                where.append("p.ch_id=?")
                args.append(int(q["ch_id"]))
            if q.get("q"):
                for w in fold(q["q"]).split()[:6]:
                    where.append("p.text_fold LIKE ?")
                    args.append(f"%{w}%")
            if q.get("freight") in ("1", "true"):
                where.append("p.klass LIKE 'DEMAND%'")
            if q.get("from"):
                d = tg_parse_date(q["from"])
                where.append("p.date >= ?")
                args.append((dt.datetime.combine(d, dt.time()) - dt.timedelta(hours=3, minutes=30)).strftime("%Y-%m-%d %H:%M:%S"))
            if q.get("to"):
                d = tg_parse_date(q["to"]) + dt.timedelta(days=1)
                where.append("p.date < ?")
                args.append((dt.datetime.combine(d, dt.time()) - dt.timedelta(hours=3, minutes=30)).strftime("%Y-%m-%d %H:%M:%S"))
            if q.get("new") == "1":
                where.append("p.run_id = (SELECT MAX(run_id) FROM tg_runs)")
            W = " AND ".join(where)
            size = max(10, min(200, int(q.get("size") or 50)))
            page = max(1, int(q.get("page") or 1))
            total = con.execute(f"SELECT COUNT(*) c FROM tg_posts p WHERE {W}", args).fetchone()["c"]
            rows = con.execute(f"SELECT p.*, COALESCE(c.title, c.name, c.username) ch_title, c.username FROM tg_posts p"
                               f" JOIN tg_channels c ON c.ch_id=p.ch_id WHERE {W} ORDER BY p.date DESC, p.msg_id DESC"
                               f" LIMIT ? OFFSET ?", (*args, size, (page - 1) * size)).fetchall()
            items = []
            for r in rows:
                d = {k: r[k] for k in ("ch_id", "msg_id", "date", "text", "media_type", "media", "views", "author",
                                       "forwarded_from", "edited", "url", "klass", "class_conf", "ch_title", "username")}
                d["date_fa"] = tg_jalali_str(r["date"], True)
                d["klass_fa"] = TG_CLASS_FA.get(r["klass"], r["klass"] or "")
                try:
                    d["fields"] = json.loads(r["fields"]) if r["fields"] else None
                except ValueError:
                    d["fields"] = None
                items.append(d)
            return {"total": total, "page": page, "size": size, "items": items}
        finally:
            con.close()

    # ---------------------------------------------------------------- LLM settings page
    def llm_info(self) -> dict:
        from .store import Store
        c = self.cfg.get("llm") or {}
        env = c.get("api_key_env") or "LLM_API_KEY"
        store = Store(self.db_path, self.raw_dir)
        try:
            override = store.get_meta("llm_enabled")
            last = store.get_meta("llm_last_check")
        finally:
            store.close()
        try:
            checked = json.loads(last) if last else None
        except ValueError:
            checked = None
        return {"base_url": c.get("base_url"), "model": c.get("model"), "key_env": env,
                "key_found": bool(os.environ.get(env)),
                "enabled": (override == "1") if override is not None else bool(c.get("enabled")),
                "enabled_source": "app" if override is not None else "config",
                "last_check": checked, "running": bool(self.llm_thread and self.llm_thread.is_alive())}

    def llm_check_now(self) -> dict:
        if self.llm_thread and self.llm_thread.is_alive():
            raise AppError("بررسی مدل در جریان است؛ کمی صبر کنید", 409)
        self.llm_thread = threading.Thread(target=self._llm_run, daemon=True)
        self.llm_thread.start()
        return {"started": True}

    def _llm_run(self) -> None:
        from .store import Store
        from . import llm_check
        store = Store(self.db_path, self.raw_dir)
        try:
            res = llm_check.check(self.cfg.get("llm") or {})
            brief = {k: res.get(k) for k in ("base_url", "model", "has_key", "state", "reason", "probe_status",
                                             "models_status", "model_listed", "checked_at")}
            brief["checked_at"] = utcnow()
            u = res.get("usage") or {}
            if u:
                brief["account"] = {"budget_usd": (u.get("limits") or {}).get("usd_per_day"),
                                    "rpm": ((u.get("limits") or {}).get("requests_per_minute") or {}).get("key"),
                                    "spent_today": (u.get("today") or {}).get("spent_usd")}
            brief["message"] = _llm_message(res.get("probe_body") or "")
            store.set_meta("llm_last_check", json.dumps(brief, ensure_ascii=False))
            store.audit("app", "llm_check", {"state": brief["state"], "model": brief["model"]})
        except Exception as e:  # noqa: BLE001 - the page needs the message, not a crash
            store.set_meta("llm_last_check", json.dumps({"state": "error", "reason": str(e)[:300], "model": ""}, ensure_ascii=False))
        finally:
            store.close()

    def llm_toggle(self, enabled: bool) -> dict:
        from .store import Store
        store = Store(self.db_path, self.raw_dir)
        try:
            if enabled:
                if not os.environ.get((self.cfg.get("llm") or {}).get("api_key_env") or "LLM_API_KEY"):
                    raise AppError("کلید مدل در محیط برنامه نیست؛ آن را به‌عنوان LLM_API_KEY در Secrets بگذارید و برنامه را دوباره اجرا کنید", 400)
                last = store.get_meta("llm_last_check")
                state = None
                try:
                    state = (json.loads(last) or {}).get("state") if last else None
                except ValueError:
                    state = None
                if state != "ready":
                    raise AppError("پیش از روشن کردن، «بررسی وضعیت» را بزنید؛ مدل باید ready باشد (اکنون: "
                                   + (state or "بررسی نشده") + ")", 400)
            store.set_meta("llm_enabled", "1" if enabled else "0")
            store.audit("app", "llm_toggle", {"enabled": bool(enabled)})
        finally:
            store.close()
        return {"enabled": bool(enabled)}

    # ---------------------------------------------------------------- sources & schedule
    def _registry(self) -> dict:
        from .source_audit import load_registry
        p = self.root / (self.cfg.get("audit") or {}).get("registry", "data/source_registry.yaml")
        return load_registry(p) if p.exists() else {"node": "outside", "sources": []}

    def sources(self) -> dict:
        from .store import Store
        from .source_audit import latest
        reg = self._registry()
        node = reg.get("node", "outside")
        store = Store(self.db_path, self.raw_dir)
        try:
            access = latest(store, node)
            plan = [dict(r) for r in store.db.execute(
                "SELECT * FROM crawl_schedule ORDER BY blocked IS NOT NULL, priority DESC LIMIT 200")]
        finally:
            store.close()
        return {"node": node, "running": bool(self.sources_thread and self.sources_thread.is_alive()),
                "state": dict(self.sources_state), "access": access, "plan": plan}

    def start_source_audit(self, only=None) -> dict:
        if self.sources_thread and self.sources_thread.is_alive():
            raise AppError("ممیزی دسترسی در جریان است؛ کمی صبر کنید", 409)
        if not self._registry().get("sources"):
            raise AppError("فهرست منابع خالی است؛ data/source_registry.yaml را پر کنید", 400)
        self.sources_state = {"running": True, "started": tg_now(), "error": None}
        self.sources_thread = threading.Thread(target=self._audit_run, args=(only,), daemon=True)
        self.sources_thread.start()
        return {"started": True}

    def _audit_run(self, only) -> None:
        from .store import Store
        from . import schedule, source_audit
        store = Store(self.db_path, self.raw_dir)
        try:
            reg = self._registry()
            node = reg.get("node", "outside")
            rows = source_audit.audit(store, reg, node=node, timeout=float((self.cfg.get("audit") or {}).get("timeout_s", 10)),
                                      only=only, proxy=(self.cfg.get("fetch") or {}).get("proxy"))
            source_audit.save(store, rows, node)
            schedule.rebuild(store, self.cfg, reg)
            self.sources_state = {"running": False, "checked": len(rows),
                                  "verdicts": {v: sum(1 for r in rows if r["verdict"] == v)
                                               for v in sorted({r["verdict"] for r in rows})}, "error": None}
        except Exception as e:  # keep the app alive; the message is shown in the page
            self.sources_state = {"running": False, "error": str(e)[:300]}
        finally:
            store.close()

    # ---------------------------------------------------------------- dispatch
    def handle(self, method: str, path: str, q: dict, b: dict):
        """Returns (http_code, json-serialisable payload)."""
        try:
            return 200, self._route(method, path, q, b or {})
        except AppError as e:
            return e.code, {"error": str(e)}
        except ValueError as e:
            return 400, {"error": str(e)}
        except Exception as e:  # noqa: BLE001 - a bug must answer, not drop the connection
            print(f"api error {method} {path}: {type(e).__name__}: {e}")
            return 500, {"error": f"خطای داخلی: {type(e).__name__}"}

    def _route(self, method, path, q, b):
        R = (method, path)
        if R == ("GET", "/api/overview"):
            return self.overview()
        if R == ("GET", "/api/channels"):
            return {"items": self.channels()}
        if R == ("GET", "/api/job"):
            return self.jobs.status(int(q.get("after") or 0))
        if R == ("GET", "/api/runs"):
            con = tg_connect(self.db_path)
            try:
                return {"items": [self._run_row(r) for r in con.execute("SELECT * FROM tg_runs ORDER BY run_id DESC LIMIT 30")]}
            finally:
                con.close()
        m = re.fullmatch(r"/api/runs/(\d+)", path)
        if method == "GET" and m:
            con = tg_connect(self.db_path)
            try:
                rows = con.execute("SELECT r.*, COALESCE(c.title, c.name, c.username) title, c.username FROM tg_run_channels r"
                                   " JOIN tg_channels c ON c.ch_id=r.ch_id WHERE run_id=? ORDER BY r.rowid", (int(m.group(1)),))
                return {"items": [dict(r, status_fa=TG_STATUS_FA.get(r["status"], r["status"])) for r in rows]}
            finally:
                con.close()
        if R == ("GET", "/api/posts"):
            return self.posts(q)
        if R == ("GET", "/api/exports"):
            return {"items": self.exports()}
        if R == ("GET", "/api/settings"):
            con = tg_connect(self.db_path)
            try:
                return tg_public_settings(tg_settings(con))
            finally:
                con.close()
        if R == ("GET", "/api/tg/status"):
            return self.login.status()
        if R == ("GET", "/api/sources"):
            return self.sources()
        if R == ("GET", "/api/llm"):
            return self.llm_info()
        if R == ("GET", "/api/alerts"):
            return self.alerts_state()
        if method != "POST":
            raise AppError("مسیر پیدا نشد", 404)
        # ------------------------------------------------ writes
        if path == "/api/settings":
            if self.jobs.running():
                raise AppError("هنگام اجرای استخراج نمی‌توان تنظیمات را تغییر داد", 409)
            con = tg_connect(self.db_path)
            try:
                return tg_public_settings(tg_save_settings(con, b))
            finally:
                con.close()
        if path == "/api/jobs/start":
            ids = [int(x) for x in b.get("ch_ids") or []]
            return self.jobs.start(b.get("mode", "update"), ids or None, b.get("method") or None)
        if path == "/api/jobs/cancel":
            self.jobs.cancel.set()
            return {"cancelling": self.jobs.running()}
        if path == "/api/sources/audit":
            return self.start_source_audit(b.get("sources") or None)
        if path == "/api/llm/check":
            return self.llm_check_now()
        if path == "/api/llm/toggle":
            return self.llm_toggle(bool(b.get("enabled")))
        if path == "/api/alerts/settings":
            return self.alerts_save(b)
        if path == "/api/alerts/test":
            ch = b.get("channel")
            if ch not in ("telegram", "bale", "email", "webhook"):
                raise AppError("کانال نامعتبر است", 400)
            return self.alerts_test(ch)
        if path == "/api/alerts/run":
            return self.alerts_run_now()
        if path == "/api/export":
            return self.export(b)
        if path == "/api/tg/send_code":
            return self.login.send_code(b.get("phone", ""))
        if path == "/api/tg/sign_in":
            return self.login.sign_in(b.get("code", ""), b.get("password", ""))
        if path == "/api/tg/logout":
            return self.login.logout()
        if path.startswith("/api/channels/"):
            if self.jobs.running() and path != "/api/channels/set":
                raise AppError("هنگام اجرای استخراج نمی‌توان فهرست را تغییر داد", 409)
            con = tg_connect(self.db_path)
            try:
                return self._channels_write(con, path, b)
            finally:
                con.close()
        raise AppError("مسیر پیدا نشد", 404)

    def _channels_write(self, con, path, b):
        ids = [int(x) for x in b.get("ch_ids") or []]
        qm = ",".join("?" * len(ids))
        if path == "/api/channels/set":
            if not ids:
                raise AppError("کانالی انتخاب نشده است")
            con.execute(f"UPDATE tg_channels SET enabled=? WHERE ch_id IN ({qm})", (int(bool(b.get("enabled"))), *ids))
            con.commit()
            return {"updated": len(ids)}
        if path == "/api/channels/add":
            p = tg_parse_link(b.get("link"))
            if not p.get("key"):
                raise AppError("لینک یا یوزرنیم تلگرام نامعتبر است (نمونه: https://t.me/asanbar یا ‎@asanbar)")
            if con.execute("SELECT 1 FROM tg_channels WHERE key=?", (p["key"],)).fetchone():
                raise AppError("این کانال در فهرست هست")
            st = tg_import_channels(con, [{"link": b["link"], "name": b.get("name"), "section": b.get("section"),
                                          "category": b.get("category"), "declared_type": b.get("declared_type")}])
            return st
        if path == "/api/channels/import":
            name = b.get("filename") or "list.xlsx"
            try:
                data = base64.b64decode(b.get("b64") or "", validate=True)
            except ValueError as e:
                raise AppError("فایل خراب است") from e
            if not data or len(data) > 20_000_000:
                raise AppError("فایل خالی یا بزرگ‌تر از ۲۰ مگابایت است")
            rows = tg_read_channel_file(data, name)
            if not rows:
                raise AppError("در فایل ستونی با لینک یا یوزرنیم تلگرام پیدا نشد")
            return tg_import_channels(con, rows)
        if path in ("/api/channels/delete", "/api/channels/reset"):
            if not ids:
                raise AppError("کانالی انتخاب نشده است")
            con.execute(f"DELETE FROM tg_posts WHERE ch_id IN ({qm})", ids)
            con.execute(f"DELETE FROM tg_post_versions WHERE ch_id IN ({qm})", ids)
            if path.endswith("delete"):
                con.execute(f"DELETE FROM tg_channels WHERE ch_id IN ({qm})", ids)
            else:
                con.execute(f"UPDATE tg_channels SET hi_mark=NULL, lo_mark=NULL, backfill_done=0, status=CASE WHEN kind IN"
                            f" ('bot','invalid') THEN 'skipped' ELSE 'new' END, last_error=NULL, last_new=0 WHERE ch_id IN ({qm})", ids)
                for i in ids:
                    tg_refresh_counts(con, i)
            con.commit()
            return {"done": len(ids)}
        raise AppError("مسیر پیدا نشد", 404)

    def page(self) -> str:
        html = (Path(__file__).with_name("app_ui.html")).read_text(encoding="utf-8")
        return (html.replace("__TOKEN__", self.token).replace("__TITLE__", APP_TITLE)
                .replace("__VERSION__", APP_VERSION).replace("__REVIEW__", self.review_url or ""))


# -------------------------------------------------------------------- HTTP server
def make_app_server(app: FreightApp, host: str = "127.0.0.1", port: int = 8780,
                    extra_hosts: tuple | list = ()):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import fnmatch
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}", f"{host}:{port}"}
    patterns = [h.strip() for h in list(extra_hosts) + [h.strip() for h in
                (__import__("os").environ.get("FREIGHT_ALLOWED_HOSTS") or "").split(",")] if h.strip()]

    def host_ok(name: str) -> bool:
        return name in allowed_hosts or any(fnmatch.fnmatchcase(name, p) for p in patterns)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def _guard(self, u) -> bool:
            password = os.environ.get("APP_PASSWORD")
            if password:
                ok = False
                h = self.headers.get("Authorization") or ""
                if h.startswith("Basic "):
                    try:
                        user, _, given = base64.b64decode(h[6:]).decode("utf-8").partition(":")
                        ok = user == "admin" and given == password
                    except Exception:  # noqa: BLE001 - bad header means not authorised
                        ok = False
                if not ok:
                    self._send(401, "login required".encode("utf-8"), "text/plain; charset=utf-8",
                               {"WWW-Authenticate": 'Basic realm="kashfe-bar", charset="UTF-8"'})
                    return False
            if not host_ok(self.headers.get("Host") or ""):
                self._send(403, b"forbidden host", "text/plain")
                return False
            if u.path.startswith("/api/") and self.headers.get("X-Token") != app.token:
                self._json(403, {"error": "توکن نامعتبر؛ صفحه را دوباره باز کنید"})
                return False
            return True

        def do_GET(self):
            u = urlparse(self.path)
            if not self._guard(u):
                return
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path in ("/", "/index.html"):
                return self._send(200, app.page().encode("utf-8"), "text/html; charset=utf-8")
            if u.path == "/download":
                if q.get("t") != app.token:
                    return self._send(403, b"bad token", "text/plain")
                try:
                    p = app.download_path(q.get("f", ""))
                except AppError as e:
                    return self._send(e.code, str(e).encode("utf-8"), "text/plain; charset=utf-8")
                return self._send(200, p.read_bytes(),
                                  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                  {"Content-Disposition": f'attachment; filename="{p.name}"'})
            if u.path.startswith("/api/"):
                return self._json(*app.handle("GET", u.path, q, {}))
            self._send(404, b"not found", "text/plain")

        def do_POST(self):
            u = urlparse(self.path)
            if not self._guard(u):
                return
            n = int(self.headers.get("Content-Length") or 0)
            if n > 30_000_000:
                return self._json(413, {"error": "درخواست بزرگ است"})
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except ValueError:
                return self._json(400, {"error": "JSON نامعتبر"})
            self._json(*app.handle("POST", u.path, {}, body))

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def run_app(cfg: dict, root: Path, host: str = "127.0.0.1", port: int = 8780, open_browser: bool = False,
            review: bool = True, allow_hosts: tuple | list = ()) -> None:
    review_url = None
    if review:
        rport = port + 1
        ready = threading.Event()

        def serve_review():
            from .pipeline import Pipeline
            from .review import make_server
            from .store import Store
            P = cfg["paths"]
            try:
                store = Store(root / P["db"], root / P["raw_dir"])
                pipe = Pipeline(cfg, store, Gazetteer(root / P["gazetteer"]))
                srv, _ = make_server(pipe, store, host, rport)
            except OSError as e:
                print(f"review queue not started: {e}")
                ready.set()
                return
            ready.set()
            srv.serve_forever()
        threading.Thread(target=serve_review, daemon=True).start()
        ready.wait(10)
        review_url = f"http://{host}:{rport}/"
    app = FreightApp(cfg, root, review_url=review_url)
    srv = make_app_server(app, host, port, allow_hosts)

    def scheduler():
        while True:
            time.sleep(20)
            try:
                app.scheduler_tick()
            except Exception as e:
                print("scheduler:", e)
    threading.Thread(target=scheduler, daemon=True).start()
    url = f"http://{host}:{port}/"
    print(f"{APP_TITLE} -> {url}   (Ctrl+C to stop)")
    if host not in ("127.0.0.1", "localhost", "::1"):
        if os.environ.get("APP_PASSWORD"):
            print("login is on: user 'admin' with the APP_PASSWORD value")
        else:
            print("warning: the app has no login; set APP_PASSWORD before publishing it")
    if open_browser:
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.jobs.cancel.set()
        srv.server_close()
