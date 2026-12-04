"""Job-post outreach: paste a LinkedIn (or any) job link + the job description -> tailored, grounded email draft.

LinkedIn's robots.txt disallows automated reading and its terms forbid scraping, so this module never logs in
to LinkedIn or scrapes it. The user pastes the job description text; for non-LinkedIn job pages we try one
polite, robots-respecting fetch. The draft lands in the normal drafts table and goes through the same
edit -> approve -> type SEND flow in the dashboard. Nothing here sends email."""
from __future__ import annotations

import json
import logging
import re
import threading
import traceback
from urllib.parse import quote_plus, urlparse

from bs4 import BeautifulSoup

from . import db, fetch, research
from .agents import candidate_facts, grounding_flags, signature
from .llm import LLMError, complete_json
from .settings import CANDIDATE_PROFILE, DEBATE_ACCEPT_SCORE, DEBATE_ROUNDS

log = logging.getLogger("outreach.jobs")

JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT,
    company_id INTEGER REFERENCES companies(id),
    company_name TEXT,
    job_title TEXT,
    jd_text TEXT,
    recipient TEXT,
    status TEXT DEFAULT 'queued',        -- queued|working|drafted|error
    note TEXT,
    created_at TEXT,
    updated_at TEXT
);
"""


def _headline() -> str:
    from .profile import headline
    return str(CANDIDATE_PROFILE.get("headline") or headline())


def init() -> None:
    db.init_db()
    with db.connect() as c:
        c.executescript(JOBS_SCHEMA)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(drafts)")}
        if "job_post_id" not in cols:
            c.execute("ALTER TABLE drafts ADD COLUMN job_post_id INTEGER")


def is_linkedin(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def fetch_job_text(url: str) -> tuple[str, str]:
    """Best-effort: (text, note). Never touches LinkedIn."""
    if not url or is_linkedin(url):
        return "", "LinkedIn blocks automated reading (robots.txt / terms) - paste the job description text."
    try:
        r = fetch.get(url, retries=1)
        if r.status_code != 200:
            return "", f"job page returned HTTP {r.status_code} - paste the job description text."
        soup = BeautifulSoup(r.text, "lxml")
        return research._visible_text(soup)[:8000], "job page fetched"
    except fetch.FetchError as e:
        return "", f"could not read job page ({str(e)[:120]}) - paste the job description text."


def _set(job_id: int, status: str, note: str | None = None) -> None:
    with db.connect() as c:
        c.execute("UPDATE job_posts SET status=?, note=?, updated_at=? WHERE id=?", (status, note, db.now(), job_id))


def create_job(url: str, company_name: str, job_title: str, jd_text: str, website: str, recipient: str) -> int:
    init()
    url, company_name, jd_text = url.strip(), company_name.strip(), jd_text.strip()
    if not jd_text:
        jd_text, _ = fetch_job_text(url)
    cid, _ = db.upsert_company({
        "source": "linkedin_job" if is_linkedin(url) else "job_post", "source_url": url or None,
        "name": company_name, "website": website.strip() or None,
        "one_liner": f"Hiring: {job_title.strip()}" if job_title.strip() else None, "fit_score": 60,
    })
    with db.connect() as c:
        jid = c.execute(
            "INSERT INTO job_posts (url, company_id, company_name, job_title, jd_text, recipient, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (url, cid, company_name, job_title.strip(), jd_text, recipient.strip() or None, "queued", db.now(), db.now()),
        ).lastrowid
    return int(jid)


def update_job_meta(job_id: int, company_name: str, title: str, jd_text: str, recipient: str) -> None:
    """Update placeholder job_post metadata after extraction and point it at the resolved company."""
    init()
    company_name = (company_name or "").strip() or "Unknown"
    title = (title or "").strip() or "Role from post"
    jd_text = (jd_text or "").strip()
    recipient_clean = (recipient or "").strip() or None
    with db.connect() as c:
        row = c.execute("SELECT company_id, url FROM job_posts WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise ValueError(f"job_post {job_id} not found")
        old_cid = row["company_id"]
        url = row["url"] or ""
    new_cid, _ = db.upsert_company({
        "source": "linkedin_job" if is_linkedin(url) else "job_post",
        "source_url": url or None,
        "name": company_name,
        "website": None,
        "one_liner": f"Hiring: {title}",
        "fit_score": 60,
    })
    with db.connect() as c:
        c.execute(
            "UPDATE job_posts SET company_id=?, company_name=?, job_title=?, jd_text=?, recipient=?, updated_at=? WHERE id=?",
            (new_cid, company_name, title, jd_text, recipient_clean, db.now(), job_id),
        )
        if old_cid and old_cid != new_cid:
            used_jobs = c.execute("SELECT 1 FROM job_posts WHERE company_id=? LIMIT 1", (old_cid,)).fetchone()
            used_drafts = c.execute("SELECT 1 FROM drafts WHERE company_id=? LIMIT 1", (old_cid,)).fetchone()
            old_co = c.execute("SELECT name FROM companies WHERE id=?", (old_cid,)).fetchone()
            if not used_jobs and not used_drafts and old_co and old_co["name"] == "Reading post…":
                c.execute("DELETE FROM companies WHERE id=?", (old_cid,))


JOB_PITCH_SCHEMA = """{
 "subject": "email subject <= 70 chars, names the role, no hype",
 "body": "plain-text application email WITHOUT signature, 130-190 words",
 "linkedin_note": "LinkedIn connection note to the hiring manager, <= 280 characters, no links",
 "matched_requirements": [{"requirement": "from the job description", "evidence": "matching candidate fact"}],
 "gaps": ["requirements the candidate does not clearly meet (do not hide them, do not claim them)"],
 "changes_made": ["what you changed in response to the critic (empty on first draft)"]
}"""

JOB_CRITIC_SCHEMA = """{
 "score": 1,
 "would_shortlist": false,
 "problems": ["specific problems, most important first"],
 "unsupported_claims": ["any claim, number, skill or name not backed by the candidate facts"],
 "must_fix": ["concrete instructions for the next revision"]
}"""


def _job_context(job: dict, res: dict | None) -> str:
    s = (res or {}).get("summary") or {}
    return json.dumps({
        "company": job["company_name"], "role": job["job_title"], "job_link": job["url"],
        "job_description": (job["jd_text"] or "")[:6000],
        "company_site_title": s.get("title"), "company_site_excerpt": (s.get("text_excerpt") or "")[:1500],
    }, ensure_ascii=False, indent=1)


def _pitch(job: dict, res: dict | None, prev: dict | None, critique: dict | None) -> dict:
    task = ("Write the FIRST draft." if prev is None else
            "REVISE the previous draft: fix every must_fix item and remove every unsupported claim.\n"
            f"PREVIOUS DRAFT:\n{json.dumps(prev, ensure_ascii=False)}\nCRITIC:\n{json.dumps(critique, ensure_ascii=False)}")
    prompt = (
        "ROLE: You write a job application email from the candidate to the hiring team for the role below.\n"
        "Rules: name the role; map the 2-3 most important requirements in the job description to REAL candidate facts; "
        "use ONLY numbers, skills and employers that appear in CANDIDATE FACTS; do not claim skills the candidate lacks "
        "(list them under gaps instead); never invent a hiring manager name (greet 'Hi <Company> hiring team' unless a "
        "name appears in the job description); mention the job link once; one clear ask (short call); no buzzword stacks, "
        "max 3 bullets. Also write a LinkedIn connection note (<= 280 chars).\n"
        f"{task}\n\nCANDIDATE FACTS:\n{candidate_facts()}\n\nJOB + COMPANY:\n{_job_context(job, res)}"
    )
    return complete_json(prompt, JOB_PITCH_SCHEMA)


def _critic(job: dict, res: dict | None, draft: dict) -> dict:
    prompt = (
        f"ROLE: You are the busy hiring manager for '{job['job_title']}' at {job['company_name']}. You get 200 applications. "
        "Score 1-10 how likely you are to shortlist this candidate from this email (8+ = shortlist). Call out generic "
        "lines, requirements not addressed, any claim not backed by the candidate facts, and an unclear ask.\n\n"
        f"JOB + COMPANY:\n{_job_context(job, res)}\n\nTRUE CANDIDATE FACTS:\n{candidate_facts()}\n\n"
        f"THE EMAIL:\nSubject: {draft.get('subject')}\n\n{draft.get('body')}"
    )
    return complete_json(prompt, JOB_CRITIC_SCHEMA)


def _heuristic(job: dict) -> dict:
    exp = (CANDIDATE_PROFILE.get("verified_experience") or [{}])[0]
    hl = exp.get("highlights", [])[:3]
    cname = (job.get("company_name") or "").strip()
    known = bool(cname) and not cname.lower().startswith("unknown") and "reading post" not in cname.lower()
    greet = f"Hi {cname} hiring team," if known else "Hi hiring team,"
    body = (f"{greet}\n\nI'm applying for the {job['job_title'] or 'open'} role"
            + (f" ({job['url']})" if job["url"] else "") + f". I'm currently {exp.get('role', '')} at {exp.get('company', '')}:\n"
            + "".join(f"- {h}\n" for h in hl) + "\nI'd welcome a short call to discuss how I can contribute.\n")
    note = f"Hi! I just applied for the {job['job_title']} role at {job['company_name']}. {_headline().capitalize()} at {exp.get('company', '')}; would love to connect."
    subject = f"Application: {job['job_title'] or 'open role'}" + (f" - {cname}" if known else "")
    return {"subject": subject[:70], "body": body,
            "linkedin_note": note[:280], "matched_requirements": [], "gaps": []}


def process_job(job_id: int, rounds: int | None = None) -> None:
    """Research (optional) + pitch/critic debate + grounded draft. Runs in a background thread. Never sends."""
    with db.connect() as c:
        job = dict(c.execute("SELECT * FROM job_posts WHERE id=?", (job_id,)).fetchone())
    cid = job["company_id"]
    recipient = job["recipient"] or None
    max_rounds = DEBATE_ROUNDS if rounds is None else max(1, int(rounds))
    try:
        _set(job_id, "working", "drafting...")
        comp = db.get_company(cid) or {}
        res = None
        if comp.get("website"):
            res = research.research_site(comp["website"])
            with db.connect() as c:
                c.execute("""INSERT OR REPLACE INTO research (company_id, fetched_at, site_ok, site_summary, site_issues, emails, error)
                             VALUES (?,?,?,?,?,?,?)""", (cid, db.now(), int(res["site_ok"]), db.jdump(res["summary"]),
                                                         db.jdump(res["issues"]), db.jdump(res["emails"]), res["error"]))
            if not recipient and res["emails"]:
                recipient = res["emails"][0]
        with db.connect() as c:
            c.execute("DELETE FROM debate_turns WHERE company_id=?", (cid,))

        def turn(rnd: int, who: str, content: dict) -> None:
            with db.connect() as c:
                c.execute("INSERT INTO debate_turns (company_id, round, speaker, content, created_at) VALUES (?,?,?,?,?)",
                          (cid, rnd, who, db.jdump(content), db.now()))

        draft, critique, score, backend = None, None, None, "llm"
        for rnd in range(1, max_rounds + 1):
            try:
                draft = _pitch(job, res, draft, critique)
                turn(rnd, "pitcher", draft)
                critique = _critic(job, res, draft)
                turn(rnd, "critic", critique)
            except LLMError as e:
                log.warning("job %s round %d: %s", job_id, rnd, e)
                break
            try:
                score = int(critique.get("score"))
            except (TypeError, ValueError):
                score = None
            if score is not None and score >= DEBATE_ACCEPT_SCORE and not critique.get("unsupported_claims"):
                break
        if draft is None:
            draft, backend = _heuristic(job), "none"
        corpus_company = {"name": job["company_name"], "one_liner": job["job_title"], "description": job["jd_text"] or "",
                          "tags": "[]", "sources": "[]"}
        flags = grounding_flags(draft.get("body") or "", draft.get("subject") or "", corpus_company, res or {"summary": {}, "issues": []})
        if draft.get("gaps"):
            flags.append("gaps vs. job requirements (not claimed): " + "; ".join(draft["gaps"])[:300])
        body = (draft.get("body") or "").rstrip() + "\n\nBest regards,\n" + signature()
        with db.connect() as c:
            # Replace only this job post's earlier draft; never another post's or a company pitch.
            c.execute("DELETE FROM drafts WHERE job_post_id=? AND status='draft'", (job_id,))
            c.execute("""INSERT INTO drafts (company_id, recipient, subject, body, critic_score, grounding_flags, llm_backend,
                         status, created_at, updated_at, job_post_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                      (cid, recipient, draft.get("subject"), body, score, db.jdump(flags), backend, "draft", db.now(), db.now(),
                       job_id))
            c.execute("UPDATE research SET analysis=? WHERE company_id=?", (db.jdump({
                "product_summary": f"Job application: {job['job_title']}", "best_angle": "; ".join(
                    f"{m.get('requirement')} -> {m.get('evidence')}" for m in draft.get("matched_requirements") or [])[:600],
                "linkedin_note": draft.get("linkedin_note")}), cid))
            if not c.execute("SELECT 1 FROM research WHERE company_id=?", (cid,)).fetchone():
                c.execute("INSERT INTO research (company_id, fetched_at, site_ok, analysis) VALUES (?,?,?,?)",
                          (cid, db.now(), 0, db.jdump({"product_summary": f"Job application: {job['job_title']}",
                                                       "linkedin_note": draft.get("linkedin_note")})))
        db.set_status(cid, "drafted" if recipient else "needs_contact",
                      f"job post #{job_id}" + ("" if recipient else ": add the hiring email in the draft"))
        _set(job_id, "drafted", f"critic {score}/10" if score is not None else "heuristic draft (LLM unavailable)")
    except Exception as e:
        log.error("job %s failed: %s\n%s", job_id, e, traceback.format_exc())
        _set(job_id, "error", f"{type(e).__name__}: {e}"[:300])


