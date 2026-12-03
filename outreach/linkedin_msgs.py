"""LinkedIn message DRAFTS only. Nothing is sent or scraped here; the user sends manually, then calls mark_sent."""
from __future__ import annotations

import logging
import re
from datetime import date, datetime

from . import agents, db, followups

log = logging.getLogger("outreach.linkedin_msgs")

CONNECT_NOTE_MAX = 300
_URL_RE = re.compile(r"(?<![\w./@-])https://(?:[a-z]+\.)?linkedin\.com/in/[\w\-%.]+/?", re.I)
_PROFILE_FULL = re.compile(r"https://(?:[a-z]+\.)?linkedin\.com/in/[\w\-%.]+/?", re.I)
_NAME_RE = re.compile(
    r"(?i:recruiter|hiring manager|posted by|contact|reach out to)[ \t]*[:\-][ \t]*"
    r"([A-Z][A-Za-z.'\-]+(?:[ \t]+[A-Z][A-Za-z.'\-]+){0,3})"
)
_FULLNAME_RE = re.compile(r"\b[A-Z][a-z]+ [A-Z][a-z]+\b")
_GREETING_RE = re.compile(r"^\s*(?:hi|hello|hey|dear)\s+", re.I)
_BAD_NOTE_RE = re.compile(r"https?|www\.|linkedin\.com", re.I)
_BODY_SCHEMA = '{"body": "LinkedIn connection note, at most 280 characters, plain text, no emojis"}'


def _person_from_text(text: str) -> tuple[str | None, str | None]:
    """Name from a labelled line plus a LinkedIn URL on the same/next 2 lines, or whose slug has the name."""
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        m = _NAME_RE.search(line)
        if not m:
            continue
        name = m.group(1).strip()
        for j in range(i, min(i + 3, len(lines))):
            u = _URL_RE.search(lines[j])
            if u:
                return name, u.group(0).rstrip("/.")
        tokens = [t.lower() for t in re.split(r"[ .]+", name) if len(t) >= 3]
        for u in _URL_RE.finditer(text):
            slug = u.group(0).rstrip("/").rsplit("/", 1)[-1].lower()
            if tokens and any(t in slug for t in (tokens[0], tokens[-1])):
                return name, u.group(0).rstrip("/.")
    return None, None


def _person_from_research(company_id: int) -> tuple[str | None, str | None]:
    with db.connect() as c:
        row = c.execute("SELECT analysis, site_summary FROM research WHERE company_id = ?", (company_id,)).fetchone()
    if row is None:
        return None, None
    for col in ("analysis", "site_summary"):
        data = db.jload(row[col], None)
        if isinstance(data, dict):
            name = data.get("person_name") or data.get("contact_name")
            url = data.get("profile_url") or data.get("linkedin_url")
            if name and url and _PROFILE_FULL.fullmatch(str(url).strip()):
                return str(name).strip(), str(url).strip()
    return None, None


def _company_for_job(job: dict) -> dict | None:
    with db.connect() as c:
        if job.get("company_id") is not None:
            r = c.execute("SELECT * FROM companies WHERE id = ?", (job["company_id"],)).fetchone()
            if r is not None:
                return dict(r)
        name = (job.get("company") or "").strip()
        if name:
            r = c.execute("SELECT * FROM companies WHERE LOWER(TRIM(name)) = LOWER(?)", (name,)).fetchone()
            if r is not None:
                return dict(r)
    return None


def _pending_exists(company_id: int | None, profile_url: str) -> bool:
    with db.connect() as c:
        return c.execute(
            "SELECT 1 FROM li_messages WHERE profile_url = ? AND company_id IS ? "
            "AND status IN ('draft','approved','sent') AND kind IN ('connect_note','message') LIMIT 1",
            (profile_url, company_id),
        ).fetchone() is not None


def _research_for(company_id: int | None) -> dict:
    if company_id is None:
        return {}
    with db.connect() as c:
        row = c.execute("SELECT site_summary, site_issues FROM research WHERE company_id = ?", (company_id,)).fetchone()
    if row is None:
        return {}
    return {"summary": db.jload(row["site_summary"], {}) or {}, "issues": db.jload(row["site_issues"], []) or []}


def _trim(text: str, limit: int = CONNECT_NOTE_MAX) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip(" ,;:-")


