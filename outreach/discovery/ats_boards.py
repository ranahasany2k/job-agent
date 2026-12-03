"""Public ATS job-board JSON APIs (Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee, Teamtailor).
All HTTP goes through outreach.fetch, so robots.txt is always honoured."""
from __future__ import annotations

import html as _html
import logging
import re
from datetime import datetime, timezone

from .. import fetch as http
from . import Leads, make_lead

log = logging.getLogger("outreach.discovery.ats")

URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100",
    "recruitee": "https://{slug}.recruitee.com/api/offers/",
    "teamtailor": "https://{slug}.teamtailor.com/jobs.json",
}
MAX_BYTES = 30_000_000  # big boards exceed the default 1.5 MB cap, which would truncate the JSON
DESC_LIMIT = 8000

_GENERIC = {"engineer", "engineers", "engineering", "developer", "senior", "staff", "lead", "principal",
            "junior", "systems", "founding", "and", "of", "the", "a", "for"}
_SYNONYMS = {"ml": "machine learning"}


def _strip_html(s: str) -> str:
    s = _html.unescape(s or "")  # greenhouse ships the description html-escaped
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", _html.unescape(s)).strip()


def _pretty(slug: str) -> str:
    return slug.replace("-", " ").replace("_", " ").title()


def _word_in(text: str, word: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", text) is not None


def title_matches(title: str, target_roles: list[str]) -> bool:
    """Keyword filter. A role matches when all its distinctive words appear in the title
    ('ML' also matches 'machine learning'); roles made only of generic words match by phrase."""
    t = (title or "").lower()
    for role in target_roles:
        for part in re.split(r"\s*/\s*", role.lower()):
            toks = [w for w in re.findall(r"[a-z0-9+#]+", part) if w not in _GENERIC]
            if not toks:
                if part.strip() and part.strip() in t:
                    return True
                continue
            if all(_word_in(t, w) or (w in _SYNONYMS and _SYNONYMS[w] in t) for w in toks):
                return True
    return False


def _iso_ms(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def parse_greenhouse(data, company: str = "") -> list:
    out = []
    for j in (data or {}).get("jobs", []):
        loc = (j.get("location") or {}).get("name", "")
        out.append(make_lead(
            "ats:greenhouse", j.get("absolute_url") or "", j.get("company_name") or company, j.get("title"),
            loc, _strip_html(j.get("content", ""))[:DESC_LIMIT], j.get("updated_at") or j.get("first_published"),
            "ats", "greenhouse"))
    return [l for l in out if l["url"] and l["title"]]


def parse_lever(data, company: str = "") -> list:
    out = []
    for j in data or []:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        out.append(make_lead(
            "ats:lever", j.get("hostedUrl") or "", company, j.get("text"), loc,
            (j.get("descriptionPlain") or _strip_html(j.get("description", "")))[:DESC_LIMIT],
            _iso_ms(j.get("createdAt")), "ats", "lever"))
    return [l for l in out if l["url"] and l["title"]]


def parse_ashby(data, company: str = "") -> list:
    out = []
    for j in (data or {}).get("jobs", []):
        if j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        if j.get("isRemote") and "remote" not in loc.lower():
            loc = (loc + " (Remote)").strip()
        out.append(make_lead(
            "ats:ashby", j.get("jobUrl") or "", company, j.get("title"), loc,
            (j.get("descriptionPlain") or _strip_html(j.get("descriptionHtml", "")))[:DESC_LIMIT],
            j.get("publishedAt"), "ats", "ashby"))
    return [l for l in out if l["url"] and l["title"]]


def parse_smartrecruiters(data, company: str = "") -> list:
    out = []
    for j in (data or {}).get("content", []):
        comp_obj = j.get("company") or {}
        comp = comp_obj.get("name") or company
        ident = comp_obj.get("identifier") or ""
        jid = j.get("id") or ""
        url = j.get("postingUrl") or j.get("url") or (
            f"https://jobs.smartrecruiters.com/{ident}/{jid}" if ident and jid else j.get("ref") or "")
        loc_obj = j.get("location")
        if isinstance(loc_obj, dict):
            parts = []
            for p in (loc_obj.get("city"), loc_obj.get("region"), str(loc_obj.get("country") or "").upper()):
                s = str(p or "").strip()
                if s and s not in parts:
                    parts.append(s)
            loc = ", ".join(parts)
            if loc_obj.get("remote") and "remote" not in loc.lower():
                loc = (loc + " (Remote)").strip() if loc else "Remote"
        else:
            loc = str(loc_obj or "").strip()
        desc = j.get("description") or (((j.get("jobAd") or {}).get("sections") or {}).get(
            "jobDescription") or {}).get("text", "")
        out.append(make_lead(
            "ats:smartrecruiters", url, comp, j.get("name"), loc, _strip_html(desc)[:DESC_LIMIT],
            j.get("releasedDate"), "ats", "smartrecruiters"))
    return [l for l in out if l["url"] and l["title"]]


def parse_recruitee(data, company: str = "") -> list:
    out = []
    for j in (data or {}).get("offers", []):
        if j.get("status") and j.get("status") != "published":
            continue
        url = j.get("careers_url") or j.get("url") or j.get("careers_apply_url") or ""
        loc = (j.get("location") or "").strip()
        if not loc and isinstance(j.get("locations"), list) and j["locations"]:
            first = j["locations"][0] if isinstance(j["locations"][0], dict) else {}
            loc = first.get("name") or ", ".join(p for p in (first.get("city"), first.get("country")) if p)
        if not loc:
            loc = ", ".join(p for p in (j.get("city"), j.get("country")) if p)
        if j.get("remote") and "remote" not in loc.lower():
            loc = (loc + " (Remote)").strip() if loc else "Remote"
        desc_html = " ".join(p for p in (j.get("description"), j.get("requirements")) if p)
        out.append(make_lead(
            "ats:recruitee", url, j.get("company_name") or company, j.get("title"), loc,
            _strip_html(desc_html)[:DESC_LIMIT], j.get("published_at") or j.get("created_at"),
            "ats", "recruitee"))
    return [l for l in out if l["url"] and l["title"]]


def _tt_location(j: dict, jp: dict) -> str:
    loc = j.get("location")
    if isinstance(loc, str) and loc.strip():
        out = loc.strip()
    elif isinstance(j.get("locations"), list) and j["locations"]:
        first = j["locations"][0]
        out = first if isinstance(first, str) else ", ".join(
            p for p in (first.get("name") or first.get("city"), first.get("country")) if p)
    else:
        jl = jp.get("jobLocation")
        if isinstance(jl, list):
            jl = jl[0] if jl else {}
        addr = (jl or {}).get("address") if isinstance(jl, dict) else {}
        addr = addr or {}
        out = ", ".join(
            p for p in (addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")) if p)
    tags = [str(t).lower() for t in (j.get("tags") or [])]
    is_remote = bool(j.get("remote")) or jp.get("jobLocationType") == "TELECOMMUTE" or "remote" in tags
    if is_remote and "remote" not in out.lower():
        out = (out + " (Remote)").strip() if out else "Remote"
    return out


def parse_teamtailor(data, company: str = "") -> list:
    out = []
    for j in (data or {}).get("items", []):
        jp = j.get("_jobposting") or {}
        comp = (jp.get("hiringOrganization") or {}).get("name") or company
        url = j.get("url") or jp.get("url") or ""
        title = j.get("title") or jp.get("title")
        desc = j.get("content_html") or j.get("content_text") or j.get("summary") or jp.get("description") or ""
        out.append(make_lead(
            "ats:teamtailor", url, comp, title, _tt_location(j, jp),
            _strip_html(desc)[:DESC_LIMIT], j.get("date_published") or jp.get("datePosted"),
            "ats", "teamtailor"))
    return [l for l in out if l["url"] and l["title"]]


PARSERS = {
    "greenhouse": parse_greenhouse,
    "lever": parse_lever,
    "ashby": parse_ashby,
    "smartrecruiters": parse_smartrecruiters,
    "recruitee": parse_recruitee,
    "teamtailor": parse_teamtailor,
}


def fetch_board(kind: str, slug: str) -> list:
    data = http.get_json(URLS[kind].format(slug=slug), max_bytes=MAX_BYTES, timeout=60)
    return PARSERS[kind](data, _pretty(slug))


def fetch_all(profile):
    """Unfiltered leads for every configured board (used by fetch and the smoke test)."""
    out, errors = Leads(), []
    for kind, slugs in (profile.ats_companies or {}).items():
        if kind not in URLS:
            continue
        for slug in slugs:
            try:
                out.extend(fetch_board(kind, slug))
            except Exception as e:  # one dead board or robots block must not stop the rest
                errors.append(f"{kind}/{slug}: {e}")
    if errors:
        out.error = "; ".join(errors)
        log.warning("ats board errors: %s", out.error)
    return out


def fetch(profile):
    allv = fetch_all(profile)
    out = Leads(l for l in allv if title_matches(l["title"], profile.target_roles))
    out.error = allv.error
    return out
