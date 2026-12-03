"""Screening answers strictly from profile.yaml. None => stop, item goes to "needs you".

Never guesses: an empty/unknown profile field yields None, never "" or a default.
Free-text questions are answered only from the approved cover letter.
"""
from __future__ import annotations

import json
import re

from ..profile import Profile, match_answer

_CONTACT_RE = re.compile(r"\b(name|e-?mail|phone|mobile|telephone|contact number|location|city|linkedin)\b", re.I)
_FREETEXT_RE = re.compile(
    r"\b(why|describe|tell us|motivation|motivated|about yourself|cover letter|additional information)\b", re.I
)
_CURRENCIES = ("SAR", "USD", "AED", "PKR", "EUR", "GBP", "QAR", "KWD", "BHD", "OMR", "EGP", "INR", "CAD", "AUD")
_ALIASES = {"ml": "machine learning", "ai": "artificial intelligence", "js": "javascript",
            "ts": "typescript", "nlp": "natural language processing", "dl": "deep learning"}
_MAX_FREETEXT = 1000


def classify(question: str) -> str:
    q = question or ""
    if _FREETEXT_RE.search(q) and not re.search(r"\b(e-?mail|phone|mobile)\b", q, re.I):
        return "freetext"
    if _CONTACT_RE.search(q):
        return "contact"
    return "factual"


def _clean(v) -> str | None:
    if v is None or isinstance(v, bool):
        return None
    s = str(v).strip()
    return s or None


def _bool_text(v) -> str | None:
    if v is True:
        return "Yes"
    if v is False:
        return "No"
    return _clean(v)


_EXCLUDE_RE = re.compile(r"\b(company|employer|school|university|college|reference|referee|manager|referrer|supervisor)\b", re.I)
_FACTUAL_KW = re.compile(
    r"notice|visa|sponsor|salary|years?\b|experience with|relocat|authori|permit|nationality|citizenship|"
    r"availab(?:le|ility)|start\s+date|"
    r"right to work|eligible to work|eligib|legally|citizen|residen|based in|"
    r"compensation|pay rate|hourly rate|day rate",
    re.I,
)
_COUNTRIES: dict[str, tuple[str, ...]] = {
    "saudi": ("saudi arabia", "ksa", "saudi"),
    "uae": ("united arab emirates", "uae", "emirates", "dubai", "abu dhabi"),
    "qatar": ("qatar",),
    "kuwait": ("kuwait",),
    "bahrain": ("bahrain",),
    "oman": ("oman",),
    "pakistan": ("pakistan",),
    "india": ("india",),
    "bangladesh": ("bangladesh",),
    "us": ("united states", "usa", "us"),
    "uk": ("united kingdom", "uk", "britain", "england"),
    "canada": ("canada",),
    "germany": ("germany",),
    "netherlands": ("netherlands",),
    "ireland": ("ireland",),
    "france": ("france",),
    "spain": ("spain",),
    "italy": ("italy",),
    "poland": ("poland",),
    "sweden": ("sweden",),
    "switzerland": ("switzerland",),
    "australia": ("australia",),
    "new_zealand": ("new zealand",),
    "singapore": ("singapore",),
    "malaysia": ("malaysia",),
    "japan": ("japan",),
    "china": ("china",),
    "egypt": ("egypt",),
    "turkey": ("turkey",),
    "eu": ("european union", "eu", "europe"),
}


def _question_countries(q: str) -> set[str]:
    ql = q.lower()
    found: set[str] = set()
    for country, aliases in _COUNTRIES.items():
        for alias in aliases:
            if country == "us" and alias in ("us", "usa"):
                continue
            if re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", ql):
                found.add(country)
                break
    if (
        re.search(r"(?<![A-Za-z])(?:US|USA|U\.S\.A\.?|U\.S\.)(?![A-Za-z])", q)
        or re.search(r"(?<![a-z])the\s+usa?(?![a-z])", ql)
    ):
        found.add("us")
    return found


def _key_countries(key: str) -> set[str]:
    parts = [p for p in re.split(r"[_\-\s]+", key.lower()) if p]
    tokens = set(parts)
    for n in (2, 3):
        for i in range(len(parts) - n + 1):
            tokens.add(" ".join(parts[i : i + n]))
    return {c for c, aliases in _COUNTRIES.items() if tokens.intersection(aliases)}


