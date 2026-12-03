"""Per-job hub: every way to go after one job.

For any job row (LinkedIn search, alert email, ATS boards, JobSpy) this gathers:
  * saved LinkedIn connections at the company (+ people-search links to find more),
  * recruiter / HR email candidates (from the job text, saved contacts, the company site),
  * existing email drafts for the job,
and can create a cold-email draft (CV attached at send time) for the user to approve.
Nothing here sends anything.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from urllib.parse import urlparse

from . import connections, db, hunter_db, jobs, research

log = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_FULL_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
# Mailboxes that must never get a job application (security@, support@, ...).
_NEVER = re.compile(
    r"^(no-?reply|do-?not-?reply|support|help|sales|privacy|security|abuse|legal|press|media|billing|"
    r"invoices?|accounts?|webmaster|postmaster|admin|marketing|partners?|investors?|ir|dpo|gdpr|compliance)@",
    re.I,
)
_HR = re.compile(r"^(hr|careers?|jobs?|recruit\w*|talent\w*|people|hiring|apply|join\w*|work|humanresources|cv|resumes?)[@._-]", re.I)
# Shared company inboxes: fine for a startup pitch, never for a job application.
_GENERIC = re.compile(
    r"^(info|hello|hi|hey|contact|contactus|team|office|enquir\w*|inquir\w*|mail|general|reception|business|"
    r"connect|ask|questions?|feedback|welcome|studio|hq)@", re.I)
_BAD = re.compile(r"(example\.|sentry|wixpress|\.png|\.jpg|\.svg|\.webp|u003e|@2x)", re.I)

RANK_LABEL = {0: "HR / careers", 1: "Person", 2: "General inbox"}


def is_recruiter_email(email: str) -> bool:
    """True only for an HR/careers inbox or a person's address — the only recipients a job email may go to."""
    return email_rank(email) in (0, 1)


def email_rank(email: str) -> int | None:
    """0 = HR/careers inbox, 1 = a person, 2 = general inbox, None = never use."""
    e = (email or "").strip().lower()
    if not _FULL_EMAIL_RE.match(e) or _BAD.search(e) or _NEVER.match(e):
        return None
    if _HR.match(e):
        return 0
    if _GENERIC.match(e):
        return 2
    return 1


def emails_in_text(text: str) -> list[str]:
    seen: list[str] = []
    for m in EMAIL_RE.findall(text or ""):
        e = m.strip(".").lower()
        if e not in seen and email_rank(e) is not None:
            seen.append(e)
    return seen


