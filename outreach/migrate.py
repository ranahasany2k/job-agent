"""One-time read-only import of legacy job histories (ApplyPilot DB and matched_jobs.json)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import hunter_db
from .discovery import ats_from_url
from .settings import ROOT_DIR

APPLYPILOT_DB = Path.home() / ".applypilot" / "applypilot.db"
MATCHED_JOBS_PATH = ROOT_DIR.parent / "all_in_one_job_agent" / "output" / "matched_jobs.json"
LEGACY_DAILY_CAP = 20


def _parse_dt(val: str | None) -> datetime | None:
    s = (val or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_recent(val: str | None, days: int, now_utc: datetime) -> bool:
    dt = _parse_dt(val)
    if dt is None:
        return False
    return (now_utc - dt) <= timedelta(days=days)


def _pick(row: dict, *keys: str) -> str:
    for k in keys:
        v = row.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _read_applypilot(path: Path, days: int, now_utc: datetime) -> tuple[list[tuple[dict, bool]], str | None]:
    if not path.exists():
        return [], f"applypilot: missing {path}"
    conn = None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        table = "jobs" if "jobs" in tables else None
        if table is None:
            for t in tables:
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({t})").fetchall()}
                if "url" in cols or "title" in cols:
                    table = t
                    break
        if table is None:
            return [], "applypilot: no jobs table found"
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        if not cols:
            return [], f"applypilot: table {table} has no columns"
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        out: list[tuple[dict, bool]] = []
        for r in rows:
            d = dict(r)
            url = _pick(d, "url", "application_url", "job_url", "link")
            title = _pick(d, "title", "job_title", "role")
            if not url and not title:
                continue
            app_url = _pick(d, "application_url") or url
            desc = _pick(d, "full_description", "description", "jd")
            posted = _pick(d, "posted_at", "date_posted", "discovered_at", "created_at") or None
            ats = ats_from_url(app_url) or ats_from_url(url)
            lead = {
                "source": "legacy:applypilot",
                "url": url,
                "company": _pick(d, "company", "company_name", "employer"),
                "title": title,
                "location": _pick(d, "location", "job_location"),
                "description": desc,
                "posted_at": posted,
                "apply_type": "ats" if ats else "external",
                "ats": ats,
            }
            out.append((lead, _is_recent(posted, days, now_utc)))
        return out, None
    except (sqlite3.Error, OSError) as e:
        return [], f"applypilot: {type(e).__name__}: {e}"
    finally:
        if conn is not None:
            conn.close()


def _read_matched_jobs(path: Path, days: int, now_utc: datetime) -> tuple[list[tuple[dict, bool]], str | None]:
    if not path.exists():
        return [], f"matched_jobs: missing {path}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [], f"matched_jobs: {type(e).__name__}: {e}"
    items = raw if isinstance(raw, list) else (raw.get("jobs") if isinstance(raw, dict) else None)
    if not isinstance(items, list):
        return [], "matched_jobs: unexpected JSON shape"
    out: list[tuple[dict, bool]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = _pick(item, "url", "job_url", "link")
        title = _pick(item, "title", "job_title")
        if not url and not title:
            continue
        posted = _pick(item, "posted_at", "date_posted", "discovered_at") or None
        ats = ats_from_url(url)
        apply_type = "easy_apply" if item.get("easy_apply") else ("ats" if ats else "external")
        lead = {
            "source": "legacy:matched_jobs",
            "url": url,
            "company": _pick(item, "company", "company_name"),
            "title": title,
            "location": _pick(item, "location"),
            "description": _pick(item, "description", "full_description"),
            "posted_at": posted,
            "apply_type": apply_type,
            "ats": ats,
        }
        out.append((lead, _is_recent(posted, days, now_utc)))
    return out, None


def import_legacy(days: int = 21, first_day_cap: int = 20) -> dict:
    """Import ApplyPilot DB and matched_jobs.json read-only into hunter.db."""
    global LEGACY_DAILY_CAP
    LEGACY_DAILY_CAP = int(first_day_cap)
    hunter_db.init()
    now_utc = datetime.now(timezone.utc)
    counts: dict = {"total": 0, "new": 0, "skipped": 0, "duplicates": 0, "notes": []}

    entries: list[tuple[dict, bool]] = []
    for reader, path in ((_read_applypilot, APPLYPILOT_DB), (_read_matched_jobs, MATCHED_JOBS_PATH)):
        got, note = reader(Path(path), days, now_utc)
        entries.extend(got)
        if note:
            counts["notes"].append(note)

    counts["total"] = len(entries)
    for lead, is_recent in entries:
        job_id, is_new = hunter_db.upsert_job(lead)
        if not is_new:
            counts["duplicates"] += 1
            continue
        if is_recent:
            hunter_db.set_job_status(job_id, "new", "legacy")
            counts["new"] += 1
        else:
            hunter_db.set_job_status(job_id, "skipped", "legacy-history")
            counts["skipped"] += 1
    return counts
