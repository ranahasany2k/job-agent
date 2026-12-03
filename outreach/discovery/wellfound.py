"""Wellfound jobs via a logged-in Playwright session (storage_state from SESSIONS_DIR/wellfound.json).

Ported (trimmed) from the legacy all_in_one_job_agent scraper. Login is done manually by the user;
no password or old *_auth.json file is read here. Every URL is checked against robots.txt through
outreach.fetch before the browser opens it. Parsing is separate from browsing so it is unit-testable.
"""
from __future__ import annotations

import logging
import time
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .. import fetch as http
from ..settings import SESSIONS_DIR
from . import Leads, ats_from_url, make_lead

log = logging.getLogger("outreach.discovery.wellfound")

BASE = "https://wellfound.com"
REGION_SLUGS = {"remote": "remote", "saudi arabia": "saudi-arabia", "united arab emirates": "united-arab-emirates",
                "pakistan": "pakistan"}
_ATS_SELECTOR = ("a[href*='greenhouse'], a[href*='lever'], a[href*='ashby'], a[href*='workable'], "
                 "a[href*='jobvite']")


def _first_text(soup, selectors) -> str:
    for sel in selectors:
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            return el.get_text(" ", strip=True)
    return ""


def parse_search_links(html: str) -> list[str]:
    """Unique absolute job-detail URLs (/jobs/<id>...) from a search results page."""
    seen, out = set(), []
    for a in BeautifulSoup(html or "", "html.parser").select("a[href*='/jobs/']"):
        url = urljoin(BASE, a.get("href", "")).split("#")[0]
        path = url.removeprefix(BASE)
        if not path.startswith("/jobs/") or path.rstrip("/") == "/jobs" or url in seen:
            continue
        seen.add(url)
        out.append(url)
    return out


def parse_job_html(html: str, url: str) -> dict | None:
    """Normalise one Wellfound job detail page into a JobLead (None if it has no title)."""
    soup = BeautifulSoup(html or "", "html.parser")
    title = _first_text(soup, ["h1[class*='title']", "h1[class*='jobTitle']", "[data-test='job-title']", "h1"])
    description = _first_text(soup, ["[data-test='job-description']", "[class*='jobDescription']",
                                     "[class*='description']", "div[class*='prose']"])
    if not title:
        return None
    company = _first_text(soup, ["[data-test='company-name']", "a[class*='company']", "a[href*='/company/']"])
    location = _first_text(soup, ["[data-test='location']", "[class*='location']"]) or "Remote"
    ext = soup.select_one(_ATS_SELECTOR)
    ext_raw = (ext.get("href") or "").strip() if ext else ""
    ext_url = urljoin(url, ext_raw) if ext_raw else ""
    lead_url = url
    desc = description[:5000]
    if ext_url:
        apply_type, ats = "external", ats_from_url(ext_url)
        lead_url = ext_url
        if url and url != ext_url:
            suffix = f"\n\n[Wellfound listing: {url}]"
            desc = (description[: max(0, 5000 - len(suffix))] + suffix) if description else f"[Wellfound listing: {url}]"
    elif soup.select_one("[data-test='apply-button']") or any(
            b.get_text(strip=True).lower().startswith("apply") for b in soup.find_all("button")):
        apply_type, ats = "wellfound", None
    else:
        apply_type, ats = "external", None
    return make_lead("wellfound", lead_url, company or "Unknown Startup", title, location, desc,
                     None, apply_type, ats)


def _slugs(regions) -> list[str]:
    out = [REGION_SLUGS[r.lower()] for r in (regions or ["Remote"]) if r.lower() in REGION_SLUGS]
    return out or ["remote"]


def fetch(roles: list[str], regions: list[str] | None = None, max_per_query: int = 10) -> list:
    path = SESSIONS_DIR / "wellfound.json"
    if not path.exists():
        log.warning("wellfound skipped: no saved session at %s (log in once to create it)", path)
        return Leads()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        out = Leads()
        out.error = f"playwright not installed: {e}"
        return out

    out, errors, seen = Leads(), [], set()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(storage_state=str(path), viewport={"width": 1280, "height": 900},
                                      user_agent=http.USER_AGENT)
            page = ctx.new_page()
            for role in roles:
                for slug in _slugs(regions):
                    url = f"{BASE}/role/l/{role.lower().replace(' ', '-').replace('/', '-')}/{slug}"
                    try:
                        if not http.allowed_by_robots(url):
                            errors.append(f"blocked by robots.txt: {url}")
                            continue
                        page.goto(url, timeout=45000)
                        if "login" in page.url or "signup" in page.url:
                            errors.append("session expired: log in to Wellfound again")
                            raise StopIteration
                        time.sleep(2)
                        for _ in range(3):
                            page.keyboard.press("End")
                            time.sleep(1)
                        links = [u for u in parse_search_links(page.content()) if u not in seen][:max_per_query]
                        for job_url in links:
                            seen.add(job_url)
                            if not http.allowed_by_robots(job_url):
                                errors.append(f"blocked by robots.txt: {job_url}")
                                continue
                            detail = ctx.new_page()
                            try:
                                detail.goto(job_url, timeout=25000)
                                time.sleep(1.5)
                                lead = parse_job_html(detail.content(), job_url)
                            finally:
                                detail.close()
                            if lead:
                                out.append(lead)
                    except StopIteration:
                        raise
                    except Exception as e:
                        errors.append(f"{role}/{slug}: {type(e).__name__}: {e}")
        except StopIteration:
            pass
        finally:
            browser.close()
    if errors:
        out.error = "; ".join(dict.fromkeys(errors))[:500]
    return out