def _note_ok(body: str, person: str, cname: str) -> bool:
    if not body or len(body) > CONNECT_NOTE_MAX or _BAD_NOTE_RE.search(body):
        return False
    allowed = {t.lower() for t in re.findall(r"[A-Za-z]+", f"{person} {cname}")}
    for m in _FULLNAME_RE.finditer(_GREETING_RE.sub("", body, count=1)):
        if not all(w.lower() in allowed for w in m.group(0).split()):
            return False
    return True


def _compose_note(person: str, company: dict | None, job: dict | None) -> str:
    """Grounded via agents (candidate facts + grounding_flags); deterministic template on any problem."""
    first = person.split()[0]
    cname = (company or {}).get("name") or (job or {}).get("company") or "your team"
    role = (job or {}).get("title")
    fallback = _trim(f"Hi {first}, I'm interested in the {role} role at {cname} and would value connecting."
                     if role else f"Hi {first}, I admire the work at {cname} and would value connecting.")
    if not company:
        return fallback
    try:
        research = _research_for(company["id"])
        grounded = {**company, "description": f"{person}. {company.get('description') or ''}"}
        prompt = (
            "ROLE: Write a short LinkedIn connection note from the candidate to the person below. Use ONLY the "
            "candidate facts and company data given; no numbers or claims that are not in them; no pitch, no ask "
            f"beyond connecting. Address them as {first}.\n\nCANDIDATE FACTS:\n{agents.candidate_facts()}\n\n"
            f"COMPANY DATA:\n{agents._company_context(company, research)}\n"
            f"ROLE OF INTEREST: {role or 'n/a'}"
        )
        body = str(agents.complete_json(prompt, _BODY_SCHEMA).get("body") or "").strip()
        if not _note_ok(body, person, cname) or agents.grounding_flags(body, "", grounded, research):
            return fallback
    except Exception as e:  # LLM/profile problems must never break the nightly run
        log.warning("li note drafting fell back to template: %s", e)
        return fallback
    return body


def _insert(company_id, job_id, person, url, kind, body) -> int:
    with db.connect() as c:
        return int(c.execute(
            "INSERT INTO li_messages(company_id,job_id,person_name,profile_url,kind,body,status,created_at) "
            "VALUES(?,?,?,?,?,?, 'draft', ?)",
            (company_id, job_id, person, url, kind, body, db.now()),
        ).lastrowid)


def draft_for_job(job_id: int) -> int | None:
    with db.connect() as c:
        row = c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    job = dict(row)
    company = _company_for_job(job)
    cid = int(company["id"]) if company else None
    name, url = _person_from_text(job.get("description") or "")
    if not (name and url) and cid is not None:
        name, url = _person_from_research(cid)
    if not (name and url):
        return None
    if cid is None:
        return None
    ok, _ = followups.can_contact(cid, "pitch", channel="li")
    if not ok:
        return None
    if _pending_exists(cid, url):
        return None
    return _insert(cid, job_id, name, url, "connect_note", _compose_note(name, company, job))


def draft_for_company(company_id: int) -> int | None:
    with db.connect() as c:
        row = c.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        jrow = c.execute("SELECT * FROM jobs WHERE company_id = ? ORDER BY id DESC LIMIT 1", (company_id,)).fetchone()
    if row is None:
        return None
    company, job = dict(row), (dict(jrow) if jrow else None)
    name, url = _person_from_research(company_id)
    if not (name and url) and job:
        name, url = _person_from_text(job.get("description") or "")
    if not (name and url):
        return None
    ok, _ = followups.can_contact(company_id, "pitch", channel="li")
    if not ok or _pending_exists(company_id, url):
        return None
    return _insert(company_id, job["id"] if job else None, name, url, "connect_note", _compose_note(name, company, job))


def draft_followups(today: date | datetime | None = None, limit: int | None = None) -> int:
    """One follow-up draft per sent message/note that is >= 7 days old with no reply."""
    sql, args = followups._cutoff_sql(today, 7, "before")
    drafted = 0
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            f"SELECT * FROM li_messages WHERE status = 'sent' AND kind IN ('connect_note','message') "
            f"AND replied_at IS NULL AND {sql} ORDER BY id", args)]
    for r in rows:
        if limit is not None and drafted >= limit:
            break
        with db.connect() as c:
            exists = c.execute(
                "SELECT 1 FROM li_messages WHERE kind = 'followup' AND profile_url IS ? AND company_id IS ? "
                "AND status IN ('draft','approved','sent') LIMIT 1", (r["profile_url"], r["company_id"]),
            ).fetchone()
        if exists:
            continue
        if r["company_id"] is not None:
            ok, _ = followups.can_contact(r["company_id"], "followup", channel="li", today=today)
            if not ok:
                continue
        first = (r["person_name"] or "there").split()[0]
        body = (f"Hi {first}, just following up on my earlier note. I'd be glad to connect "
                "if the timing suits you. Thank you for your time.")
        _insert(r["company_id"], r["job_id"], r["person_name"], r["profile_url"], "followup", body)
        drafted += 1
    return drafted