def _domain(website: str) -> str:
    w = (website or "").strip()
    if not w:
        return ""
    if "://" not in w:
        w = "https://" + w
    host = (urlparse(w).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def company_contacts(company: str) -> list[dict]:
    """Saved connections working at this company, HR first then most senior."""
    norm = connections.norm_company(company)
    if not norm:
        return []
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM connections WHERE company_norm != ''").fetchall()]
    return connections._sort_contacts([r for r in rows if connections._company_matches(r["company_norm"], norm)])


def connection_counts(companies) -> dict[str, dict]:
    """{company: {"n": total, "hr": hr_count}} for badges; one DB read for the whole page."""
    names = {c for c in companies if c}
    if not names:
        return {}
    try:
        with db.connect() as c:
            rows = c.execute("SELECT company_norm, role_tag FROM connections WHERE company_norm != ''").fetchall()
    except Exception:  # connections table not created yet
        return {}
    out: dict[str, dict] = {}
    for name in names:
        norm = connections.norm_company(name)
        hit = [r for r in rows if norm and connections._company_matches(r["company_norm"], norm)]
        out[name] = {"n": len(hit), "hr": sum(1 for r in hit if r["role_tag"] == "hr")}
    return out


def _company_row(company: str) -> dict | None:
    norm = connections.norm_company(company)
    if not norm:
        return None
    with db.connect() as c:
        for r in c.execute("SELECT * FROM companies ORDER BY id DESC").fetchall():
            if connections._company_matches(connections.norm_company(r["name"]), norm):
                return dict(r)
    return None


def _research_emails(company_id: int) -> list[str]:
    with db.connect() as c:
        row = c.execute("SELECT emails FROM research WHERE company_id=?", (company_id,)).fetchone()
    val = db.jload(row["emails"], []) if row else []
    return [e for e in val if isinstance(e, str)] if isinstance(val, list) else []


def hr_emails(job: dict, website: str = "", scrape: bool = False) -> list[dict]:
    """Ranked recruiter/HR email candidates for a job. Each: {email, rank, label, source}."""
    found: dict[str, dict] = {}

    def add(email: str, source: str) -> None:
        e = (email or "").strip().lower()
        r = email_rank(e)
        if r is None or r == 2 or e in found:  # never offer info@/hello@ for a job application
            return
        found[e] = {"email": e, "rank": r, "label": RANK_LABEL[r], "source": source}

    for e in emails_in_text(job.get("description") or ""):
        add(e, "job post text")
    for p in company_contacts(job.get("company") or ""):
        if p.get("email"):
            add(p["email"], f"saved contact: {p.get('full_name') or ''}".strip())
    comp = _company_row(job.get("company") or "")
    site = (website or job.get("website") or (comp or {}).get("website") or "").strip()
    if comp:
        for e in _research_emails(int(comp["id"])):
            add(e, "company website")
    if scrape and site:
        try:
            res = research.research_site(site)
            for e in res.get("emails") or []:
                add(e, "company website")
        except Exception as e:  # network errors never break the page
            log.warning("scrape %s failed: %s", site, e)
    dom = _domain(site)
    items = list(found.values())
    # Same-domain addresses beat look-alikes; then HR before person before general inbox.
    items.sort(key=lambda x: (x["rank"], 0 if dom and x["email"].endswith("@" + dom) else 1, x["email"]))
    return items


def job_drafts(job_id: int) -> list[dict]:
    with db.connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT id, recipient, subject, status, created_at FROM drafts WHERE job_id=? ORDER BY id DESC", (job_id,)
        ).fetchall()]


def hub(job_id: int) -> dict | None:
    job = hunter_db.get_job(job_id)
    if job is None:
        return None
    company = job.get("company") or ""
    return {
        "job": job,
        "contacts": company_contacts(company),
        "links": connections.search_links(company),
        "emails": hr_emails(job),
        "drafts": job_drafts(job_id),
        "website": (job.get("website") or (_company_row(company) or {}).get("website") or ""),
    }


def job_id_for_url(url: str) -> int | None:
    canon = hunter_db.canonical_url(url) if url else ""
    if not canon:
        return None
    with db.connect() as c:
        row = c.execute("SELECT id FROM jobs WHERE canonical_url=?", (canon,)).fetchone()
    return int(row["id"]) if row else None


def draft_for_job(job_id: int, email: str, website: str = "") -> int | None:
    """Create a cold application email draft for this job to `email`. Returns draft id. Never sends."""
    email = (email or "").strip().lower()
    if not is_recruiter_email(email):
        raise ValueError(f"not a recruiter/HR address (general or blocked inbox): {email!r}")
    job = hunter_db.get_job(job_id)
    if job is None:
        raise ValueError(f"job {job_id} not found")
    site = (website or job.get("website") or "").strip()
    jp = jobs.create_job(job.get("url") or "", job.get("company") or "Unknown", job.get("title") or "",
                         job.get("description") or "", site, email)
    jobs.process_job(jp)
    with db.connect() as c:
        c.execute("UPDATE drafts SET kind='job', job_id=? WHERE job_post_id=?", (job_id, jp))
        row = c.execute("SELECT id FROM drafts WHERE job_post_id=? ORDER BY id DESC LIMIT 1", (jp,)).fetchone()
    return int(row["id"]) if row else None


# ---- bulk: HR emails for the LinkedIn top list --------------------------------------------------

_bulk_lock = threading.Lock()
bulk_state: dict = {"running": False, "done": 0, "total": 0, "drafted": 0, "no_email": [], "skipped": []}


