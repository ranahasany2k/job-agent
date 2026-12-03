"""SQLite persistence: companies (deduped by domain), research, debates, drafts, sends, runs."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator
from urllib.parse import urlparse

from .settings import DB_PATH

_LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT UNIQUE NOT NULL,            -- normalized domain, or 'name:<slug>' when no website
    name TEXT NOT NULL,
    website TEXT,
    one_liner TEXT,
    description TEXT,
    tags TEXT,                           -- JSON list
    sources TEXT,                        -- JSON list of {source, url, seen_at}
    batch TEXT,
    team_size INTEGER,
    launched_at TEXT,
    fit_score INTEGER DEFAULT 0,
    status TEXT DEFAULT 'new',           -- new|researched|drafted|needs_contact|approved|sent|rejected|do_not_contact|error|skipped
    status_note TEXT,
    first_seen TEXT,
    last_seen TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS research (
    company_id INTEGER PRIMARY KEY REFERENCES companies(id),
    fetched_at TEXT,
    site_ok INTEGER,
    site_summary TEXT,                   -- JSON: title, meta, headings, text excerpt, pages
    site_issues TEXT,                    -- JSON list of {id, title, evidence, severity}
    emails TEXT,                         -- JSON list
    analysis TEXT,                       -- JSON from analyst agent
    error TEXT
);
CREATE TABLE IF NOT EXISTS debate_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER REFERENCES companies(id),
    round INTEGER,
    speaker TEXT,                        -- pitcher|critic
    content TEXT,                        -- JSON
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER REFERENCES companies(id),
    recipient TEXT,
    subject TEXT,
    body TEXT,
    critic_score INTEGER,
    grounding_flags TEXT,                -- JSON list of strings
    llm_backend TEXT,
    status TEXT DEFAULT 'draft',         -- draft|approved|sending|rejected|sent|send_failed
    created_at TEXT,
    updated_at TEXT,
    approved_at TEXT,
    sending_at TEXT,
    sent_at TEXT,
    send_error TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT,
    finished_at TEXT,
    status TEXT,
    stats TEXT,                          -- JSON
    log TEXT
);
CREATE INDEX IF NOT EXISTS idx_companies_status ON companies(status);
CREATE INDEX IF NOT EXISTS idx_drafts_company ON drafts(company_id);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_domain(url: str | None) -> str | None:
    if not url:
        return None
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return None
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        return None
    return host


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def company_key(name: str, website: str | None) -> str:
    dom = normalize_domain(website)
    return dom if dom else f"name:{slugify(name)}"


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    with _LOCK:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def init_db() -> None:
    with connect() as c:
        c.executescript(SCHEMA)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(drafts)")}
        if "sending_at" not in cols:
            c.execute("ALTER TABLE drafts ADD COLUMN sending_at TEXT")


def jdump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)


def jload(v: str | None, default: Any = None) -> Any:
    if not v:
        return default
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return default


def upsert_company(lead: dict) -> tuple[int, bool]:
    """Insert or merge a sourced lead. Returns (company_id, is_new)."""
    key = company_key(lead["name"], lead.get("website"))
    ts = now()
    src = {"source": lead["source"], "url": lead.get("source_url"), "seen_at": ts}
    with connect() as c:
        row = c.execute("SELECT * FROM companies WHERE key=?", (key,)).fetchone()
        if row is None and not key.startswith("name:"):
            # A company first seen without a website (e.g. news) may now have one.
            row = c.execute("SELECT * FROM companies WHERE key=?", (f"name:{slugify(lead['name'])}",)).fetchone()
            if row is not None:
                c.execute("UPDATE companies SET key=?, website=? WHERE id=?", (key, lead.get("website"), row["id"]))
        if row is None:
            cur = c.execute(
                """INSERT INTO companies (key,name,website,one_liner,description,tags,sources,batch,team_size,
                   launched_at,fit_score,status,first_seen,last_seen,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    key, lead["name"], lead.get("website"), lead.get("one_liner"), lead.get("description"),
                    jdump(lead.get("tags") or []), jdump([src]), lead.get("batch"), lead.get("team_size"),
                    lead.get("launched_at"), int(lead.get("fit_score") or 0), "new", ts, ts, ts,
                ),
            )
            return int(cur.lastrowid), True
        sources = jload(row["sources"], [])
        if not any(s.get("source") == src["source"] for s in sources):
            sources.append(src)
        tags = sorted(set(jload(row["tags"], []) + list(lead.get("tags") or [])))
        c.execute(
            """UPDATE companies SET last_seen=?, sources=?, tags=?,
               one_liner=COALESCE(NULLIF(one_liner,''), ?), description=COALESCE(NULLIF(description,''), ?),
               website=COALESCE(website, ?), batch=COALESCE(batch, ?), team_size=COALESCE(team_size, ?),
               fit_score=MAX(fit_score, ?) WHERE id=?""",
            (
                ts, jdump(sources), jdump(tags), lead.get("one_liner"), lead.get("description"), lead.get("website"),
                lead.get("batch"), lead.get("team_size"), int(lead.get("fit_score") or 0), row["id"],
            ),
        )
        return int(row["id"]), False


def set_status(company_id: int, status: str, note: str | None = None) -> None:
    with connect() as c:
        c.execute("UPDATE companies SET status=?, status_note=?, updated_at=? WHERE id=?", (status, note, now(), company_id))


def get_company(company_id: int) -> dict | None:
    with connect() as c:
        row = c.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()
        return dict(row) if row else None
