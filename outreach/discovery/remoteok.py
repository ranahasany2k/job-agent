"""RemoteOK public JSON job feed. All HTTP goes through outreach.fetch."""
from __future__ import annotations

import logging

from .. import fetch as http
from . import Leads, ats_from_url, make_lead
from .ats_boards import DESC_LIMIT, MAX_BYTES, _strip_html, title_matches

log = logging.getLogger("outreach.discovery.remoteok")

URL = "https://remoteok.com/api"


def parse(data) -> list:
    out = []
    if not isinstance(data, list):
        return out
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            continue
        if idx == 0 and "position" not in item:
            continue
        title = str(item.get("position") or "").strip()
        if not title:
            continue
        url = str(item.get("url") or item.get("apply_url") or "").strip()
        if url.startswith("/"):
            url = "https://remoteok.com" + url
        apply_url = str(item.get("apply_url") or url).strip()
        ats = ats_from_url(apply_url)
        if ats:  # engines drive lead["url"], so it must be the ATS page itself
            url = apply_url
        out.append(make_lead(
            "remoteok", url, item.get("company") or "", title, "Remote",
            _strip_html(item.get("description") or "")[:DESC_LIMIT],
            item.get("date") or None, "ats" if ats else "external", ats,
        ))
    return [l for l in out if l["url"] and l["title"]]


def fetch(profile) -> Leads:
    out = Leads()
    try:
        data = http.get_json(URL, max_bytes=MAX_BYTES, timeout=60)
    except Exception as e:
        out.error = str(e)
        log.warning("remoteok fetch error: %s", out.error)
        return out
    roles = getattr(profile, "target_roles", []) or []
    for lead in parse(data):
        if title_matches(lead["title"], roles):
            out.append(lead)
    return out