def _contact(q: str, p: Profile) -> str | None:
    # "Select an email to share with the employer" asks for OUR contact, not the employer's.
    q = re.sub(r"\b(?:share|send|provide)\s+(?:it\s+)?(?:with|to)\s+(?:the\s+)?(?:employer|company|hiring team)\b", " ", q, flags=re.I)
    if _EXCLUDE_RE.search(q):
        return None
    ql = q.lower()
    bare = re.sub(r"[^\w\s]", " ", ql)
    bare = re.sub(r"\b(required|please|enter|your)\b", " ", bare)
    bare = re.sub(r"\s+", " ", bare).strip()
    if re.search(r"e-?mail", ql):
        return _clean(p.email)
    if re.search(r"\b(country|dial(?:ling)?)\s+code\b", ql):
        m = re.match(r"\s*\+(\d{1,3})", p.phone or "")
        return f"+{m.group(1)}" if m else None
    if re.search(r"\b(phone|mobile|telephone)\b|contact number", ql):
        return _clean(p.phone)
    if "linkedin" in ql:
        return _clean(getattr(p, "linkedin_url", None) or getattr(p, "linkedin", None))
    if re.fullmatch(r"(?:(?:current|present)\s+)?(?:location|city)|where are you (?:currently )?based|(?:current )?city of residence", bare):
        return _clean(p.location)
    if re.fullmatch(r"(?:(?:first|last|full|given|family|legal|sur|middle)\s+)*name|surname", bare):
        parts = (p.name or "").split()
        if not parts:
            return None
        if re.search(r"\b(first|given)\b", bare):
            return parts[0]
        if re.search(r"\b(last|family)\b|surname", bare):
            return parts[-1] if len(parts) > 1 else None
        if re.search(r"\bmiddle\b", bare):
            return None
        return " ".join(parts)
    return None


def _lookup_years(skill: str, table: dict):
    if skill in table:
        return table[skill]
    alias = _ALIASES.get(skill)
    if alias and alias in table:
        return table[alias]
    for k, v in table.items():  # profile key is the short form, question the long one
        if _ALIASES.get(k) == skill:
            return v
    return None


def _years(q: str, p: Profile) -> str | None:
    m = re.search(r"years?\b.*?\b(?:of\s+)?(?:experience\s+)?(?:with|in|using|of|on)\s+(.+?)(?:\s+experience)?\s*\??$", q, re.I)
    if not m:
        m = re.search(r"(?:years?\s+of\s+)(.+?)\s+experience", q, re.I) or \
            re.search(r"how many years.*?\b(?:of|with|in)\s+(.+?)(?:\s+(?:experience|do you|have you).*)?\s*\??$", q, re.I)
    if not m:
        return None
    skill = re.sub(r"\s+", " ", m.group(1)).strip(" ?.").lower()
    skill = re.sub(r"^the\s+", "", skill)
    skill = re.sub(r"\s+(?:experience|do you|have you|you have)\b.*$", "", skill)
    table = {str(k).strip().lower(): v for k, v in (p.years_experience or {}).items()}
    return _clean(_lookup_years(skill, table))


def _salary(q: str, p: Profile) -> str | None:
    if re.search(r"\b(current|last|previous|drawn|present|existing)\b", q, re.I):
        return None
    if not re.search(r"\b(expected|expectation|desired|asking|target)\b", q, re.I):
        return None
    sal = {str(k).strip().lower(): v for k, v in (p.salary or {}).items() if _clean(v)}
    cur = {c for c in _CURRENCIES if re.search(rf"\b{c}\b", q, re.I)}
    if len(cur) != 1:
        return None
    return _clean(sal.get(next(iter(cur)).lower()))


_AUTH_RE = re.compile(
    r"authori[sz](?:ed|ation)\s+(?:to\s+work|for\s+(?:work|employment))|"
    r"\b(?:work|employment)\s+authori[sz]ation\b|"
    r"eligib(?:le|ility)\s+(?:to\s+work|for\s+employment)|"
    r"right\s+to\s+work|"
    r"\bwork\s+permit\b|"
    r"\blegally\s+(?:allowed|permitted|able|authori[sz]ed|eligible)\s+to\s+work\b",
    re.I,
)


