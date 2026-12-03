"""Job Hunter schema (jobs, applications, approvals, needs_you) on the single hunter.db, plus job dedupe."""
from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit

from . import db, jobs, settings
from .db import jdump, now, slugify

JOB_STATUSES = (
    "new", "skipped", "matched", "prepared", "awaiting_approval", "approved",
    "rejected", "applying", "applied", "needs_you", "failed",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT,
    url TEXT,
    canonical_url TEXT UNIQUE,
    dedupe_key TEXT,
    company TEXT,
    company_id INTEGER REFERENCES companies(id),
    title TEXT,
    location TEXT,
    description TEXT,
    posted_at TEXT,
    apply_type TEXT,
    ats TEXT,
    score REAL,
    reasons TEXT,                         -- JSON
    status TEXT DEFAULT 'new',
    status_note TEXT,
    first_seen TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_dedupe ON jobs(dedupe_key);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER UNIQUE REFERENCES jobs(id),
    cv_pdf TEXT,
    cv_docx TEXT,
    cover_letter TEXT,
    answers TEXT,                         -- JSON
    status TEXT,
    error TEXT,
    screenshot TEXT,
    attempts INTEGER DEFAULT 0,
    submitted_at TEXT,
    submit_clicked_at TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_type TEXT,
    item_id INTEGER,
    decision TEXT,
    edited_text TEXT,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS needs_you (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER REFERENCES jobs(id),
    reason TEXT,
    question TEXT,
    field_type TEXT,
    options TEXT,                         -- JSON
    created_at TEXT,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS li_messages (id INTEGER PRIMARY KEY, company_id INTEGER, job_id INTEGER,
    person_name TEXT, profile_url TEXT, kind TEXT CHECK(kind IN ('connect_note','message','followup','reply')),
    body TEXT, status TEXT DEFAULT 'draft' CHECK(status IN ('draft','approved','sent','rejected')),
    reply_snippet TEXT, replied_at TEXT, created_at TEXT, approved_at TEXT, sent_at TEXT);

CREATE TABLE IF NOT EXISTS li_unmatched (id INTEGER PRIMARY KEY, person_name TEXT, snippet TEXT, kind TEXT,
    received_at TEXT, resolved INTEGER DEFAULT 0);

CREATE TABLE IF NOT EXISTS connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    first_name TEXT,
    last_name TEXT,
    full_name TEXT,
    profile_url TEXT UNIQUE,
    email TEXT,
    company TEXT,
    company_norm TEXT,
    position TEXT,
    connected_on TEXT,
    role_tag TEXT CHECK(role_tag IN ('hr','senior','peer','other')),
    seniority INTEGER CHECK(seniority BETWEEN 0 AND 3),
    degree INTEGER DEFAULT 1,
    source TEXT DEFAULT 'csv',
    added_at TEXT,
    imported_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_connections_company_norm ON connections(company_norm);
"""

# job-identifying query params (lowercase); everything else (utm_*, refId, trackingId, ...) is tracking
_KEEP_QUERY = {"id", "jobid", "job_id", "currentjobid", "gh_jid", "jk"}


def init() -> None:
    settings.ensure_migrated()
    db.init_db()
    jobs.init()
    with db.connect() as c:
        c.executescript(SCHEMA)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(drafts)")}
        if "kind" not in cols:
            c.execute("ALTER TABLE drafts ADD COLUMN kind TEXT DEFAULT 'pitch'")
        if "job_id" not in cols:
            c.execute("ALTER TABLE drafts ADD COLUMN job_id INTEGER")
        if "sending_at" not in cols:
            c.execute("ALTER TABLE drafts ADD COLUMN sending_at TEXT")
        job_cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
        if "website" not in job_cols:
            c.execute("ALTER TABLE jobs ADD COLUMN website TEXT")
        li_cols = {r["name"] for r in c.execute("PRAGMA table_info(li_messages)")}
        if "accepted_at" not in li_cols:
            c.execute("ALTER TABLE li_messages ADD COLUMN accepted_at TEXT")
        app_cols = {r["name"] for r in c.execute("PRAGMA table_info(applications)")}
        if "created_at" not in app_cols:
            c.execute("ALTER TABLE applications ADD COLUMN created_at TEXT")
        if "submit_clicked_at" not in app_cols:
            c.execute("ALTER TABLE applications ADD COLUMN submit_clicked_at TEXT")
        if "engine" not in app_cols:
            c.execute("ALTER TABLE applications ADD COLUMN engine TEXT")
        conn_cols = {r["name"] for r in c.execute("PRAGMA table_info(connections)")}
        if "degree" not in conn_cols:
            c.execute("ALTER TABLE connections ADD COLUMN degree INTEGER DEFAULT 1")
        if "source" not in conn_cols:
            c.execute("ALTER TABLE connections ADD COLUMN source TEXT DEFAULT 'csv'")
        if "added_at" not in conn_cols:
            c.execute("ALTER TABLE connections ADD COLUMN added_at TEXT")


def canonical_url(url: str) -> str:
    """Lowercase host, no www., no fragment, no tracking query (keeps Indeed jk), no trailing slash."""
    u = urlsplit((url or "").strip())
    host = (u.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    keep = sorted((k.lower(), v) for k, v in parse_qsl(u.query) if k.lower() in _KEEP_QUERY)
    path = u.path.rstrip("/")
    out = f"{(u.scheme or 'https').lower()}://{host}{path}"
    if keep:
        out += "?" + urlencode(keep)
    return out


def dedupe_key(company: str, title: str, location: str) -> str:
    city = (location or "").split(",")[0]
    return f"{slugify(company)}|{slugify(title)}|{slugify(city)}"


def role_key(company: str, title: str) -> str:
    """Normalized company+title key ignoring location (empty if either part is blank)."""
    c_slug = slugify(company)
    t_slug = slugify(title)
    if not c_slug or not t_slug:
        return ""
    return f"{c_slug}|{t_slug}"


def _norm_location(location: str | None) -> str:
    loc = (location or "").strip()
    if not loc:
        return ""
    city = loc.split(",")[0]
    return slugify(city) or slugify(loc)


def find_duplicate_role_job(
    job_id: int,
    company: str,
    title: str,
    statuses: tuple[str, ...] = ("applied", "applying"),
    *,
    location: str = "",
    include_submit_touched_needs_you: bool = False,
) -> int | None:
    """Return another job's id with the same normalized company+title (and compatible location)."""
    rk = role_key(company, title)
    if not rk or (not statuses and not include_submit_touched_needs_you):
        return None
    clauses: list[str] = []
    params: list = [job_id]
    if statuses:
        q = ",".join("?" * len(statuses))
        clauses.append(f"j.status IN ({q})")
        params.extend(statuses)
    if include_submit_touched_needs_you:
        clauses.append("(j.status = 'needs_you' AND a.submit_clicked_at IS NOT NULL)")
    where_status = " OR ".join(clauses)
    loc_a = _norm_location(location)
    with db.connect() as c:
        rows = c.execute(
            f"""SELECT j.id, j.company, j.title, j.location
                FROM jobs j
                LEFT JOIN applications a ON a.job_id = j.id
                WHERE j.id != ? AND ({where_status})
                ORDER BY j.id ASC""",
            tuple(params),
        ).fetchall()
    for r in rows:
        if role_key(r["company"] or "", r["title"] or "") != rk:
            continue
        loc_b = _norm_location(r["location"] or "")
        if loc_a and loc_b and loc_a != loc_b:
            continue
        return int(r["id"])
    return None


def claim_job_for_applying(job_id: int) -> bool:
    """Atomically transition a job from 'approved' to 'applying'. Returns True iff claimed."""
    with db.connect() as c:
        cur = c.execute(
            "UPDATE jobs SET status='applying', updated_at=? WHERE id=? AND status='approved'",
            (now(), job_id),
        )
        return cur.rowcount == 1


def _row(r) -> dict | None:
    return dict(r) if r else None


def upsert_job(lead: dict) -> tuple[int, bool]:
    """Insert or merge a job. Matches on canonical_url OR dedupe_key. Returns (job_id, is_new)."""
    url = lead.get("url") or ""
    canon = canonical_url(url) if url else ""
    company, title, loc = lead.get("company") or "", lead.get("title") or "", lead.get("location") or ""
    key = dedupe_key(company, title, loc)
    can_key = bool(slugify(company) and slugify(title))
    desc = lead.get("description") or ""
    reasons = lead.get("reasons")
    ts = now()
    with db.connect() as c:
        row = None
        if canon:
            row = c.execute("SELECT * FROM jobs WHERE canonical_url=?", (canon,)).fetchone()
        if row is None and can_key:
            row = c.execute("SELECT * FROM jobs WHERE dedupe_key=? ORDER BY id LIMIT 1", (key,)).fetchone()
        if row is not None:
            upd = {"updated_at": ts}
            if len(desc) > len(row["description"] or ""):
                upd["description"] = desc
            for f in ("company_id", "posted_at", "apply_type", "ats", "location", "company", "title", "website"):
                if lead.get(f) and not row[f]:
                    upd[f] = lead[f]
            sets = ", ".join(f"{k}=?" for k in upd)
            c.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*upd.values(), row["id"]))
            return row["id"], False
        cur = c.execute(
            "INSERT INTO jobs(source,url,canonical_url,dedupe_key,company,company_id,title,location,description,"
            "posted_at,apply_type,ats,score,reasons,status,first_seen,updated_at,website) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (lead.get("source"), url, canon or None, key, company.strip(), lead.get("company_id"), title.strip(),
             loc, desc, lead.get("posted_at"), lead.get("apply_type"), lead.get("ats"), lead.get("score"),
             jdump(reasons) if reasons is not None else None, "new", ts, ts, lead.get("website") or None),
        )
        return cur.lastrowid, True


