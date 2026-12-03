"""Timezone-overlap scoring for a candidate based in Pakistan (UTC+5). Pure regex, no I/O."""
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


def tz_fit(location: str, description: str = "") -> tuple[int, str]:
    """Return (bonus -3..+2, label) estimating timezone overlap with Pakistan (UTC+5)."""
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
