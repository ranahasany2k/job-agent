"""LinkedIn jobs from the user's OWN LinkedIn job-alert emails, read over Gmail IMAP (read-only).

LinkedIn itself is never fetched or scraped. Credentials come from settings (.env) and are never
printed, logged or stored. The mailbox is opened with select(readonly=True) and messages are fetched
with BODY.PEEK, so nothing is flagged, stored or deleted.
"""
from __future__ import annotations

import email
import imaplib
import logging
import re
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import parsedate_to_datetime

from bs4 import BeautifulSoup

from ..settings import SMTP_PASSWORD, SMTP_USER
from . import Leads, make_lead

log = logging.getLogger("outreach.discovery.linkedin_alerts")

IMAP_HOST, IMAP_PORT = "imap.gmail.com", 993
SENDERS = ("jobalerts-noreply@linkedin.com", "jobs-noreply@linkedin.com")
_JOB_ID = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#]*-)?(\d+)", re.I)


def _canon(href: str) -> tuple[str, str] | None:
    m = _JOB_ID.search(href or "")
    return (m.group(1), f"https://www.linkedin.com/jobs/view/{m.group(1)}/") if m else None


def _html_of(msg) -> str:
    part = msg.get_body(preferencelist=("html",))
    if part is None:
        return ""
    try:
        return part.get_content()
    except Exception:
        return ""


_SKIP_TEXT = {"view job", "apply", "easy apply", "see all jobs", "view jobs"}
_BADGE = re.compile(
    r"\b(easy apply|actively recruiting|be an early applicant|promoted|\d+\+? (?:connections?|school alumni|"
    r"company alumni|alumni|applicants?)|\d+ (?:hours?|days?|weeks?) ago)\b.*$", re.I)
_MODE = re.compile(r"\((?:on-?site|hybrid|remote)\)", re.I)


def _split_summary(rest: str) -> tuple[str, str, bool]:
    """'Company · Location (Mode) 2 connections Easy Apply' -> (company, location, easy_apply)."""
    easy = bool(re.search(r"easy apply", rest, re.I))
    company, _, loc = rest.partition("·")
    m = _MODE.search(loc)
    if m:
        loc = loc[:m.end()]
    else:
        loc = _BADGE.sub("", loc)
    return company.strip(), loc.strip(), easy


def _lines_after_title(anchor) -> list[str]:
    """Fallback for plain card layouts: text lines (company, location, badges) after the title link."""
    node = anchor
    for _ in range(6):  # climb to the smallest ancestor that holds more than just the title
        parent = node.parent
        if parent is None:
            break
        node = parent
        if len([t for t in node.stripped_strings if t.strip()]) >= 3:
            break
    lines = [t.strip() for t in node.stripped_strings if t.strip()]
    title = anchor.get_text(" ", strip=True)
    return lines[lines.index(title) + 1:] if title in lines else lines


def parse(raw_email: bytes) -> list:
    """Parse one raw RFC822 LinkedIn alert into JobLeads (one per unique job id).

    Real alerts link each job three times (logo, 'Title Company . Location badges', title only);
    the shortest link text is the title and the longer one carries company and location."""
    msg = email.message_from_bytes(raw_email, policy=policy.default)
    posted = None
    try:
        posted = parsedate_to_datetime(msg["Date"]).astimezone(timezone.utc).isoformat() if msg["Date"] else None
    except (TypeError, ValueError):
        pass
    soup = BeautifulSoup(_html_of(msg), "html.parser")
    groups: dict[str, dict] = {}
    for a in soup.find_all("a", href=True):
        c = _canon(a["href"])
        text = a.get_text(" ", strip=True)
        if not c or not text or text.lower() in _SKIP_TEXT:
            continue
        g = groups.setdefault(c[0], {"url": c[1], "anchors": []})
        g["anchors"].append((text, a))
    leads = []
    for g in groups.values():
        title, title_a = min(g["anchors"], key=lambda t: len(t[0]))
        summary = next((t for t, _ in g["anchors"] if len(t) > len(title) and t.startswith(title)), "")
        if summary:
            company, location, easy = _split_summary(summary[len(title):].strip())
        else:
            lines = _lines_after_title(title_a)
            easy = any(l.lower().replace("-", " ") == "easy apply" for l in lines)
            lines = [l for l in lines if l.lower() not in _SKIP_TEXT and not _BADGE.fullmatch(l)]
            company, location = (lines[0] if lines else ""), (lines[1] if len(lines) > 1 else "")
            if "·" in company and not location:
                company, location, _ = _split_summary(company)
        leads.append(make_lead("linkedin_alerts", g["url"], company or "Unknown", title, location, "", posted,
                               "easy_apply" if easy else "external", None))
    return leads


def fetch(days: int = 2) -> list:
    """Read recent alert emails from Gmail (read-only). Missing credentials -> [] and a warning."""
    if not SMTP_USER or not SMTP_PASSWORD:
        log.warning("linkedin_alerts skipped: GMAIL_SENDER / GMAIL_APP_PASSWORD not set in .env")
        return Leads()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
    out = Leads()
    leads: dict[str, dict] = {}
    box = None
    try:
        box = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
        box.login(SMTP_USER, SMTP_PASSWORD)
        box.select("INBOX", readonly=True)
        nums: set[bytes] = set()
        for sender in SENDERS:
            typ, data = box.search(None, "FROM", f'"{sender}"', "SINCE", since)
            if typ == "OK" and data and data[0]:
                nums.update(data[0].split())
        for n in sorted(nums, key=int):
            typ, data = box.fetch(n, "(BODY.PEEK[])")
            if typ != "OK":
                continue
            for item in data:
                if isinstance(item, tuple):
                    try:
                        for lead in parse(item[1]):
                            leads.setdefault(lead["url"], lead)
                    except Exception as e:
                        log.warning("linkedin_alerts skipping malformed email %s: %s", n, e)
    except Exception as e:
        # never include credentials; exception text from imaplib does not contain them
        out.error = f"imap: {type(e).__name__}: {e}"
        log.warning("linkedin_alerts failed: %s", out.error)
    finally:
        if box is not None:
            try:
                box.logout()
            except Exception:
                pass
    out.extend(leads.values())
    return out
