"""Daily application caps and human-paced delays."""
from __future__ import annotations

import json
import random
import re
import time
from datetime import date
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from .. import db, settings

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.I)


def kind_for(job: dict) -> str:
    """Return 'linkedin' if the job URL host contains 'linkedin.com', else 'other'."""
    raw = ((job or {}).get("url") or "").strip()
    if not raw:
        return "other"
    if not _SCHEME_RE.match(raw):
        raw = "https://" + raw
    try:
        host = (urlsplit(raw).hostname or "").lower()
    except ValueError:
        return "other"
    return "linkedin" if (host == "linkedin.com" or host.endswith(".linkedin.com")) else "other"


def applies_today(kind: str) -> int:
    """Count today's submitted or submit-clicked applications whose job kind_for() equals kind."""
    with db.connect() as c:
        rows = c.execute(
            "SELECT j.url FROM applications a "
            "JOIN jobs j ON j.id = a.job_id "
            "WHERE date(COALESCE(a.submit_clicked_at, CASE WHEN a.status = 'applied' THEN a.submitted_at END), 'localtime') "
            "= date('now', 'localtime')"
        ).fetchall()
    return sum(1 for r in rows if kind_for({"url": r["url"]}) == kind)


def allowed(kind: str) -> bool:
    """Return True if applies_today(kind) is below the configured daily cap for kind."""
    cap = settings.HUNTER_CAP_LINKEDIN if kind == "linkedin" else settings.HUNTER_CAP_OTHER
    return applies_today(kind) < cap


def human_delay(
    min_s: float = 25,
    max_s: float = 90,
    sleep: Callable[[float], None] = time.sleep,
) -> float:
    """Sleep a random duration in [min_s, max_s] via sleep and return the seconds."""
    delay = random.uniform(min_s, max_s)
    sleep(delay)
    return delay


def agent_applies_today() -> int:
    """Count today's (local date) applications whose engine is 'agent' (each costs LLM calls, submitted or not)."""
    with db.connect() as c:
        row = c.execute(
            "SELECT COUNT(*) FROM applications WHERE engine = 'agent' "
            "AND date(updated_at, 'localtime') = date('now', 'localtime')"
        ).fetchone()
    return int(row[0] or 0)


def agent_allowed() -> bool:
    """True while today's agent applications are below settings.AGENT_DAILY_CAP."""
    return agent_applies_today() < int(settings.AGENT_DAILY_CAP)


def _agent_pause_path() -> Path:
    return Path(settings.DATA_DIR) / "agent_pause.json"


def agent_paused_today() -> bool:
    """True if pause_agent_today() was called today (local date). A missing/corrupt file means not paused."""
    try:
        data = json.loads(_agent_pause_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("date") == date.today().isoformat()


def pause_agent_today(reason: str) -> None:
    """Pause the agent engine for the rest of today (e.g. Gemini quota); stored with the date."""
    path = _agent_pause_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"date": date.today().isoformat(), "reason": (reason or "")[:300]}),
        encoding="utf-8",
    )
