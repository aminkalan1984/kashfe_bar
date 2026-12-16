"""Rule-based classification: shipper demand / broker / supply-or-other, tender types, international flag."""
from __future__ import annotations

import math
import re

from .normalize import kw

DEMAND = [("نیازمند(?:یم)?", 2.0), ("نیاز به حمل", 2.0), ("استعلام (?:نرخ|قیمت|حمل)", 2.0),
          ("دعوت به (?:مناقصه|همکاری)", 2.0), ("مناقصه", 1.5), ("فراخوان", 1.5), ("درخواست حمل", 2.0),
          ("بار (?:داریم|موجود است|آماده است)", 1.0), ("حمل (?:می خواهیم|میخواهیم)", 2.0),
          ("قیمت پیشنهادی", 1.0), ("جهت حمل", 1.0), ("ارسال بار", 1.0)]
SUPPLY = [("پذیرش بار", 2.5), ("قبول بار", 2.5), ("ناوگان آماده", 2.0), ("کامیون خالی", 2.5),
          ("ظرفیت خالی", 2.0), ("بار برگشت", 1.5), ("اعلام آمادگی", 1.0), ("آماده حمل بار شما", 2.5),
          ("انجام کلیه امور", 1.5), ("خدمات (?:ترخیص|حمل|فورواردری)", 1.5), ("با بهترین نرخ", 1.5),
          ("همه مسیرها", 1.0), ("نمایندگی (?:حمل|کشتیرانی)", 1.0), ("رزرو (?:فضا|کانتینر) (?:برای|جهت) شما", 2.0)]
BROKER = [("کمیسیون", 2.0), ("واسطه", 1.5), ("دلال", 2.0), ("پورسانت", 2.0)]
VEHICLE = "(?:کامیون|تریلی|تریلر|ناوگان|ماشین|کشنده|واگن)"

FREIGHT_TENDER = ["حمل", "ترابری", "حمل و نقل", "فورواردر", "فورواردری", "ترخیص", "کشتیرانی", "چارتر",
                  "باربری", "اجاره کشتی", "حمل کانتینری", "حمل یکسره", "ترانزیت"]
FOREIGN_PROC = ["خرید خارجی", "تامین کالای خارجی", "تأمین کالای خارجی", "ساخت خارج", "خارجی", "original",
                "اعتبار اسنادی", "گشایش اعتبار", "LC", "ال سی"]
EPC = ["EPC", "طراحی تامین ساخت", "طراحی، تامین", "طراحی تأمین ساخت", "تامین تجهیزات", "تأمین تجهیزات",
       "نصب و راه اندازی", "اجرای طرح"]
EXPORT_SALE = ["مزایده صادراتی", "فروش صادراتی", "عرضه صادراتی", "فروش به صورت صادراتی", "رینگ صادراتی"]
DOMESTIC_ONLY = ["تولید داخل", "ساخت داخل"]
INTL_WORDS = ["بین المللی", "ترانزیت", "صادرات", "صادراتی", "واردات", "وارداتی", "ترخیص", "TIR", "CMR",
              "خارج از کشور", "گمرک"]
# A container moves inside Iran too ('بار: کانتینر 40 فوت' on Delijan -> Salfchegan).
# It counts as international only with a gateway: a port, a border, a customs office or a foreign place.
CONTAINER_WORDS = ["کانتینر"]
GATEWAY_WORDS = ["گمرک", "ترخیص", "مرز", "مرزی", "بندری", "اسکله", "خارج از کشور", "بین المللی",
                 "صادرات", "صادراتی", "واردات", "وارداتی", "ترانزیت", "TIR", "CMR",
                 "بازرگان", "دوغارون", "آستارا", "میرجاوه", "سرخس", "اینچه برون", "نوردوز", "باشماق",
                 "پرویزخان", "خسروی", "شلمچه", "مهران", "تمرچین", "باجگیران", "لطف آباد", "جلفا", "ماهیرود"]
