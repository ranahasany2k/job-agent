"""profile.yaml is the single source of truth for factual candidate data.

Empty values mean "unknown" and must never be guessed.
"""
from __future__ import annotations

import difflib
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .settings import PROFILE_PATH, ROOT_DIR, CV_PATH

FUZZY_THRESHOLD = 0.88
# Tokens that may differ between two questions without changing their meaning.
# Negations, digits, countries/locations are deliberately NOT here.
STOPWORDS = frozenset(
    "a an the to in of for you your do does did will would can could are is be been am i we "
    "now or and with at on that this have has any if please currently there it as by from".split()
)


ATS_KINDS = ("greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "teamtailor")
DEFAULT_LINKEDIN_ROLES = (
    "Machine Learning Engineer",
    "Data Scientist",
    "Research Engineer",
    "AI Engineer",
    "Computer Vision Engineer",
    "LLM Engineer",
    "MLOps Engineer",
)
DEFAULT_LINKEDIN_LOCATIONS = (
    "Remote",
    "United Arab Emirates",
    "Saudi Arabia",
    "Qatar",
    "Pakistan",
)


@dataclass
class LinkedInSearchConfig:
    roles: list[str] = field(default_factory=lambda: list(DEFAULT_LINKEDIN_ROLES))
    locations: list[str] = field(default_factory=lambda: list(DEFAULT_LINKEDIN_LOCATIONS))
    remote_only: bool = False
    hours_old: int = 72
    per_query: int = 25
    top_n: int = 30


@dataclass
class Profile:
    name: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""
    target_roles: list = field(default_factory=list)
    regions: list = field(default_factory=list)
    skills: list = field(default_factory=list)
    years_experience: dict = field(default_factory=dict)
    salary: dict = field(default_factory=dict)
    notice_period: str = ""
    visa: dict = field(default_factory=dict)
    relocation: bool | None = None  # None = unknown
    answers: dict = field(default_factory=dict)
    cv_path: Path = CV_PATH
    ats_companies: dict = field(default_factory=lambda: {k: [] for k in ATS_KINDS})
    linkedin_search: LinkedInSearchConfig = field(default_factory=LinkedInSearchConfig)
    headline: str = ""  # how the candidate describes themself in messages, e.g. "electrical engineer"
    skill_terms: list[str] = field(default_factory=list)  # extra JD terms to flag as missing skills
    company_keywords: list[str] = field(default_factory=list)  # what makes a company relevant for pitches


def normalize_question(q: str) -> str:
    q = re.sub(r"[^\w\s]", " ", (q or "").lower())
    return re.sub(r"\s+", " ", q).strip()


def _answer_str(v) -> str:
    if v is True:
        return "Yes"
    if v is False:
        return "No"
    return "" if v is None else str(v)


def _clean_answers(raw) -> dict:
    return {normalize_question(str(k)): _answer_str(v) for k, v in (raw or {}).items()}


def _clean_ats(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    return {k: [str(x).strip() for x in (raw.get(k) or []) if str(x).strip()] for k in ATS_KINDS}


def _clean_linkedin_search(raw, target_roles=None) -> LinkedInSearchConfig:
    fallback_roles = list(target_roles) if target_roles else list(DEFAULT_LINKEDIN_ROLES)
    if not isinstance(raw, dict):
        return LinkedInSearchConfig(roles=fallback_roles)
    roles_raw = raw.get("roles")
    locs_raw = raw.get("locations")
    roles = (
        [str(x).strip() for x in roles_raw if str(x).strip()]
        if isinstance(roles_raw, list)
        else fallback_roles
    )
    locations = (
        [str(x).strip() for x in locs_raw if str(x).strip()]
        if isinstance(locs_raw, list)
        else list(DEFAULT_LINKEDIN_LOCATIONS)
    )
    return LinkedInSearchConfig(
        roles=roles,
        locations=locations,
        remote_only=bool(raw["remote_only"]) if raw.get("remote_only") is not None else False,
        hours_old=int(raw["hours_old"]) if raw.get("hours_old") is not None else 72,
        per_query=int(raw["per_query"]) if raw.get("per_query") is not None else 25,
        top_n=int(raw["top_n"]) if raw.get("top_n") is not None else 30,
    )


def _fuzzy_ok(a: str, b: str) -> bool:
    if difflib.SequenceMatcher(None, a, b).ratio() < FUZZY_THRESHOLD:
        return False
    return all(t in STOPWORDS for t in set(a.split()) ^ set(b.split()))


def _read_raw() -> dict:
    return yaml.safe_load(Path(PROFILE_PATH).read_text(encoding="utf-8")) or {}


def load_profile() -> Profile:
    raw = _read_raw()
    cv = raw.get("cv_path") or str(CV_PATH)
    cv_path = Path(cv)
    if not cv_path.is_absolute():
        cv_path = ROOT_DIR / cv_path
    target_roles = [str(r).strip() for r in (raw.get("target_roles") or []) if str(r).strip()]
    return Profile(
        name=raw.get("name") or "",
        email=raw.get("email") or "",
        phone=raw.get("phone") or "",
        location=raw.get("location") or "",
        target_roles=target_roles,
        headline=str(raw.get("headline") or (target_roles[0] if target_roles else "")).strip(),
        regions=list(raw.get("regions") or []),
        skills=list(raw.get("skills") or []),
        years_experience=dict(raw.get("years_experience") or {}),
        salary=dict(raw.get("salary") or {}),
        notice_period=raw.get("notice_period") or "",
        visa=dict(raw.get("visa") or {}),
        relocation=raw.get("relocation") if isinstance(raw.get("relocation"), bool) else None,
        answers=_clean_answers(raw.get("answers")),
        cv_path=cv_path,
        ats_companies=_clean_ats(raw.get("ats_companies")),
        linkedin_search=_clean_linkedin_search(raw.get("linkedin_search"), target_roles),
        skill_terms=[str(x).strip() for x in (raw.get("skill_terms") or []) if str(x).strip()],
        company_keywords=[str(x).strip() for x in (raw.get("company_keywords") or []) if str(x).strip()],
    )


def match_answer(question: str, answers: dict) -> str | None:
    """Exact (normalized) match, else fuzzy match differing only by stopwords."""
    key = normalize_question(question)
    if not key:
        return None
    if key in answers:
        return answers[key]
    best, best_ratio = None, 0.0
    for k in answers:
        if not _fuzzy_ok(key, k):
            continue
        ratio = difflib.SequenceMatcher(None, key, k).ratio()
        if ratio > best_ratio:
            best, best_ratio = k, ratio
    return answers[best] if best is not None else None


def find_answer(question: str) -> str | None:
    return match_answer(question, load_profile().answers)


def save_answer(question: str, answer: str) -> None:
    raw = _read_raw()
    answers = _clean_answers(raw.get("answers"))
    answers[normalize_question(question)] = _answer_str(answer)
    raw["answers"] = answers
    path = Path(PROFILE_PATH)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(raw, f, sort_keys=False, allow_unicode=True, default_flow_style=False)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def headline(prof: "Profile | None" = None) -> str:
    """Short self-description for outreach text: profile `headline`, else first target role, else 'candidate'."""
    try:
        prof = prof or load_profile()
    except Exception:
        return "candidate"
    return (getattr(prof, "headline", "") or (prof.target_roles[0] if prof.target_roles else "") or "candidate").strip()


def utc_label() -> str:
    """'UTC+5', 'UTC-4', 'UTC+5.5' from home_utc_offset."""
    from .tz_fit import home_utc_offset
    off = home_utc_offset()
    num = int(off) if float(off).is_integer() else off
    return f"UTC{'+' if off >= 0 else ''}{num}"