def set_job_status(job_id: int, status: str, note: str | None = None) -> None:
    if status not in JOB_STATUSES:
        raise ValueError(f"unknown job status: {status}")
    with db.connect() as c:
        c.execute("UPDATE jobs SET status=?, status_note=?, updated_at=? WHERE id=?", (status, note, now(), job_id))


def get_job(job_id) -> dict | None:
    with db.connect() as c:
        return _row(c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


def jobs_by_status(*statuses: str) -> list[dict]:
    if not statuses:
        return []
    q = ",".join("?" * len(statuses))
    with db.connect() as c:
        return [dict(r) for r in c.execute(f"SELECT * FROM jobs WHERE status IN ({q}) ORDER BY id", statuses)]


_APP_FIELDS = frozenset({
    "cv_pdf", "cv_docx", "cover_letter", "answers", "status", "error", "screenshot",
    "attempts", "submitted_at", "submit_clicked_at", "engine",
})


def set_job_score(job_id: int, score: float, reasons: list | None = None) -> None:
    with db.connect() as c:
        c.execute(
            "UPDATE jobs SET score=?, reasons=?, updated_at=? WHERE id=?",
            (score, jdump(reasons) if reasons is not None else None, now(), job_id),
        )


def get_application_by_job(job_id: int) -> dict | None:
    with db.connect() as c:
        return _row(c.execute("SELECT * FROM applications WHERE job_id=?", (job_id,)).fetchone())


def upsert_application(job_id: int, **fields) -> int:
    bad = set(fields) - _APP_FIELDS
    if bad:
        raise ValueError(f"unknown application field(s): {sorted(bad)}")
    ts = now()
    data = {
        k: (jdump(v) if k == "answers" and v is not None and not isinstance(v, str) else v)
        for k, v in fields.items()
    }
    data["updated_at"] = ts
    with db.connect() as c:
        row = c.execute("SELECT id FROM applications WHERE job_id=?", (job_id,)).fetchone()
        if row is not None:
            sets = ", ".join(f"{k}=?" for k in data)
            c.execute(f"UPDATE applications SET {sets} WHERE id=?", (*data.values(), row["id"]))
            return int(row["id"])
        insert_data = {**data, "created_at": ts}
        cols = ["job_id", *insert_data.keys()]
        q = ",".join("?" * len(cols))
        cur = c.execute(f"INSERT INTO applications ({','.join(cols)}) VALUES ({q})", (job_id, *insert_data.values()))
        return int(cur.lastrowid)
