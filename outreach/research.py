"""Website research: fetch homepage (+ a few linked pages), extract facts, run evidence-based checks,
and collect publicly listed contact emails. Every issue carries the evidence it was based on."""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from . import fetch
from .db import normalize_domain

log = logging.getLogger("outreach.research")

_SUBPAGE_HINTS = {
    "pricing": re.compile(r"pricing|plans", re.I),
    "contact": re.compile(r"contact|get in touch|talk to (us|sales)|book a demo", re.I),
    "about": re.compile(r"\babout\b|team|company", re.I),
    "careers": re.compile(r"careers|jobs|hiring|join us", re.I),
    "docs": re.compile(r"\bdocs\b|documentation|developers|api reference", re.I),
    "privacy": re.compile(r"privacy", re.I),
}
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BAD_EMAIL = re.compile(r"(example\.|sentry|wixpress|\.png|\.jpg|\.svg|\.webp|u003e|@2x|noreply|no-reply)", re.I)
_LOREM = re.compile(r"lorem ipsum|coming soon|under construction", re.I)


def _issue(iid: str, title: str, evidence: str, severity: str = "medium") -> dict:
    return {"id": iid, "title": title, "evidence": evidence, "severity": severity}


def _visible_text(soup: BeautifulSoup) -> str:
    for t in soup(["script", "style", "noscript", "svg", "template"]):
        t.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ")).strip()


def _emails(html_text: str, soup: BeautifulSoup, domain: str) -> set[str]:
    found = set()
    for a in soup.select('a[href^="mailto:"]'):
        addr = a.get("href", "")[7:].split("?")[0].strip()
        if _EMAIL_RE.fullmatch(addr):
            found.add(addr.lower())
    for addr in _EMAIL_RE.findall(html_text):
        found.add(addr.lower())
    root = ".".join(domain.split(".")[-2:])
    return {e for e in found if not _BAD_EMAIL.search(e) and e.split("@")[1].endswith(root)}


