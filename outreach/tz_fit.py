"""Timezone-overlap scoring between a job's location and the candidate's home time zone.

Home time zone comes from `home_utc_offset` in profile.yaml (default +5). For homes between UTC+3 and
UTC+6 the tuned Gulf / South-Asia rules below are used; anywhere else a location -> UTC-offset table is used.
"""
from __future__ import annotations

import re

_GULF_PK_RE = re.compile(
    r"\b(?:"
    r"uae|united\s+arab\s+emirates|dubai|abu\s+dhabi|sharjah|"
    r"saudi(?:\s+arabia)?|riyadh|jeddah|dammam|khobar|"
    r"qatar|doha|kuwait|bahrain|manama|oman|muscat|"
    r"pakistan|lahore|karachi|islamabad|"
    r"gcc|mena|middle\s+east"
    r")\b",
    re.I,
)

_EMEA_ASIA_RE = re.compile(
    r"(?:"
    r"\butc\s*\+|"
    r"\b(?:"
    r"emea|europe|uk|united\s+kingdom|gmt|cest|cet|eet|"
    r"ist|india|singapore|any\s+time\s*zone|worldwide|anywhere|async"
    r")\b"
    r")",
    re.I,
)

_US_HOURS_RE = re.compile(
    r"(?:"
    r"\bu\.?s\.?(?:a\.?)?[\s-]+only\b|"
    r"\bmust\s+be\s+(?:located|based)\s+in\s+(?:the\s+)?(?:u\.?s\.?(?:a\.?)?|united\s+states|canada)\b|"
    r"\bauthorized\s+to\s+work\s+in\s+(?:the\s+)?(?:u\.?s\.?(?:a\.?)?|united\s+states)\b|"
    r"\b(?:pst|pdt|edt|(?:pt|et|est|cst|mst)\s+(?:hours|time|time\s*zone|timezone)|north\s+america[\s-]+only|latam)\b"
    r")",
    re.I,
)


# Location-only signals (checked against the location field, not the description).
_EU_ASIA_LOC_RE = re.compile(
    r"\b(?:united\s+kingdom|uk|england|london|ireland|france|paris|germany|berlin|munich|netherlands|amsterdam|"
    r"spain|madrid|barcelona|portugal|lisbon|italy|poland|warsaw|switzerland|zurich|austria|belgium|sweden|"
    r"denmark|norway|finland|czech|romania|greece|cyprus|turkey|istanbul|egypt|cairo|jordan|europe|emea|"
    r"india|bangalore|bengaluru|hyderabad|singapore|malaysia|indonesia|china|shenzhen|shanghai|beijing|"
    r"hong\s+kong|vietnam|thailand|philippines|japan|south\s+korea)\b",
    re.I,
)
_US_LOC_RE = re.compile(
    r"(?:\b(?:united\s+states|usa|canada|brazil|mexico|argentina|colombia)\b|,\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|"
    r"HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|"
    r"VT|VA|WA|WV|WI|WY|DC|ON|BC|QC)\b)",
)


def tz_fit(location: str, description: str = "", home_offset: float | None = None) -> tuple[int, str]:
    """Return (bonus -3..+2, label) estimating working-hours overlap with the candidate's home time zone."""
    home = home_utc_offset() if home_offset is None else float(home_offset)
    if not 3 <= home <= 6:
        return _generic_fit(location, description, home)
    text = f"{location or ''}\n{description or ''}"
    if not text.strip():
        return 0, "unknown"
    loc = location or ""
    if _GULF_PK_RE.search(loc):
        return 2, "gulf/pk"
    has_gulf = _GULF_PK_RE.search(text) is not None
    has_us = _US_HOURS_RE.search(text) is not None or _US_LOC_RE.search(loc) is not None
    if has_us:
        return (0, "mixed") if has_gulf else (-3, "us-hours")
    if has_gulf:
        return 2, "gulf/pk"
    if _EU_ASIA_LOC_RE.search(loc):
        return 1, "emea/asia overlap"
    if _EMEA_ASIA_RE.search(text) is not None:
        return 1, "emea/asia overlap"
    return 0, "unknown"