LATIN_MODEL = re.compile(r"(?<![A-Za-z])[A-Z]{2,}[\-]?[0-9][A-Z0-9\-]{2,}")
# Fleet catalogue lines: 'ناوگان: تریلی (کفی 12.20 , ترانزیت چادری 12.20)'.
# These list the truck types a board accepts, so words like 'ترانزیت' or 'کانتینر' here
# say nothing about the route. Drop the catalogue before the international keyword scan.
_FLEET_LABEL = re.compile(r"ناوگان\s*:")
_FLEET_CONT = re.compile(r"^[ \t]*,")
_VEH = ("بغلدار|چادری|کفی|تریلی|تانکر|یخچالی|کمپرسی|مسقف|کمرشکن|بونکر|خودرو بر|کانتینر بر|نیم لبه")
# 'ترانزیت' is also a truck type on load boards ('... ترانزیت و بغلدار', or a bare trailing
# 'ترانزیت'). Only a transit word tied to a border, a country or a preposition stays evidence.
_TRANSIT_TRUCK = re.compile(r"ترانزیت\s*(?:(?:و|یا)\s+)?(?:%s)|(?:%s)\s*(?:و\s+|یا\s+)?ترانزیت|ترانزیت[ \t]*(?=\n|$)"
                           % (_VEH, _VEH))


def without_fleet_lines(text: str) -> str:
    """Drop the fleet catalogue: the 'ناوگان:' list and its vehicle option names.

    The catalogue is written in two shapes: on its own lines, or inline with the route.
    It names truck types such as 'ترانزیت چادری' or 'تیغه کانتینر بر' that say nothing
    about the route. A truck-type word glued to 'ترانزیت' is dropped as well.
    """
    lines = [ln for ln in text.split("\n") if not _FLEET_CONT.match(ln)]
    text = "\n".join(lines)
    i = 0
    while True:
        m = _FLEET_LABEL.search(text, i)
        if not m:
            break
        k = m.end()
        while k < len(text) and text[k] in " \n\t":
            k += 1
        paren = text.find("(", k)
        end = None
        if paren != -1 and paren - k <= 40:
            depth = 0
            for p in range(paren, len(text)):
                depth += {"(": 1, ")": -1}.get(text[p], 0)
                if depth == 0:
                    end = p + 1
                    break
        if end is None:  # no catalogue here: drop the rest of this line
            nl = text.find("\n", m.end())
            end = len(text) if nl == -1 else nl
        text = text[:m.start()] + text[end:]
        i = m.start()
    return _TRANSIT_TRUCK.sub(" ", text)


def _w(text: str, word: str) -> re.Match | None:
    return re.search(r"(?<!\w)" + kw(word) + r"(?!\w)", text, re.I)


def _score(text: str, table: list) -> tuple[float, list[str]]:
    s, why = 0.0, []
    for pat, w in table:
        if _w(text, pat):
            s += w
            why.append(pat)
    return s, why


