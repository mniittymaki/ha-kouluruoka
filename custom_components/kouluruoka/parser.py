"""Kouluruoka.fi menu parsing: meals, E-codes, nutrition, watch flags."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path

INLINED_PAGE_DATA_RE = re.compile(
    r'<script[^>]*id=["\']gatsby-inlined-page-data["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

HISTORY_KEEP_DAYS = 365
TOP_LIMIT = 15
CODE_RE = re.compile(r"\bE\s*[0-9]{3,4}[a-zA-Z]?\b", re.IGNORECASE)
NUM_RE = re.compile(
    r"(?P<label>[^:]+):\s*(?P<value>[-+]?\d+(?:[.,]\d+)?)\s*(?P<unit>kcal|kJ|g)?",
    re.IGNORECASE,
)

PORTION_RULES = [
    (["keitto"], 300, "keitto"),
    (["kiisseli", "jälkiruoka", "vanukas", "jogurtti"], 150, "jalkiruoka"),
    (["majoneesi", "remoulade", "dippi", "aioli"], 25, "tahna"),
    (["kastike", "kastiketta"], 50, "lisakekastike"),
    (["sose", "muusi"], 150, "perunasose"),
    (["peruna", "perunoita", "riisi", "riisiä", "pasta", "makaroni", "nuudeli"], 100, "lisake"),
    (["salaatti", "tuorepala", "raaste"], 50, "salaatti"),
    (["lämmin kasvis", "kasvislisäke"], 50, "kasvislisake"),
    (["leipä"], 35, "leipa"),
    (["juusto"], 20, "juusto"),
    (["hedelmä", "hedelmää", "banaani", "omena", "päärynä"], 100, "hedelma"),
    (["pata", "vuoka", "laatikko", "risotto", "wok"], 300, "laatikko"),
    (["pyöryk", "pihvi", "nakki", "nappi", "nappeja", "kebab", "kala", "turska", "seiti", "lohi", "broileri", "kana", "liha"], 100, "paaruoka"),
]
DEFAULT_PORTION = (100, "paaruoka")

WATCH_MSM = re.compile(r"\b(MSM|natriumglutamaatti|E621)\b", re.I)
WATCH_NITRITE = re.compile(r"\b(nitriitti|E250|E249)\b", re.I)
WATCH_SYRUP = re.compile(r"\b(glukoosi-fruktoosisiirappi|fruktoosi-glukoosisiirappi)\b", re.I)
WATCH_SALT = re.compile(r"suola[:\s]+([0-9]+(?:[.,][0-9]+)?)\s*g", re.I)


def extract_inlined_page_data(html: str) -> dict:
    match = INLINED_PAGE_DATA_RE.search(html or "")
    if not match:
        raise ValueError("gatsby-inlined-page-data puuttuu")
    raw = match.group(1)
    idx = raw.find("var d=")
    if idx < 0:
        raise ValueError("pageData-objekti puuttuu")
    data, _ = json.JSONDecoder().raw_decode(raw, idx + 6)
    if not isinstance(data, dict) or "result" not in data:
        raise ValueError("pageData-rakenne ei täsmää")
    return data


def merge_menu_days(menu: dict, extra: dict | None) -> dict:
    """Append days from another week's page that the main menu lacks.

    kouluruoka.fi shows only the current week on the main page; next week is
    on page /2/. Days already in menu win, so the current week is unchanged.
    """
    extra_days = (
        (extra or {}).get("result", {})
        .get("pageContext", {})
        .get("menu", {})
        .get("Days")
        or []
    )
    if not extra_days:
        return menu
    raw = menu.get("result", {}).get("pageContext", {}).get("menu")
    if not isinstance(raw, dict):
        return menu
    days = list(raw.get("Days") or [])
    seen = {(d.get("date") or d.get("Date") or "").strip() for d in days}
    for day in extra_days:
        key = (day.get("date") or day.get("Date") or "").strip()
        if key and key not in seen:
            days.append(day)
            seen.add(key)
    raw["Days"] = days
    return menu


def _norm_mt(mt: str) -> str:
    if not mt:
        return ""
    return mt.strip().lstrip("*").strip().lower()


def _is_lounas(mt: str) -> bool:
    s = _norm_mt(mt)
    if not s:
        return False
    if s in ("lounas", "lunch", "kotiruokalounas"):
        return True
    if s.startswith("lounas ") and not any(x in s for x in ("salaatti", "patonki", "keitto")):
        return True
    if s.startswith("koululounas "):
        return True
    return False


def _is_kasvis(mt: str) -> bool:
    s = _norm_mt(mt)
    if not s:
        return False
    if s in ("kasvislounas", "kasvis", "vegetarisk lunch", "kasvisvaihtoehto", "lounas kasvisruoka", "kasviskeitto"):
        return True
    if s.startswith("kasvislounas"):
        return True
    return False


_DIET_RE = re.compile(r"\(([^)]*)\)")


def _is_vegetarian(meal: dict) -> bool:
    """Main dish (first diet marker group in Name) is marked K = kasvis."""
    match = _DIET_RE.search(meal.get("Name") or "")
    return bool(match) and "K" in {t.strip() for t in match.group(1).split(",")}


def _pick_meals(meals: list) -> tuple[dict | None, dict | None]:
    lounas = kasvis = None
    for m in meals or []:
        mt = m.get("MealType") or ""
        if _is_kasvis(mt) and kasvis is None:
            kasvis = m
        elif _is_lounas(mt):
            if lounas is None or _norm_mt(mt) == "lounas":
                lounas = m
    if lounas is None or kasvis is None:
        k1 = k2 = None
        for m in meals or []:
            mt = _norm_mt(m.get("MealType") or "")
            if mt == "koululounas 1":
                k1 = m
            elif mt == "koululounas 2":
                k2 = m
        if lounas is None and k1:
            lounas = k1
        if kasvis is None and k2:
            kasvis = k2
    if kasvis is None and lounas is not None:
        for m in meals or []:
            if m is lounas:
                continue
            mt = m.get("MealType") or ""
            if _is_lounas(mt) and _is_vegetarian(m):
                kasvis = m
                break
    return lounas, kasvis


def _meal_name(meal: dict | None) -> str:
    if not meal:
        return ""
    return (meal.get("Name") or "").strip()


def _ingredients(meal: dict | None) -> str:
    """Return full ingredient text from Nutritions Labels (where E-codes live)."""
    if not meal:
        return ""
    parts = []
    for n in meal.get("Nutritions") or []:
        label = (n.get("Label") or "").strip()
        name = (n.get("Name") or "").strip()
        if label:
            parts.append(label)
        elif name:
            parts.append(name)
    return "\n".join(parts)


def _nutrition(meal: dict | None) -> dict:
    """Parse nutrition from Nutritions[].Items[].Text (per-component values, summed)."""
    if not meal:
        return {}
    out = {"kcal": 0.0, "proteiini": 0.0, "hiilihydraatti": 0.0, "rasva": 0.0, "suola": 0.0}
    for n in meal.get("Nutritions") or []:
        for item in n.get("Items") or []:
            text = (item.get("Text") or "").strip()
            if not text:
                continue
            m = NUM_RE.search(text)
            if not m:
                continue
            label = (m.group("label") or "").lower()
            raw_val = m.group("value") or "0"
            try:
                v = float(raw_val.replace(",", "."))
            except ValueError:
                continue
            if "energia" in label and "kcal" in text.lower():
                out["kcal"] += v
            elif "proteiini" in label:
                out["proteiini"] += v
            elif ("hiilihydraat" in label) and "sokeri" not in label:
                out["hiilihydraatti"] += v
            elif "rasva" in label and "tyydytty" not in label:
                out["rasva"] += v
            elif "suola" in label:
                out["suola"] += v
    return {
        "kcal": round(out["kcal"]),
        "proteiini": round(out["proteiini"], 1),
        "hiilihydraatti": round(out["hiilihydraatti"], 1),
        "rasva": round(out["rasva"], 1),
        "suola": round(out["suola"], 2),
    }


def _watch(ingredients: str, nutrition: dict) -> dict:
    text = ingredients or ""
    flags = []
    level = "ok"
    if WATCH_MSM.search(text):
        flags.append("MSM/E621")
        level = "varoitus"
    if WATCH_NITRITE.search(text):
        flags.append("nitriitti")
        level = "varoitus" if level == "ok" else level
    if WATCH_SYRUP.search(text):
        flags.append("siirappi")
        if level == "ok":
            level = "huomio"
    salt = nutrition.get("suola") or 0
    if salt >= 1.0:
        flags.append(f"suola {salt} g")
        if level == "ok":
            level = "huomio"
    return {"taso": level, "yhteenveto": ", ".join(flags) if flags else "Ei erityisiä huomioita", "flags": flags}


def _normalize_code(raw: str) -> str:
    """E 450 / E450 / e472e → E450 / E472E"""
    code = re.sub(r"\s+", "", (raw or "").strip().upper())
    if code and not code.startswith("E"):
        code = "E" + code
    return code


def _codes(text: str, catalog: dict) -> list:
    found = []
    seen = set()
    for m in CODE_RE.finditer(text or ""):
        code = _normalize_code(m.group(0))
        if not code or code in seen:
            continue
        seen.add(code)
        info = catalog.get(code, {})
        found.append({
            "code": code,
            "name": info.get("name") or "",
            "type": info.get("type") or "",
            "info": info.get("info") or "",
        })
    return found


def load_catalog() -> dict:
    p = Path(__file__).parent / "e_koodit.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return {c["code"]: c for c in data if isinstance(c, dict) and c.get("code")}
    except Exception:
        return {}


def menu_meta(menu: dict) -> dict:
    ctx = (menu.get("result") or {}).get("pageContext") or {}
    m = ctx.get("menu") or {}
    days = m.get("Days") or []
    return {
        "name": m.get("RestaurantName") or "",
        "city": m.get("City") or "",
        "days": len(days),
    }


def _parse_day_date(d: dict, today: date) -> date | None:
    """Prefer ISO date field; fall back to human Date string (dd.mm.)."""
    iso = (d.get("date") or "").strip()
    if iso:
        try:
            return date.fromisoformat(iso[:10])
        except ValueError:
            pass
    raw = (d.get("Date") or "").strip()
    parts = raw.split()
    if len(parts) >= 2 and "." in parts[-1]:
        try:
            dd, mm = parts[-1].rstrip(".").split(".")
            year = today.year
            if int(mm) == 1 and today.month == 12:
                year += 1
            return date(year, int(mm), int(dd))
        except Exception:
            return None
    return None


def build_snapshot(menu: dict, catalog: dict, today: date, history: dict) -> tuple[dict, dict]:
    ctx = (menu.get("result") or {}).get("pageContext") or {}
    m = ctx.get("menu") or {}
    school = m.get("RestaurantName") or ""
    city = m.get("City") or ""
    days = m.get("Days") or []

    def day_meals(offset: int):
        target = today + timedelta(days=offset)
        for d in days:
            dd = _parse_day_date(d, today)
            if dd == target:
                return d.get("Meals") or []
        return []

    def pack(meals):
        l, k = _pick_meals(meals)
        ln = _meal_name(l)
        kn = _meal_name(k)
        li = _ingredients(l)
        ki = _ingredients(k)
        ln_nut = _nutrition(l)
        kn_nut = _nutrition(k)
        lc = _codes(li, catalog)
        kc = _codes(ki, catalog)
        return {
            "lounas": ln,
            "kasvis": kn,
            "lounas_full": ln,
            "kasvis_full": kn,
            "ainesosat_lounas": li,
            "ainesosat_kasvis": ki,
            "ravinto_lounas": ln_nut,
            "ravinto_kasvis": kn_nut,
            "huomio_lounas": _watch(li, ln_nut),
            "huomio_kasvis": _watch(ki, kn_nut),
            "codes_lounas": [c["code"] for c in lc],
            "codes_kasvis": [c["code"] for c in kc],
            "details_lounas": lc,
            "details_kasvis": kc,
            "count_lounas": len(lc),
            "count_kasvis": len(kc),
            "codes": [c["code"] for c in lc + kc],
            "details": lc + kc,
            "count": len(lc) + len(kc),
        }

    today_m = day_meals(0)
    tomorrow_m = day_meals(1)
    t = pack(today_m)
    tom = pack(tomorrow_m)

    snap = {
        "school": school,
        "city": city,
        "lounas_tanaan": t["lounas"] or "Ei tietoa",
        "kasvis_tanaan": t["kasvis"] or "Ei tietoa",
        "lounas_huomenna": tom["lounas"] or "Ei tietoa",
        "kasvis_huomenna": tom["kasvis"] or "Ei tietoa",
        "lounas_full": t["lounas_full"],
        "kasvis_full": t["kasvis_full"],
        "ainesosat_lounas": t["ainesosat_lounas"],
        "ainesosat_kasvis": t["ainesosat_kasvis"],
        "ravinto_lounas": t["ravinto_lounas"],
        "ravinto_kasvis": t["ravinto_kasvis"],
        "huomio_lounas": t["huomio_lounas"],
        "huomio_kasvis": t["huomio_kasvis"],
        "codes": t["codes"],
        "details": t["details"],
        "count": t["count"],
        "codes_lounas": t["codes_lounas"],
        "details_lounas": t["details_lounas"],
        "count_lounas": t["count_lounas"],
        "codes_kasvis": t["codes_kasvis"],
        "details_kasvis": t["details_kasvis"],
        "count_kasvis": t["count_kasvis"],
    }

    calendar = []
    for d in days:
        dd = _parse_day_date(d, today)
        if not dd:
            continue
        meals = d.get("Meals") or []
        l, k = _pick_meals(meals)
        calendar.append({
            "date": dd,
            "lounas": {"name": _meal_name(l), "full": _meal_name(l)},
            "kasvis": {"name": _meal_name(k), "full": _meal_name(k)},
        })
    snap["calendar"] = calendar

    hist = history or {"updated": "", "days": {}, "codes": {}}
    if not isinstance(hist.get("days"), dict):
        hist["days"] = {}
    if not isinstance(hist.get("codes"), dict):
        hist["codes"] = {}
    day_key = today.isoformat()
    if day_key not in hist["days"]:
        hist["days"][day_key] = {
            "lounas": t["codes_lounas"],
            "kasvis": t["codes_kasvis"],
        }
        for code in set(t["codes"]):
            entry = hist["codes"].setdefault(code, {})
            if not isinstance(entry, dict):
                entry = {}
                hist["codes"][code] = entry
            entry.setdefault("paivia", 0)
            entry.setdefault("lounas", 0)
            entry.setdefault("kasvis", 0)
            entry["paivia"] = entry.get("paivia", 0) + 1
            entry["viimeksi"] = day_key
            if code in t["codes_lounas"]:
                entry["lounas"] = entry.get("lounas", 0) + 1
            if code in t["codes_kasvis"]:
                entry["kasvis"] = entry.get("kasvis", 0) + 1
    cutoff = (today - timedelta(days=HISTORY_KEEP_DAYS)).isoformat()
    hist["days"] = {k: v for k, v in hist["days"].items() if k >= cutoff}
    top = sorted(
        [{"code": c, **(info if isinstance(info, dict) else {})} for c, info in hist["codes"].items()],
        key=lambda x: x.get("paivia", 0),
        reverse=True,
    )[:TOP_LIMIT]
    snap["koodeja"] = len(hist.get("codes", {}))
    snap["paivia"] = len(hist.get("days", {}))
    snap["top"] = top
    snap["top1"] = top[0]["code"] if top else ""
    snap["top1_paivia"] = top[0].get("paivia", 0) if top else 0
    snap["top_teksti"] = ", ".join(f"{x['code']} ({x.get('paivia', 0)})" for x in top[:8])
    hist["updated"] = today.isoformat()
    return snap, hist