def mark_sent(msg_id: int) -> None:
    """approved -> sent (called after the user sends manually)."""
    with db.connect() as c:
        cur = c.execute(
            "UPDATE li_messages SET status = 'sent', sent_at = ? WHERE id = ? AND status = 'approved'",
            (db.now(), msg_id),
        )
        if cur.rowcount != 1:
            raise ValueError(f"li message {msg_id} is not approved")


def _norm_name(name: str | None) -> str:
    return " ".join((name or "").split()).lower()


def _slug_of(url: str | None) -> str:
    return (url or "").rstrip("/").rsplit("/", 1)[-1].lower()


def apply_notifications(items: list[dict]) -> dict:
    """Match notification emails to sent li_messages by person name. Exactly one match -> mark replied and
    draft a reply (never approved); zero or several -> li_unmatched for the user to resolve."""
    matched = unmatched = 0
    for it in items:
        key = _norm_name(it.get("person_name"))
        snippet = it.get("snippet") or ""
        with db.connect() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM li_messages WHERE status = 'sent' "
                "AND kind IN ('connect_note','message','followup')")
                if key and _norm_name(r["person_name"]) == key]
            slug = (it.get("profile_slug") or "").lower()
            if len(rows) == 1 and slug and slug != _slug_of(rows[0]["profile_url"]):
                rows = []
            if len(rows) != 1:
                dup = c.execute(
                    "SELECT 1 FROM li_unmatched WHERE person_name IS ? AND kind IS ? AND received_at IS ? "
                    "AND snippet IS ?", (it.get("person_name"), it.get("kind"), it.get("received_at"), snippet)).fetchone()
                if not dup:
                    c.execute("INSERT INTO li_unmatched(person_name,snippet,kind,received_at,resolved) "
                              "VALUES(?,?,?,?,0)",
                              (it.get("person_name"), snippet, it.get("kind"), it.get("received_at")))
                    unmatched += 1
                continue
            row = rows[0]
            if it.get("kind") == "accepted":
                if not row.get("accepted_at"):
                    c.execute("UPDATE li_messages SET accepted_at = ? WHERE id = ?",
                              (it.get("received_at") or db.now(), row["id"]))
                continue  # an accepted invitation is not a reply: no replied_at, no reply draft
            if row["replied_at"]:
                continue  # already processed (nightly window overlaps)
            c.execute("UPDATE li_messages SET replied_at = ?, reply_snippet = ? WHERE id = ?",
                      (it.get("received_at") or db.now(), snippet, row["id"]))
        first = (row["person_name"] or "there").split()[0]
        body = (f"Hi {first}, thank you for getting back to me. I'd be glad to continue the conversation "
                "whenever suits you.")
        _insert(row["company_id"], row["job_id"], row["person_name"], row["profile_url"], "reply", body)
        matched += 1
    return {"matched": matched, "unmatched": unmatched}


def set_status(msg_id: int, status: str) -> None:
    """draft -> approved/rejected."""
    if status not in ("approved", "rejected"):
        raise ValueError("bad status")
    with db.connect() as c:
        cur = c.execute(
            "UPDATE li_messages SET status = ?, approved_at = CASE WHEN ? = 'approved' THEN ? ELSE approved_at END "
            "WHERE id = ? AND status = 'draft'", (status, status, db.now(), msg_id))
        if cur.rowcount != 1:
            raise ValueError(f"li message {msg_id} is not a draft")


def save_body(msg_id: int, body: str) -> None:
    """Edit a body; an edited approved message returns to draft (needs re-approval)."""
    with db.connect() as c:
        cur = c.execute("UPDATE li_messages SET body = ?, status = 'draft', approved_at = NULL "
                        "WHERE id = ? AND status IN ('draft','approved')", (body, msg_id))
        if cur.rowcount != 1:
            raise ValueError(f"li message {msg_id} cannot be edited")


def get_message(msg_id: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM li_messages WHERE id = ?", (msg_id,)).fetchone()
    return dict(r) if r else None


def resolve_unmatched(uid: int) -> None:
    with db.connect() as c:
        c.execute("UPDATE li_unmatched SET resolved = 1 WHERE id = ?", (uid,))