# ---- generic scoring for any home time zone ---------------------------------------------------

_OFFSETS: list[tuple[float, tuple[str, ...]]] = [
    (5.5, ("india", "bangalore", "bengaluru", "mumbai", "delhi", "hyderabad", "pune", "chennai", "kochi", "kerala")),
    (5, ("pakistan", "karachi", "lahore", "islamabad")),
    (4, ("united arab emirates", "uae", "dubai", "abu dhabi", "oman", "muscat")),
    (3, ("saudi", "riyadh", "jeddah", "dammam", "qatar", "doha", "kuwait", "bahrain", "turkey", "istanbul",
         "kenya", "nairobi")),
    (2, ("egypt", "cairo", "israel", "tel aviv", "greece", "athens", "finland", "south africa", "johannesburg",
         "cape town", "romania", "ukraine")),
    (1, ("germany", "berlin", "munich", "france", "paris", "spain", "madrid", "barcelona", "italy", "milan",
         "netherlands", "amsterdam", "poland", "warsaw", "sweden", "stockholm", "switzerland", "zurich", "austria",
         "vienna", "belgium", "brussels", "denmark", "copenhagen", "norway", "oslo", "czech", "prague", "nigeria",
         "lagos", "europe", "emea", "cet")),
    (0, ("united kingdom", "uk", "london", "england", "scotland", "ireland", "dublin", "portugal", "lisbon", "gmt")),
    (-3, ("brazil", "sao paulo", "são paulo", "argentina", "buenos aires")),
    (-5, ("new york", "boston", "toronto", "montreal", "florida", "miami", "atlanta", "washington", "colombia",
          "bogota", "eastern time", "est", "edt")),
    (-6, ("chicago", "texas", "austin", "dallas", "houston", "mexico", "central time", "cst")),
    (-7, ("denver", "colorado", "utah", "arizona", "mountain time")),
    (-8, ("california", "san francisco", "los angeles", "seattle", "vancouver", "oregon", "portland", "bay area",
          "pacific time", "pst", "pdt")),
    (-6, ("united states", "usa", "us")),
    (7, ("vietnam", "thailand", "bangkok", "indonesia", "jakarta")),
    (8, ("singapore", "china", "beijing", "shanghai", "hong kong", "malaysia", "kuala lumpur", "philippines",
         "manila", "taiwan", "perth")),
    (9, ("japan", "tokyo", "korea", "seoul")),
    (10, ("australia", "sydney", "melbourne", "brisbane")),
    (12, ("new zealand", "auckland")),
]
_OFFSET_RES = [(off, re.compile(r"\b(?:" + "|".join(re.escape(k) for k in keys) + r")\b", re.I))
               for off, keys in _OFFSETS]


def location_offset(location: str) -> float | None:
    """Best-guess UTC offset for a job location string, or None when unknown (e.g. plain "Remote")."""
    for off, rx in _OFFSET_RES:
        if rx.search(location or ""):
            return off
    return None


def _generic_fit(location: str, description: str, home: float) -> tuple[int, str]:
    off = location_offset(location)
    if off is None:
        return 0, "unknown"
    d = abs(off - home) % 24
    d = min(d, 24 - d)
    if d <= 1.5:
        return 2, "near"
    if d <= 3.5:
        return 1, "overlap"
    if d >= 7.5:
        return -3, "far"
    return 0, "partial"


def home_utc_offset() -> float:
    """`home_utc_offset` from profile.yaml (default +5, the tool's original home)."""
    try:
        from .profile import _read_raw
        val = _read_raw().get("home_utc_offset", 5)
        return float(val)
    except Exception:
        return 5.0