def classify_post(text: str, fields: dict, behaviour: dict | None = None) -> dict:
    """Classify a free-text post/ad. behaviour: {'ads_7d': int, 'routes_7d': int} for the same contact."""
    d, why_d = _score(text, DEMAND)
    s, why_s = _score(text, SUPPLY)
    b, why_b = _score(text, BROKER)
    for m in re.finditer(kw("آماده بارگیری"), text):
        before = text[max(0, m.start() - 25): m.start()]
        if re.search(VEHICLE, before):
            s += 2.5
            why_s.append("وسیله نقلیه آماده بارگیری")
        elif re.search(r"(?<!\w)بار(?!\w)", before):
            d += 1.0
            why_d.append("بار آماده بارگیری")
    # Public load-board layout ('بارگیری / از / به / ناوگان') is a shipper load offer:
    # it prints the route and the fleet it wants, but has no demand verb.
    if s == 0 and _w(text, "بارگیری") and _w(text, "ناوگان"):
        d += 2.0
        why_d.append("قالب اعلام بار (بارگیری و ناوگان)")
    # 'صاحب بار' alone is a label or a driver's story ('صاحب بار میگه زود بیا').
    # It is a demand signal only when a route or a quantity backs it.
    elif _w(text, "صاحب بار") and (fields.get("origin") or fields.get("destination") or
                                    any(k in fields for k in ("quantity_t", "vehicles", "containers", "volume_cbm"))):
        d += 1.5
        why_d.append("صاحب بار با مسیر یا مقدار")
    # Load-list layout has no demand verb: 'ORIGIN  DESTINATION  تناژ 5 تن  بارگیری ...'.
    # A route plus a quantity or a vehicle, with no supply signal, is a shipper offer.
    if d == 0 and s == 0 and fields.get("origin") and fields.get("destination") and \
            any(k in fields for k in ("quantity_t", "vehicles", "containers", "volume_cbm")):
        d += 1.5
        why_d.append("مسیر و مقدار بدون نشانه عرضه")
    beh = behaviour or {}
    if beh.get("ads_7d", 0) >= 5 and beh.get("routes_7d", 0) >= 3:
        b += 2.0
        why_b.append(f"{beh['ads_7d']} آگهی با {beh['routes_7d']} مسیر از یک شماره در ۷ روز")
    if s - d >= 1.0 or (d == 0 and s > 0):
        klass, margin = "SUPPLY_OR_OTHER", s - d
    elif d > 0:
        klass = "DEMAND_BROKER" if b >= 2.0 and "issuer_name" not in fields else "DEMAND_SHIPPER"
        margin = d - s
    else:
        klass, margin = "SUPPLY_OR_OTHER", 0.5
    conf = round(1 / (1 + math.exp(-1.2 * margin)), 3)
    return {"class": klass, "confidence": conf,
            "reasons": {"demand": why_d, "supply": why_s, "broker": why_b}}


def tender_types(text: str, fields: dict) -> dict:
    """Which predictive tender types a tender/inquiry text belongs to."""
    t = {"freight": any(_w(text, w) for w in FREIGHT_TENDER),
         "foreign_procurement": (any(_w(text, w) for w in FOREIGN_PROC) or "foreign_currency" in fields
                                 or bool(LATIN_MODEL.search(text))),
         "epc": any(_w(text, w) for w in EPC),
         "export_sale": any(_w(text, w) for w in EXPORT_SALE)}
    if any(_w(text, w) for w in DOMESTIC_ONLY):
        t["foreign_procurement"] = False
        t["domestic_marked"] = True
    return t


def classify_tender(text: str, fields: dict) -> dict:
    t = tender_types(text, fields)
    if t["freight"]:
        return {"class": "DEMAND_SHIPPER", "confidence": 0.95, "reasons": {"rule": ["مناقصه یا استعلام حمل"]}, "tender": t}
    return {"class": "SUPPLY_OR_OTHER", "confidence": 0.9, "reasons": {"rule": ["مناقصه غیر حمل"]}, "tender": t}


def is_international(text: str, fields: dict, countries: set | None = None) -> tuple[bool, str]:
    """countries: all countries touched by the locations in the text (see location_countries)."""
    for key in ("origin", "destination"):
        c = (fields.get(key) or {}).get("country")
        if c and c != "IR":
            return True, f"{key} خارج از ایران"
    if countries and any(c != "IR" for c in countries):
        return True, "مکان خارجی یا مرزی در متن"
    if "incoterm" in fields:
        return True, "اینکوترمز"
    body = without_fleet_lines(text)
    for w in INTL_WORDS:
        if _w(body, w):
            return True, f"کلیدواژه «{w}»"
    if any(_w(body, w) for w in CONTAINER_WORDS):
        # 'بندر' is joined to the port name (بندرعباس, بندرلنگه), so test it as a substring.
        if "بندر" in body:
            return True, "کانتینر + بندر"
        for g in GATEWAY_WORDS:
            if _w(body, g):
                return True, f"کانتینر + {g}"
        return False, "کانتینر بدون بندر، مرز یا گمرک"
    return False, "نشانه بینالمللی پیدا نشد"


def location_countries(fields: dict, gaz) -> set:
    out = set()
    by_id = {e["id"]: e for e in gaz.locations}
    for loc in fields.get("locations", []):
        e = by_id.get(loc["value"])
        if e:
            out.add(e.get("country"))
            if e.get("type") == "border":
                out.add(e.get("neighbor"))
    return {c for c in out if c}