def _top_rows(path: Path) -> list[dict]:
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def _has_pending_job_draft(job_id: int) -> bool:
    with db.connect() as c:
        return c.execute(
            "SELECT 1 FROM drafts WHERE job_id=? AND status IN ('draft','approved','sending','sent') LIMIT 1", (job_id,)
        ).fetchone() is not None


def draft_top_companies(path: Path, limit: int = 20) -> dict:
    """For the top LinkedIn jobs (one per company): find an HR email and draft a cold email for approval."""
    if not _bulk_lock.acquire(blocking=False):
        return bulk_state
    try:
        rows, seen = [], set()
        for r in _top_rows(path):
            key = connections.norm_company(r.get("company"))
            if key and key not in seen:
                seen.add(key)
                rows.append(r)
            if len(rows) >= limit:
                break
        bulk_state.update(running=True, done=0, total=len(rows), drafted=0, no_email=[], skipped=[])
        for r in rows:
            try:
                jid = job_id_for_url(r.get("url") or "")
                job = hunter_db.get_job(jid) if jid else None
                if job is None:
                    bulk_state["skipped"].append(r.get("company") or "?")
                    continue
                if _has_pending_job_draft(jid):
                    bulk_state["skipped"].append(job["company"])
                    continue
                cands = [e for e in hr_emails(job, scrape=True) if e["rank"] <= 1]
                if not cands:
                    bulk_state["no_email"].append(job["company"])
                    continue
                if draft_for_job(jid, cands[0]["email"]):
                    bulk_state["drafted"] += 1
            except Exception as e:
                log.warning("bulk HR draft failed for %s: %s", r.get("company"), e)
                bulk_state["skipped"].append(r.get("company") or "?")
            finally:
                bulk_state["done"] += 1
        return dict(bulk_state)
    finally:
        bulk_state["running"] = False
        _bulk_lock.release()


# ---- one click "Email HR": find website -> find HR email -> tailored CV -> draft ----------------

_SITE_PATHS = ("", "/careers", "/jobs", "/join-us", "/contact", "/contact-us", "/about")
_GUESS_TLDS = (".com", ".ai", ".io", ".co")
auto_state: dict[int, dict] = {}
_auto_lock = threading.Lock()


def site_emails(website: str, max_pages: int = 5) -> list[str]:
    """Emails published on the company's own pages (home, careers, contact...). Never raises."""
    from bs4 import BeautifulSoup
    from . import fetch
    dom = _domain(website)
    if not dom:
        return []
    base = f"https://{dom}"
    out: list[str] = []
    for path in _SITE_PATHS[:max_pages + 2]:
        try:
            r = fetch.get(base + path, retries=0, timeout=12)
        except Exception:
            continue
        if r.status_code >= 400:
            continue
        html = r.text or ""
        try:
            found = research._emails(html, BeautifulSoup(html, "lxml"), dom)
        except Exception:
            found = set()
        for e in sorted(found):
            if e not in out and email_rank(e) is not None:
                out.append(e)
    return out


def _slug_tokens(company: str) -> list[str]:
    return [t for t in connections.norm_company(company).split() if len(t) > 1]


def guess_website(company: str) -> str:
    """Try companyname.com/.ai/.io/.co; accept only if the page mentions the company name."""
    from . import fetch
    toks = _slug_tokens(company)
    if not toks:
        return ""
    slugs = ["".join(toks)] + (["-".join(toks)] if len(toks) > 1 else [])
    for slug in slugs:
        for tld in _GUESS_TLDS:
            url = f"https://{slug}{tld}"
            try:
                r = fetch.get(url, retries=0, timeout=8, max_bytes=300_000)
            except Exception:
                continue
            text = (r.text or "").lower()
            if r.status_code < 400 and all(t in text for t in toks[:2]):
                return url
    return ""


_UA = {"User-Agent": "job-hunter-local/1.0"}


def _name_close(a: str, b: str) -> bool:
    ta, tb = set(_slug_tokens(a)), set(_slug_tokens(b))
    return bool(ta and tb) and len(ta & tb) >= max(1, min(len(ta), len(tb)) - 0)