def research_site(website: str) -> dict:
    """Returns {site_ok, summary, issues, emails, error}. Never raises."""
    result = {"site_ok": False, "summary": {}, "issues": [], "emails": [], "error": None}
    domain = normalize_domain(website)
    if not domain:
        result["error"] = "no usable website"
        return result
    url = website if website.startswith("http") else "https://" + website
    try:
        t0 = time.monotonic()
        r = fetch.get(url, retries=1)
        elapsed = time.monotonic() - t0
    except fetch.FetchError as e:
        result["error"] = str(e)[:300]
        if "robots" in str(e):
            return result
        result["issues"].append(_issue("site_unreachable", "Website did not respond", str(e)[:200], "high"))
        return result

    issues = result["issues"]
    final = r.url
    if r.status_code >= 400:
        result["error"] = f"HTTP {r.status_code}"
        issues.append(_issue("http_error", f"Homepage returns HTTP {r.status_code}", f"GET {final} -> {r.status_code}", "high"))
        return result
    result["site_ok"] = True
    html_text = r.text
    soup = BeautifulSoup(html_text, "lxml")
    title = (soup.title.get_text(strip=True) if soup.title else "")[:200]
    meta_desc = (soup.find("meta", attrs={"name": re.compile("^description$", re.I)}) or {}).get("content", "")
    og = {m.get("property"): m.get("content") for m in soup.find_all("meta", attrs={"property": re.compile("^og:")})}
    viewport = soup.find("meta", attrs={"name": re.compile("^viewport$", re.I)})
    h1s = [h.get_text(" ", strip=True)[:150] for h in soup.find_all("h1")]
    h2s = [h.get_text(" ", strip=True)[:150] for h in soup.find_all(["h2", "h3"])][:12]
    imgs = soup.find_all("img")
    imgs_no_alt = [i for i in imgs if not (i.get("alt") or "").strip()]
    links = []
    for a in soup.find_all("a", href=True):
        href = urljoin(final, a["href"])
        links.append((a.get_text(" ", strip=True)[:80], href))
    text = _visible_text(BeautifulSoup(html_text, "lxml"))

    # ---- evidence-based checks
    if urlparse(final).scheme != "https":
        issues.append(_issue("no_https", "Site served without HTTPS", f"final URL {final}", "high"))
    if elapsed > 3.0:
        issues.append(_issue("slow_ttfb", "Slow homepage response", f"homepage took {elapsed:.1f}s to download", "medium"))
    kb = len(r.content) / 1024
    if kb > 900:
        issues.append(_issue("heavy_html", "Very heavy homepage HTML", f"{kb:.0f} KB of HTML before images/scripts", "low"))
    if not title:
        issues.append(_issue("no_title", "Missing <title>", "no <title> tag on homepage", "medium"))
    elif len(title) > 70:
        issues.append(_issue("long_title", "Title too long for search results", f"{len(title)} chars: {title!r}", "low"))
    if not meta_desc:
        issues.append(_issue("no_meta_description", "No meta description (weak search/social snippet)", "no <meta name=description>", "medium"))
    if not og.get("og:image"):
        issues.append(_issue("no_og_image", "No social preview image", "no og:image meta tag; links shared on LinkedIn/X show no card", "low"))
    if not viewport:
        issues.append(_issue("no_viewport", "Not mobile-optimised", "no <meta name=viewport>", "high"))
    if len(h1s) == 0:
        issues.append(_issue("no_h1", "No H1 headline on homepage", "0 <h1> tags", "low"))
    elif len(h1s) > 2:
        issues.append(_issue("many_h1", "Multiple competing H1 headlines", f"{len(h1s)} <h1> tags", "low"))
    if len(text) < 400:
        issues.append(_issue("thin_or_js_only", "Homepage has almost no server-rendered text",
                             f"only {len(text)} chars of text without JavaScript; crawlers and AI search see little", "medium"))
    if imgs and len(imgs_no_alt) / len(imgs) > 0.5 and len(imgs_no_alt) >= 3:
        issues.append(_issue("img_alt", "Most images lack alt text", f"{len(imgs_no_alt)}/{len(imgs)} images without alt", "low"))
    if _LOREM.search(text):
        issues.append(_issue("placeholder", "Placeholder copy on live site", _LOREM.search(text).group(0), "medium"))
    years = [int(y) for y in re.findall(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?(20\d{2})", html_text, re.I)]
    if years and max(years) < datetime.now().year - 1:
        issues.append(_issue("stale_copyright", "Stale copyright year", f"footer says {max(years)}", "low"))
    hdrs = {k.lower(): v for k, v in r.headers.items()}
    missing = [h for h in ("strict-transport-security", "content-security-policy", "x-content-type-options") if h not in hdrs]
    if len(missing) == 3:
        issues.append(_issue("security_headers", "No basic security headers", "missing: " + ", ".join(missing), "low"))

    found_pages: dict[str, str] = {}
    same_host = urlparse(final).hostname
    for label, rx in _SUBPAGE_HINTS.items():
        for txt, href in links:
            pu = urlparse(href)
            if pu.scheme in ("http", "https") and pu.hostname == same_host and (rx.search(txt) or rx.search(pu.path)):
                found_pages[label] = href
                break
    if "pricing" not in found_pages:
        issues.append(_issue("no_pricing", "No pricing page linked from homepage", "no link matching pricing/plans", "low"))
    if "privacy" not in found_pages:
        issues.append(_issue("no_privacy", "No privacy policy linked", "no link matching 'privacy' on homepage", "medium"))

    emails = _emails(html_text, soup, domain)
    # Visit up to 2 extra pages (contact/about) for facts + emails, politely.
    extra_text = []
    for label in ("contact", "about"):
        href = found_pages.get(label)
        if not href or href.rstrip("/") == final.rstrip("/"):
            continue
        try:
            rr = fetch.get(href, retries=0)
            if rr.status_code == 200:
                s2 = BeautifulSoup(rr.text, "lxml")
                emails |= _emails(rr.text, s2, domain)
                extra_text.append(f"[{label}] " + _visible_text(s2)[:1500])
            else:
                issues.append(_issue("broken_link", f"Broken '{label}' link", f"{href} -> HTTP {rr.status_code}", "medium"))
        except fetch.FetchError as e:
            if "robots" not in str(e):
                issues.append(_issue("broken_link", f"'{label}' page unreachable", f"{href}: {str(e)[:120]}", "medium"))
    if not emails and "contact" not in found_pages:
        issues.append(_issue("no_contact", "No public contact route", "no mailto/contact page found on homepage", "medium"))

    result["emails"] = sorted(emails)
    result["summary"] = {
        "final_url": final, "title": title, "meta_description": meta_desc[:300], "h1": h1s[:3], "headings": h2s,
        "text_excerpt": text[:3000], "extra_pages": extra_text, "pages_found": found_pages,
        "response_seconds": round(elapsed, 2), "html_kb": round(kb),
    }
    return result
