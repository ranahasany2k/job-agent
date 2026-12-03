"""LinkedIn reply / connection-accepted detection from the user's OWN notification emails (Gmail IMAP, read-only).

LinkedIn itself is never fetched. Mailbox opened with select(readonly=True), messages fetched with BODY.PEEK.
Credentials come from settings (.env) and are never printed or logged.
"""
from __future__ import annotations

import email
import imaplib
import logging
import re
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import parseaddr, parsedate_to_datetime

from bs4 import BeautifulSoup

from ..settings import SMTP_PASSWORD, SMTP_USER

log = logging.getLogger("outreach.discovery.li_notifications")

IMAP_HOST, IMAP_PORT = "imap.gmail.com", 993
SENDERS = ("messages-noreply@linkedin.com", "invitations@linkedin.com")
_MSG_SUBJ = re.compile(r"^(?:re:\s*)?(.+?)\s+(?:sent you a message|messaged you|replied to your message)", re.I)
_ACC_SUBJ = re.compile(r"^(.+?)\s+accepted your (?:invitation|connection request)", re.I)
_SNIPPET_MAX = 300
_SLUG = re.compile(r"https://(?:[a-z]+\.)?linkedin\.com/in/([\w\-%.]+)", re.I)
_AUTH_OK = re.compile(r"\b(?:dkim|dmarc)=pass\b[^;]*?header\.(?:d|from|i)=@?(?:[\w-]+\.)*linkedin\.com\b", re.I)


def _authentic(msg) -> bool:
    """Sender address is exactly a LinkedIn notification sender AND the receiving server verified DKIM/DMARC."""
    if parseaddr(str(msg["From"] or ""))[1].lower() not in SENDERS:
        return False
    addrs = getattr(msg["From"], "addresses", None)  # structured header: must be a single, allowed address
    if addrs is not None and (len(addrs) != 1 or addrs[0].addr_spec.lower() not in SENDERS):
        return False
    results = msg.get_all("Authentication-Results") or []
    return any(_AUTH_OK.search(str(r)) for r in results)


def _html_of(msg) -> str:
    part = msg.get_body(preferencelist=("html", "plain"))
    if part is None:
        return ""
    try:
        return part.get_content()
    except Exception:
        return ""


def parse(raw_email: bytes) -> dict | None:
    """One raw notification -> {kind, person_name, snippet, received_at}; None if it is not one we understand."""
    msg = email.message_from_bytes(raw_email, policy=policy.default)
    if not _authentic(msg):
        return None
    subject = " ".join(str(msg["Subject"] or "").split())
    kind, m = "message", _MSG_SUBJ.match(subject)
    if m is None:
        kind, m = "accepted", _ACC_SUBJ.match(subject)
    if m is None:
        return None
    name = " ".join(m.group(1).split())
    try:
        received = parsedate_to_datetime(msg["Date"]).astimezone(timezone.utc).isoformat() if msg["Date"] \
            else datetime.now(timezone.utc).isoformat()
    except (TypeError, ValueError):
        received = datetime.now(timezone.utc).isoformat()
    snippet = ""
    html = _html_of(msg)
    slug = next((m2.group(1).rstrip("/.") for m2 in _SLUG.finditer(html)), None)
    if kind == "message":
        soup = BeautifulSoup(html, "html.parser")
        node = soup.select_one(".message-body")
        if node is not None:
            snippet = " ".join(node.get_text(" ", strip=True).split())
        else:
            lines = [t for t in soup.stripped_strings if t.lower() not in ("reply", "view message")
                     and t.strip().lower() != name.lower()
                     and not _MSG_SUBJ.match(t)]
            snippet = lines[0] if lines else ""
    out = {"kind": kind, "person_name": name, "snippet": snippet[:_SNIPPET_MAX], "received_at": received}
    if slug:
        out["profile_slug"] = slug
    return out


def fetch(days: int = 3) -> list[dict]:
    """Read recent notification emails from Gmail (read-only). Missing credentials -> [] and a warning."""
    if not SMTP_USER or not SMTP_PASSWORD:
        log.warning("li_notifications skipped: GMAIL_SENDER / GMAIL_APP_PASSWORD not set in .env")
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
    out: list[dict] = []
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
                        parsed = parse(item[1])
                        if parsed:
                            out.append(parsed)
                    except Exception as e:
                        log.warning("li_notifications skipping malformed email %s: %s", n, e)
    except Exception as e:
        log.warning("li_notifications failed: imap: %s: %s", type(e).__name__, e)
    finally:
        if box is not None:
            try:
                box.logout()
            except Exception:
                pass
    return out