def lookup_website(company: str) -> str:
    """Free, key-less lookups: Clearbit company autocomplete, then Wikidata 'official website'. '' if none."""
    import requests
    name = (company or "").strip()
    if not name:
        return ""
    try:
        r = requests.get("https://autocomplete.clearbit.com/v1/companies/suggest", params={"query": name},
                         headers=_UA, timeout=10)
        for item in (r.json() if r.ok else [])[:5]:
            if item.get("domain") and _name_close(item.get("name") or "", name):
                return "https://" + item["domain"]
    except Exception as e:
        log.info("clearbit lookup failed for %s: %s", name, e)
    try:
        r = requests.get("https://www.wikidata.org/w/api.php", params={
            "action": "wbsearchentities", "search": name, "language": "en", "format": "json", "limit": 3},
            headers=_UA, timeout=10)
        for hit in (r.json().get("search") or [])[:3]:
            if not _name_close(hit.get("label") or "", name):
                continue
            ent = requests.get("https://www.wikidata.org/w/api.php", params={
                "action": "wbgetclaims", "entity": hit["id"], "property": "P856", "format": "json"},
                headers=_UA, timeout=10).json()
            for claim in (ent.get("claims") or {}).get("P856") or []:
                url = (((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value") or "")
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    return url
    except Exception as e:
        log.info("wikidata lookup failed for %s: %s", name, e)
    return ""


def _web_search_company(job: dict) -> dict:
    """Gemini + Google Search: official website and publicly listed recruiting emails (with source pages)."""
    from . import gemini
    prompt = (
        f"Company: {job.get('company')}\nIt is hiring: {job.get('title')} ({job.get('location') or 'location n/a'}).\n"
        "Find (1) the company's official website, and (2) email addresses the company itself publishes for jobs / "
        "recruiting / HR / careers (or a named recruiter's work email) — only addresses you actually saw on a web page, "
        "with that page's URL. Never invent or guess addresses."
    )
    schema = '{"website": "https://... or empty", "emails": [{"email": "x@domain", "source_url": "https://page-where-seen"}]}'
    try:
        data = gemini.search_json(prompt, schema)
    except Exception as e:
        log.warning("gemini web search failed for %s: %s", job.get("company"), e)
        return {}
    return data if isinstance(data, dict) else {}


def _confirmed_on_page(email: str, url: str) -> bool:
    from . import fetch
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        r = fetch.get(url, retries=0, timeout=12)
    except Exception:
        return False
    return email.lower() in (r.text or "").lower()


def discover(job: dict, progress=lambda msg: None) -> dict:
    """Find website + ranked HR emails for a job. Returns {website, emails, guessed}."""
    company = job.get("company") or ""
    comp = _company_row(company)
    website = (job.get("website") or (comp or {}).get("website") or "").strip()
    web: dict = {}
    if not website:
        progress("Looking up the company website…")
        website = lookup_website(company)
    if not website:
        progress("Searching the web for the company website…")
        web = _web_search_company(job)
        w = str(web.get("website") or "").strip()
        if w.startswith(("http://", "https://")) and "linkedin.com" not in w:
            website = w
    if not website:
        progress("Trying likely company domains…")
        website = guess_website(company)
    if website and job.get("id") and not job.get("website"):
        with db.connect() as c:
            c.execute("UPDATE jobs SET website=? WHERE id=? AND (website IS NULL OR website='')", (website, job["id"]))

    progress("Looking for HR / careers emails…")
    emails = hr_emails(job, website=website)
    seen = {e["email"] for e in emails}
    if website:
        for e in site_emails(website):
            r = email_rank(e)
            if e not in seen and r in (0, 1):
                emails.append({"email": e, "rank": r, "label": RANK_LABEL[r], "source": "company website"})
                seen.add(e)
    if not any(e["rank"] <= 1 for e in emails):
        if not web:
            progress("Searching the web for recruiter emails…")
            web = _web_search_company(job)
        for item in web.get("emails") or []:
            if not isinstance(item, dict):
                continue
            e = str(item.get("email") or "").strip().lower()
            src = str(item.get("source_url") or "")
            r = email_rank(e)
            if r not in (0, 1) or e in seen or not _confirmed_on_page(e, src):
                continue  # only addresses we can see on the cited page
            emails.append({"email": e, "rank": r, "label": RANK_LABEL[r], "source": f"web: {src[:80]}"})
            seen.add(e)
    dom = _domain(website)
    emails.sort(key=lambda x: (x["rank"], 0 if dom and x["email"].endswith("@" + dom) else 1, x["email"]))
    guessed = False
    if not emails and dom:
        emails = [{"email": f"careers@{dom}", "rank": 3, "label": "Guessed (check)", "source": "common pattern"}]
        guessed = True
    return {"website": website, "emails": emails, "guessed": guessed}


def ensure_tailored_cv(job: dict) -> str | None:
    """Tailored CV PDF for this job (reuses an existing one). Returns path or None (falls back to main CV)."""
    from . import hunter, matching, profile as profile_mod, tailor
    with db.connect() as c:
        row = c.execute("SELECT cv_pdf FROM applications WHERE job_id=?", (job["id"],)).fetchone()
    if row and row["cv_pdf"] and Path(row["cv_pdf"]).is_file():
        return row["cv_pdf"]
    try:
        res = tailor.tailor(job, profile_mod.load_profile(), matching.cv_text(), hunter._applications_dir())
    except Exception as e:
        log.warning("tailor failed for job %s: %s", job.get("id"), e)
        return None
    pdf = res.get("cv_pdf")
    hunter_db.upsert_application(job["id"], cv_pdf=pdf, cv_docx=res.get("cv_docx"),
                                 cover_letter=res.get("cover_letter"))
    return pdf if pdf and Path(pdf).is_file() else None


def _flag_draft(draft_id: int, flag: str) -> None:
    with db.connect() as c:
        row = c.execute("SELECT grounding_flags FROM drafts WHERE id=?", (draft_id,)).fetchone()
        flags = db.jload(row["grounding_flags"], []) if row else []
        flags = flags if isinstance(flags, list) else []
        flags.insert(0, flag)
        c.execute("UPDATE drafts SET grounding_flags=? WHERE id=?", (db.jdump(flags), draft_id))


def auto_email(job_id: int) -> dict:
    """Everything behind the one-click 'Email HR' button. Never sends."""
    st = auto_state.setdefault(job_id, {})
    st.update(status="running", step="Starting…", email=None, source=None, draft_id=None, error=None, cv=None)

    def progress(msg: str) -> None:
        st["step"] = msg

    try:
        job = hunter_db.get_job(job_id)
        if job is None:
            raise ValueError("job not found")
        found = discover(job, progress)
        if not found["emails"]:
            st.update(status="no_email", step="No HR email found. Type one on this page or use the LinkedIn recruiter search.")
            return st
        best = found["emails"][0]
        st.update(email=best["email"], source=best["source"])
        progress("Tailoring your CV for this job…")
        st["cv"] = ensure_tailored_cv(job)
        progress(f"Writing the email to {best['email']}…")
        did = draft_for_job(job_id, best["email"], found["website"])
        if did and found["guessed"]:
            _flag_draft(did, f"Recipient {best['email']} is a guessed address (no published email found) — check before sending")
        st.update(status="done", draft_id=did, step="Draft ready in Review queue → Job emails. Approve, then Send now.")
    except Exception as e:
        log.warning("auto email failed for job %s: %s", job_id, e)
        st.update(status="error", error=f"{type(e).__name__}: {e}"[:200], step="Something failed — see the error.")
    return st


def start_auto_email(job_id: int) -> bool:
    """Start auto_email in a thread unless one is already running for this job."""
    with _auto_lock:
        if auto_state.get(job_id, {}).get("status") == "running":
            return False
        auto_state[job_id] = {"status": "running", "step": "Starting…"}
    threading.Thread(target=auto_email, args=(job_id,), daemon=True).start()
    return True