def _visa(q: str, p: Profile) -> str | None:
    if not p.visa:
        return None
    qc = _question_countries(q)
    if not qc:
        return None
    ql = q.lower()
    if "sponsor" in ql:
        needles = ("sponsor",)
    elif _AUTH_RE.search(ql):
        needles = ("authori", "eligible", "right to work", "permit", "legal")
    else:
        return None

    cands: list[tuple[set[str], str]] = []
    for raw_k, raw_v in p.visa.items():
        k_norm = re.sub(r"[_\-]+", " ", str(raw_k).lower())
        if not any(n in k_norm for n in needles):
            continue
        val = _bool_text(raw_v)
        if val is None:
            continue
        kc = _key_countries(str(raw_k))
        if kc & qc:
            cands.append((kc, val))

    covered_vals: list[str] = []
    for country in qc:
        matches = [val for kc, val in cands if country in kc]
        if not matches:
            return None
        covered_vals.extend(matches)

    if len(set(covered_vals)) != 1:
        return None
    return covered_vals[0]


def _structured(q: str, p: Profile) -> str | None:
    ql = q.lower()
    if re.search(r"relocat", ql):
        return _bool_text(p.relocation)
    if re.search(r"notice", ql):
        return _clean(p.notice_period)
    if re.search(r"\byears?\b", ql):
        return _years(q, p)
    if re.search(r"salary|compensation|ctc|remuneration|pay expectation", ql):
        return _salary(q, p)
    if _AUTH_RE.search(ql) or "sponsor" in ql:
        return _visa(q, p)
    return None


def _freetext(cover_letter: str) -> str | None:
    cl = (cover_letter or "").strip()
    if not cl:
        return None
    if len(cl) <= _MAX_FREETEXT:
        return cl
    cut = cl[:_MAX_FREETEXT]
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s|$)", cut)]
    if ends and ends[-1] >= _MAX_FREETEXT // 2:
        return cut[: ends[-1]].strip()
    return cut.rstrip()


def _match_option(ans: str, options: list[str]) -> str | None:
    a = ans.strip().lower()
    for o in options:
        if o.strip().lower() == a:
            return o
    if a in ("yes", "no"):
        for o in options:
            if re.match(rf"^{a}\b", o.strip().lower()):
                return o
    return None


def _number(ans: str, question: str) -> str | None:
    a = ans.strip()
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+", a):
        a = a.replace(",", "")
    if re.fullmatch(r"\d{1,6}", a):
        return a
    m = re.fullmatch(r"(\d{1,6})\s*(years?|months?|days?)", a, re.I)
    if m and re.search(rf"\b{m.group(2).lower().rstrip('s')}s?\b", question, re.I):
        return m.group(1)
    return None


def answer_for(question: str, field_type: str, options: list[str] | None,
               profile: Profile, cover_letter: str) -> str | None:
    ans = _clean(match_answer(question, profile.answers or {}))
    if ans is None and field_type != "number":
        ans = _contact(question, profile)
    if ans is None:
        ans = _structured(question, profile)
    if ans is None and classify(question) == "freetext":
        if field_type in ("textarea", "text") and not _FACTUAL_KW.search(question):
            ans = _freetext(cover_letter)
    if ans is None:
        return None
    if field_type in ("select", "radio", "checkbox", "combobox") and options and re.fullmatch(r"\+\d{1,3}", ans):
        # dial code: pick the single option carrying it, e.g. "Pakistan (+92)"
        hits = [o for o in options if re.search(re.escape(ans) + r"(?!\d)", o)]
        return hits[0] if len(hits) == 1 else None
    if field_type in ("select", "radio", "checkbox") and options:
        return _match_option(ans, options)
    if field_type == "number":
        return _number(ans, question)
    return ans


def profile_answers_payload(profile) -> str:
    """JSON of the candidate facts an agent may copy verbatim (profile.yaml only; no file paths, no secrets)."""
    data: dict = {}
    for attr in ("name", "email", "phone", "location", "linkedin", "linkedin_url", "notice_period"):
        val = getattr(profile, attr, None)
        if isinstance(val, str) and val.strip():
            data[attr] = val.strip()
    if getattr(profile, "relocation", None) is not None:
        data["relocation"] = "Yes" if profile.relocation else "No"
    for attr in ("years_experience", "salary", "visa"):
        val = getattr(profile, attr, None)
        if isinstance(val, dict) and val:
            data[attr] = val
    extra = getattr(profile, "answers", None)
    if isinstance(extra, dict) and extra:
        data["answers"] = extra
    return json.dumps(data, ensure_ascii=False, indent=2)
