"""Job discovery: every source returns a list of JobLead dicts. Nothing here writes to the DB."""
from __future__ import annotations

import logging
import re
from typing import TypedDict
from urllib.parse import urlparse

log = logging.getLogger("outreach.discovery")


class JobLead(TypedDict):
    source: str
    url: str
    company: str
    title: str
    location: str
    description: str
    posted_at: str | None  # ISO or None
    apply_type: str  # easy_apply | wellfound | ats | external
    ats: str | None  # greenhouse | lever | ashby | workday | None


class Leads(list):
    """list of JobLead plus an optional `error` text, so a source can return partial/empty results
    and still report what went wrong (e.g. blocked by robots.txt)."""

    error: str | None = None


def make_lead(source, url, company, title, location="", description="", posted_at=None,
              apply_type="external", ats=None) -> JobLead:
    return JobLead(source=source, url=url, company=(company or "").strip(), title=(title or "").strip(),
                   location=(location or "").strip(), description=description or "",
                   posted_at=posted_at, apply_type=apply_type, ats=ats)


_ATS_HOSTS = (
    ("greenhouse.io", "greenhouse"),
    ("lever.co", "lever"),
    ("ashbyhq.com", "ashby"),
    ("myworkdayjobs.com", "workday"),
    ("myworkdaysite.com", "workday"),
    ("smartrecruiters.com", "smartrecruiters"),
    ("recruitee.com", "recruitee"),
    ("teamtailor.com", "teamtailor"),
)


def ats_from_url(url: str | None) -> str | None:
    host = (urlparse(url or "").hostname or "").lower()
    for suffix, name in _ATS_HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return name
    return None


# ---- region filter ---------------------------------------------------------
CITY_REGION = {
    "riyadh": "Saudi Arabia", "jeddah": "Saudi Arabia", "dammam": "Saudi Arabia", "khobar": "Saudi Arabia",
    "dubai": "United Arab Emirates", "abu dhabi": "United Arab Emirates", "sharjah": "United Arab Emirates",
    "doha": "Qatar",
    "kuwait city": "Kuwait",
    "manama": "Bahrain",
    "muscat": "Oman",
    "lahore": "Pakistan", "karachi": "Pakistan", "islamabad": "Pakistan", "rawalpindi": "Pakistan",
}


def _has_word(text: str, word: str) -> bool:
    return re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", text) is not None


def region_match(location: str, regions: list[str]) -> bool:
    """True when `location` mentions a wanted region, one of its cities, or 'remote'."""
    loc = (location or "").lower()
    if not loc.strip():
        return False
    if _has_word(loc, "remote"):
        return True
    wanted = {r.lower() for r in regions}
    for r in wanted:
        if r != "remote" and _has_word(loc, r):
            return True
    return any(region.lower() in wanted and _has_word(loc, city) for city, region in CITY_REGION.items())


# ---- sources / collect -----------------------------------------------------
def _src_jobspy(profile):
    from . import jobspy_source
    return jobspy_source.fetch(profile.target_roles, profile.regions)


def _src_linkedin(profile):
    from . import linkedin_alerts
    return linkedin_alerts.fetch()


def _src_wellfound(profile):
    from . import wellfound
    return wellfound.fetch(profile.target_roles, profile.regions)


def _src_ats(profile):
    from . import ats_boards
    return ats_boards.fetch(profile)


def _src_remoteok(profile):
    from . import remoteok
    return remoteok.fetch(profile)


def _src_linkedin_search(profile):
    from . import linkedin_jobs
    return linkedin_jobs.fetch(profile.linkedin_search)


SOURCES = {
    "jobspy": _src_jobspy,
    "linkedin_alerts": _src_linkedin,
    "linkedin_search": _src_linkedin_search,
    "wellfound": _src_wellfound,
    "ats": _src_ats,
    "remoteok": _src_remoteok,
}
NO_REGION_FILTER = {"linkedin_alerts"}  # user-configured alerts are kept as-is


def collect(profile, sources: list[str] | None = None) -> tuple[list[JobLead], dict]:
    """Run the chosen sources (default all). One failing source never stops the others.
    Returns (leads, stats) where stats[source] is the lead count or an error string."""
    names = list(sources) if sources else list(SOURCES)
    leads: list[JobLead] = []
    stats: dict = {}
    for name in names:
        fn = SOURCES.get(name)
        if fn is None:
            stats[name] = "error: unknown source"
            continue
        try:
            res = fn(profile)
        except Exception as e:  # noqa: BLE001 - isolation is the point
            log.warning("source %s failed: %s", name, e)
            stats[name] = f"error: {type(e).__name__}: {e}"
            continue
        err = getattr(res, "error", None)
        got = list(res)
        if name not in NO_REGION_FILTER:
            ls = getattr(profile, "linkedin_search", None)
            regions = ls.locations if (name == "linkedin_search" and ls is not None) else profile.regions
            got = [
                l for l in got
                if region_match(l.get("location", ""), regions)
                or (name == "ats" and not (l.get("location") or "").strip())
            ]
        leads.extend(got)
        if err:
            log.warning("source %s: %s", name, err)
            stats[name] = f"error: {err}" if not got else f"{len(got)} (partial, error: {err})"
        else:
            stats[name] = len(got)
    return leads, stats