def start(job_id: int) -> None:
    threading.Thread(target=process_job, args=(job_id,), daemon=True).start()


# ---------------------------------------------------------------- LinkedIn helper (links + note, no automation)
def linkedin_links(company_name: str) -> dict[str, str]:
    q = quote_plus(company_name)
    return {
        "Founders / CEO": f"https://www.linkedin.com/search/results/people/?keywords={quote_plus(company_name + ' founder')}",
        "Engineering leads": f"https://www.linkedin.com/search/results/people/?keywords={quote_plus(company_name + ' CTO OR engineering')}",
        "Company page": f"https://www.linkedin.com/search/results/companies/?keywords={q}",
        "Open jobs": f"https://www.linkedin.com/jobs/search/?keywords={q}",
    }


def linkedin_note(company: dict, analysis: dict | None) -> str:
    if analysis and analysis.get("linkedin_note"):
        return analysis["linkedin_note"][:280]
    exp = (CANDIDATE_PROFILE.get("verified_experience") or [{}])[0]
    what = re.sub(r"\s+", " ", (company.get("one_liner") or "what you're building")).strip().rstrip(".")
    note = (f"Hi! Came across {company['name']} ({what[:80]}). I'm {_headline()} at {exp.get('company', '')} "
            f"- would love to connect and see if I can help.")
    return note[:280]
