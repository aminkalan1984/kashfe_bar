"""Excel output for the Telegram collector: one sheet per channel plus index, new posts and freight ads.

Every text cell is written with write_string (no formula injection), control characters are removed,
cells are cut at Excel's 32,767-character limit (marked), sheets are right-to-left.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from .telegram import (TG_CLASS_FA, TG_KIND_FA, TG_MODE_FA, TG_STATUS_FA, tg_channels, tg_jalali_str, tg_parse_date,
                       tg_tehran, tg_is_freight)

XL_MAX_CELL = 32_000
XL_MAX_ROWS = 1_048_000
_XL_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

XL_POST_COLS = [("شناسه پست", 9), ("تاریخ شمسی", 11), ("ساعت تهران", 8), ("تاریخ و ساعت UTC", 17),
                ("متن پست", 70), ("نوع محتوا", 11), ("رسانه / پیوست", 28), ("بازدید", 9), ("بازارسال", 8),
                ("پاسخ‌ها", 7), ("نویسنده / فرستنده", 18), ("بازارسال از", 20), ("پاسخ به پست", 9),
                ("ویرایش‌شده", 8), ("هشتگ‌ها", 16), ("پیوندهای داخل متن", 28), ("تلفن‌ها", 16),
                ("کشف بار: دسته", 15), ("اطمینان", 7), ("مبدأ", 12), ("مقصد", 12), ("کالا", 14),
                ("وزن (تن)", 8), ("کانتینر", 7), ("روش حمل", 9), ("بین‌المللی", 8), ("پیوند پست", 30),
                ("زمان دریافت (UTC)", 17), ("روش دریافت", 8), ("تازه در آخرین اجرا", 9)]

XL_INDEX_COLS = [("ردیف", 6), ("نام (فهرست)", 30), ("عنوان در تلگرام", 28), ("یوزرنیم / لینک", 24), ("بخش", 22),
                 ("نوع (فهرست)", 10), ("نوع لینک", 9), ("دسته محتوا", 20), ("زبان / کشور", 16), ("اعضا (تلگرام)", 11),
                 ("فعال", 6), ("وضعیت", 16), ("روش", 6), ("پست ذخیره‌شده", 10), ("آگهی بار", 8),
                 ("اولین پست", 11), ("آخرین پست", 15), ("آخرین به‌روزرسانی", 15), ("تازه در آخرین اجرا", 9),
                 ("تاریخچه کامل؟", 9), ("توضیح / خطا", 40), ("شیت", 18)]


def xl_clean(v) -> str:
    s = _XL_CTRL.sub("", "" if v is None else str(v))
    return s if len(s) <= XL_MAX_CELL else s[:XL_MAX_CELL] + " …[بریده شد؛ متن کامل در پایگاه داده]"


def xl_sheet_name(ch: dict, used: set) -> str:
    base = ch.get("username") or ("invite_" + (ch.get("invite_hash") or str(ch["ch_id"]))[:10])
    base = re.sub(r"[\[\]:*?/\\']", "_", base)
    name = f"{(ch.get('row_no') or ch['ch_id']):03d}_{base}"[:31]
    k, n = name, 2
    while k.lower() in used:
        k = f"{name[:27]}_{n}"
        n += 1
    used.add(k.lower())
    return k


def _xl_fields(raw: str | None) -> dict:
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def xl_post_row(r, last_run: int | None) -> list:
    f = _xl_fields(r["fields"])
    t = tg_tehran(r["date"])
    return [r["msg_id"], tg_jalali_str(r["date"]), f"{t:%H:%M}" if t else "", r["date"] or "", r["text"] or "",
            r["media_type"] or "", r["media"] or "", r["views"], r["forwards"], r["replies"], r["author"] or "",
            r["forwarded_from"] or "", r["reply_to"], "بله" if r["edited"] else "", r["hashtags"] or "",
            r["links"] or "", "، ".join(f.get("phones") or []), TG_CLASS_FA.get(r["klass"], r["klass"] or ""),
            r["class_conf"], f.get("origin") or "", f.get("destination") or "", f.get("commodity") or "",
            f.get("quantity_t"), f.get("containers"), TG_MODE_FA.get(f.get("mode"), f.get("mode") or ""),
            ("بله" if f.get("international") else "خیر") if f else "", r["url"] or "", r["fetched_at"] or "",
            r["method"] or "", "بله" if last_run and r["run_id"] == last_run else ""]


def export_excel(con, out_path, *, ch_ids=None, date_from: str | None = None, date_to: str | None = None,
                 freight_only: bool = False, include_empty: bool = False, title: str = "سامانه کشف بار هوشمند") -> dict:
    import xlsxwriter
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    d1 = tg_parse_date(date_from) if date_from else None
    d2 = tg_parse_date(date_to) if date_to else None
    # dates are Tehran calendar days; posts are stored in UTC
    lo = (dt.datetime.combine(d1, dt.time()) - dt.timedelta(hours=3, minutes=30)).strftime("%Y-%m-%d %H:%M:%S") if d1 else None
    hi = (dt.datetime.combine(d2 + dt.timedelta(days=1), dt.time()) - dt.timedelta(hours=3, minutes=30)).strftime("%Y-%m-%d %H:%M:%S") if d2 else None
    where, args = ["1=1"], []
    if lo:
        where.append("date >= ?")
        args.append(lo)
    if hi:
        where.append("date < ?")
        args.append(hi)
    if freight_only:
        where.append("klass LIKE 'DEMAND%'")
    W = " AND ".join(where)
    last_run = con.execute("SELECT MAX(run_id) m FROM tg_runs WHERE status IN ('finished','cancelled')").fetchone()["m"]
    chans = tg_channels(con, ch_ids)
    counts = {r["ch_id"]: r["n"] for r in con.execute(f"SELECT ch_id, COUNT(*) n FROM tg_posts WHERE {W} GROUP BY ch_id", args)}

    wb = xlsxwriter.Workbook(str(out_path), {"constant_memory": True, "strings_to_formulas": False,
                                             "strings_to_urls": False})
    F = {"h": wb.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#1F3A5F", "text_wrap": True,
                             "valign": "vcenter", "align": "center", "border": 1, "font_name": "Tahoma", "reading_order": 2}),
         "t": wb.add_format({"text_wrap": True, "valign": "top", "font_name": "Tahoma", "reading_order": 2}),
         "c": wb.add_format({"valign": "top", "font_name": "Tahoma", "reading_order": 2}),
         "n": wb.add_format({"valign": "top", "num_format": "#,##0", "font_name": "Tahoma"}),
         "title": wb.add_format({"bold": True, "font_size": 16, "font_color": "#1F3A5F", "font_name": "Tahoma", "reading_order": 2}),
         "k": wb.add_format({"bold": True, "font_name": "Tahoma", "bg_color": "#EAF0F7", "reading_order": 2, "valign": "top"}),
         "link": wb.add_format({"font_color": "#1565C0", "underline": 1, "font_name": "Tahoma", "valign": "top"}),
         "new": wb.add_format({"valign": "top", "bg_color": "#FDE3C8", "font_name": "Tahoma", "reading_order": 2}),
         "ok": wb.add_format({"valign": "top", "font_color": "#2E7D32", "font_name": "Tahoma", "reading_order": 2}),
         "bad": wb.add_format({"valign": "top", "font_color": "#C62828", "font_name": "Tahoma", "reading_order": 2})}

    def header(ws, cols):
        ws.right_to_left()
        for i, (h, w) in enumerate(cols):
            ws.set_column(i, i, w)
            ws.write_string(0, i, h, F["h"])
        ws.set_row(0, 32)
        ws.freeze_panes(1, 0)

    def put(ws, r, c, v, fmt=None):
        if v is None or v == "":
            ws.write_blank(r, c, None, fmt or F["c"])
        elif isinstance(v, bool):
            ws.write_string(r, c, "بله" if v else "خیر", fmt or F["c"])
        elif isinstance(v, (int, float)):
            ws.write_number(r, c, v, fmt or F["n"])
        else:
            ws.write_string(r, c, xl_clean(v), fmt or F["c"])

    def post_rows(ws, rows, start=1, extra_first=None):
        n = 0
        for r in rows:
            row = xl_post_row(r, last_run)
            if extra_first is not None:
                row = extra_first(r) + row
            rr = start + n
            if rr >= XL_MAX_ROWS:
                ws.write_string(rr, 0, "سقف ردیف Excel؛ بقیه پست‌ها در پایگاه داده هستند", F["bad"])
                break
            for c, v in enumerate(row):
                fmt = F["t"] if isinstance(v, str) and len(v) > 60 else None
                if c == len(row) - 1 and v == "بله":
                    fmt = F["new"]
                put(ws, rr, c, v, fmt)
            n += 1
        return n

    # ---- 1. guide
    ws = wb.add_worksheet("راهنما")
    ws.right_to_left()
    ws.set_column(0, 0, 26)
    ws.set_column(1, 1, 110)
    ws.write_string(0, 0, title, F["title"])
    total = sum(counts.values())
    info = [("تاریخ ساخت فایل", tg_jalali_str(dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), True) + " (تهران)"),
            ("تعداد کانال در فهرست", str(len(chans))),
            ("کانال دارای پست", str(sum(1 for c in chans if counts.get(c["ch_id"])))),
            ("تعداد پست در این فایل", f"{total:,}"),
            ("فیلتر تاریخ", f"{date_from or 'ابتدا'} تا {date_to or 'امروز'} (روز تقویمی تهران)"),
            ("فقط آگهی‌های بار", "بله" if freight_only else "خیر"),
            ("شیت «فهرست کانال‌ها»", "وضعیت هر کانال، تعداد پست، آخرین پست و پیوند به شیت آن کانال."),
            ("شیت «تازه‌ها»", "پست‌هایی که در آخرین اجرای استخراج یا به‌روزرسانی اضافه شدند (همه کانال‌ها)."),
            ("شیت «آگهی‌های بار»", "پست‌هایی که موتور قاعده‌محور سامانه «تقاضای حمل» تشخیص داده است، با مبدأ، مقصد، کالا و وزن."),
            ("شیت هر کانال", "همه پست‌های ذخیره‌شده همان کانال، از جدید به قدیم. ستون «تازه در آخرین اجرا» نارنجی است."),
            ("درباره ستون‌های کشف بار", "خروجی خودکار قاعده‌محور است و فقط برای متن فارسی کار می‌کند؛ پیش از تماس، متن اصلی را بخوانید. "
                                        "آگهی پیام‌رسان (رده D) بدون تأیید تماس معتبر فرض نمی‌شود."),
            ("حریم خصوصی", "این فایل شماره تلفن و نام اشخاص را دارد؛ فقط برای کار تجاری مجاز و با رعایت قوانین نگه دارید و منتشر نکنید.")]
    for i, (k, v) in enumerate(info, start=2):
        ws.write_string(i, 0, k, F["k"])
        ws.write_string(i, 1, v, F["t"])

    # ---- 2. index
    used = {"راهنما", "فهرست کانال‌ها", "تازه‌ها", "آگهی‌های بار"}
    names = {}
    for ch in chans:
        if counts.get(ch["ch_id"]) or include_empty:
            names[ch["ch_id"]] = xl_sheet_name(ch, used)
    ws = wb.add_worksheet("فهرست کانال‌ها")
    header(ws, XL_INDEX_COLS)
    for i, ch in enumerate(chans, start=1):
        st = ch["status"] or "new"
        row = [ch["row_no"], ch["name"] or "", ch["title"] or "", ch["username"] or ch["link"], ch["section"] or "",
               ch["declared_type"] or "", TG_KIND_FA.get(ch["kind"], ch["kind"]), ch["category"] or "",
               ch["language"] or "", ch["subscribers"], "بله" if ch["enabled"] else "خیر", TG_STATUS_FA.get(st, st),
               ch["method"] or "", counts.get(ch["ch_id"], 0), ch["n_freight"] or 0, tg_jalali_str(ch["first_post_at"]),
               tg_jalali_str(ch["last_post_at"], True), tg_jalali_str(ch["last_update_at"], True),
               ch["last_new"] if ch["last_run_id"] == last_run else 0, "بله" if ch["backfill_done"] else "خیر",
               ch["last_error"] or ""]
        for c, v in enumerate(row):
            fmt = F["ok"] if c == 11 and st == "ok" else (F["bad"] if c == 11 and st not in ("ok", "new", "partial") else None)
            put(ws, i, c, v, fmt)
        if ch["ch_id"] in names:
            ws.write_url(i, len(row), f"internal:'{names[ch['ch_id']]}'!A1", F["link"], string=names[ch["ch_id"]])
        else:
            ws.write_string(i, len(row), "— (بدون پست)", F["c"])
    ws.autofilter(0, 0, max(1, len(chans)), len(XL_INDEX_COLS) - 1)

    chmeta = {c["ch_id"]: c for c in chans}
    idset = ",".join(str(c["ch_id"]) for c in chans) or "0"
    lead = [("کانال", 22), ("یوزرنیم", 16)]
    first = lambda r: [chmeta[r["ch_id"]]["title"] or chmeta[r["ch_id"]]["name"] or "",  # noqa: E731
                       chmeta[r["ch_id"]]["username"] or chmeta[r["ch_id"]]["key"]]

    # ---- 3. new in last run
    ws = wb.add_worksheet("تازه‌ها")
    header(ws, lead + XL_POST_COLS)
    n_new = 0
    if last_run:
        rows = con.execute(f"SELECT * FROM tg_posts WHERE run_id=? AND ch_id IN ({idset}) AND {W} ORDER BY date DESC",
                           (last_run, *args))
        n_new = post_rows(ws, rows, extra_first=first)
    if not n_new:
        ws.write_string(1, 0, "در آخرین اجرا پست تازه‌ای اضافه نشد.", F["c"])
    ws.autofilter(0, 0, max(1, n_new), len(lead + XL_POST_COLS) - 1)

    # ---- 4. freight ads
    ws = wb.add_worksheet("آگهی‌های بار")
    header(ws, lead + XL_POST_COLS)
    rows = con.execute(f"SELECT * FROM tg_posts WHERE klass LIKE 'DEMAND%' AND ch_id IN ({idset}) AND {W} ORDER BY date DESC", args)
    n_fr = post_rows(ws, rows, extra_first=first)
    if not n_fr:
        ws.write_string(1, 0, "آگهی باری تشخیص داده نشد.", F["c"])
    ws.autofilter(0, 0, max(1, n_fr), len(lead + XL_POST_COLS) - 1)

    # ---- 5. one sheet per channel
    per = {}
    for ch in chans:
        if ch["ch_id"] not in names:
            continue
        ws = wb.add_worksheet(names[ch["ch_id"]])
        header(ws, XL_POST_COLS)
        rows = con.execute(f"SELECT * FROM tg_posts WHERE ch_id=? AND {W} ORDER BY msg_id DESC", (ch["ch_id"], *args))
        n = post_rows(ws, rows)
        if not n:
            ws.write_string(1, 0, TG_STATUS_FA.get(ch["status"], ch["status"] or "") + " — " + (ch["last_error"] or "پستی ذخیره نشده"), F["c"])
        ws.autofilter(0, 0, max(1, n), len(XL_POST_COLS) - 1)
        per[names[ch["ch_id"]]] = n
    wb.close()
    return {"file": str(out_path), "channels": len(chans), "sheets": len(per), "posts": total, "new": n_new,
            "freight": n_fr, "per_sheet": per}
