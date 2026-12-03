"""Approval queue logic for pending job applications and outreach email drafts."""
from __future__ import annotations

from urllib.parse import urlparse

from . import db, hunter_db, mailer

_ATS_DISPLAY = {
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "workday": "Workday",
    "smartrecruiters": "SmartRecruiters",
    "recruitee": "Recruitee",
    "teamtailor": "Teamtailor",
}

_JOB_SOURCE_LABELS = {
    "linkedin_search": "LinkedIn job search",
    "linkedin_alerts": "LinkedIn alert email",
    "jobspy:indeed": "Indeed",
    "jobspy:google": "Google Jobs",
    "jobspy:glassdoor": "Glassdoor",
    "wellfound": "Wellfound",
    "remoteok": "RemoteOK",
    "manual": "Added by you",
}

_EMAIL_SOURCE_LABELS = {
    "yc": "Y Combinator directory",
    "producthunt": "Product Hunt",
    "hn_launch": "Launch HN",
    "hn_show": "Show HN",
    "techcrunch": "TechCrunch funding news",
    "legacy_v1": "Old outreach list",
    "linkedin_job": "LinkedIn post/link you gave",
    "job_post": "Job post you pasted",
}


def _as_list(val) -> list:
    if isinstance(val, list):
        return val
    return [str(val)] if val else []


def _as_dict(row) -> dict:
    if row is None:
        return {}
    if isinstance(row, dict):
        return row
    return dict(row)


def _is_linkedin_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def _ats_name(source: str, ats: str | None = None) -> str:
    raw = source.split(":", 1)[1] if ":" in source else (ats or "")
    key = raw.strip().lower()
    if not key:
        return ""
    return _ATS_DISPLAY.get(key, key.title())


def _job_source_label(source: str, ats: str | None = None) -> str:
    src = (source or "").strip()
    if src in _JOB_SOURCE_LABELS:
        return _JOB_SOURCE_LABELS[src]
    if src.startswith("jobspy:"):
        site = src.split(":", 1)[1].strip()
        return site.replace("_", " ").title() if site else "JobSpy"
    if src.startswith("ats:") or src == "ats":
        ats_disp = _ats_name(src, ats)
        return f"Company careers page ({ats_disp})" if ats_disp else "Company careers page"
    return src


def origin_for_job(row_dict) -> dict:
    """Build pure origin/action/state metadata for a pending job application row."""
    d = _as_dict(row_dict)
    source = (d.get("source") or "").strip()
    ats = (d.get("ats") or "").strip()
    apply_type = (d.get("apply_type") or "").strip().lower()
    company = (d.get("company") or "").strip()
    source_label = _job_source_label(source, ats)
    source_url = (d.get("url") or "").strip()

    ats_disp = _ats_name(source, ats)
    if source == "linkedin_search":
        found = "Found by our LinkedIn public job search for your target roles/locations"
    elif source == "linkedin_alerts":
        found = "From a LinkedIn job-alert email in your Gmail"
    elif source.startswith("jobspy:"):
        found = f"Found by JobSpy search on {source_label}"
    elif source == "wellfound":
        found = "Found on Wellfound for your target roles/locations"
    elif source == "remoteok":
        found = "Found on RemoteOK for your target roles"
    elif source.startswith("ats:") or source == "ats":
        if company and ats_disp:
            found = f"Found on {company}'s {ats_disp} careers page"
        elif ats_disp:
            found = f"Found on company's {ats_disp} careers page"
        else:
            found = "Found on company careers page"
    elif source == "manual":
        found = "Job link you added manually"
    else:
        found = f"Found via {source_label}" if source_label else "Found by job discovery"

    done: list[str] = []
    score = d.get("score")
    if score is not None:
        done.append(f"Match score {float(score):g}/10")
    if d.get("has_cv_pdf") or d.get("has_cv_docx") or d.get("cv_pdf") or d.get("cv_docx"):
        done.append("Tailored CV ready")
    if (d.get("cover_letter") or d.get("text") or "").strip():
        done.append("Cover letter written")

    ats_low = ats.lower()
    if apply_type == "easy_apply":
        on_approve = "Executor applies with LinkedIn Easy Apply using the tailored CV (press Start on the executor)"
    elif apply_type == "wellfound" or (source == "wellfound" and apply_type not in ("external", "ats", "easy_apply")):
        on_approve = "Executor applies on Wellfound"
    elif ats_low == "workday":
        on_approve = "Goes to Needs you: Workday needs an account"
    elif apply_type == "ats" and ats_low in ("greenhouse", "lever", "ashby"):
        on_approve = f"Executor fills and submits the {_ATS_DISPLAY.get(ats_low, ats_low.title())} form"
    else:
        on_approve = "AI agent fills the company apply page; unclear questions go to Needs you"

    if d.get("possible_duplicate"):
        state, state_label = "duplicate", "Possible duplicate"
    else:
        state, state_label = "ready", "Ready"

    return {
        "category": "job_apply",
        "source": source,
        "source_label": source_label,
        "source_url": source_url,
        "found": found,
        "done": done,
        "on_approve": on_approve,
        "state": state,
        "state_label": state_label,
    }


def origin_for_email(row_dict, company_sources, job_post, linked_job) -> dict:
    """Build pure origin/action/state metadata for an outreach email draft row."""
    d = _as_dict(row_dict)
    raw_sources = db.jload(company_sources, []) if isinstance(company_sources, str) else (company_sources or [])
    sources_list = [s for s in raw_sources if isinstance(s, dict)] if isinstance(raw_sources, list) else []
    jp = _as_dict(job_post) if job_post else None
    lj = _as_dict(linked_job) if linked_job else None

    kind = (d.get("kind") or "pitch").strip().lower()
    first_src = (sources_list[0].get("source") or "").strip() if sources_list else ""

    if kind == "followup":
        category = "followup"
    elif kind == "job" or jp is not None or first_src in ("linkedin_job", "job_post"):
        category = "job_email"
    else:
        category = "pitch"

    if kind == "job" and lj is not None:
        source = (lj.get("source") or "").strip()
        lj_label = _job_source_label(source, lj.get("ats"))
        source_label = f"{lj_label} (hiring contact)" if lj_label else "Job (hiring contact)"
        source_url = (lj.get("url") or "").strip()
    elif kind == "job":
        source = first_src or "job"
        lbl = _EMAIL_SOURCE_LABELS.get(first_src, first_src) if first_src else ""
        source_label = f"{lbl} (hiring contact)" if lbl else "Job (hiring contact)"
        source_url = (sources_list[0].get("url") or "").strip() if sources_list else ""
    elif category == "job_email":
        matched = next((s for s in sources_list if (s.get("source") or "").strip() in ("linkedin_job", "job_post")), None)
        if matched is not None:
            source = (matched.get("source") or "").strip()
            source_url = (matched.get("url") or (jp.get("url") if jp else "") or "").strip()
        else:
            jp_url = (jp.get("url") or "").strip() if jp else ""
            source = "linkedin_job" if (jp_url and _is_linkedin_url(jp_url)) else "job_post"
            source_url = jp_url
        source_label = _EMAIL_SOURCE_LABELS.get(source, source)
    elif sources_list:
        source = first_src
        source_url = (sources_list[0].get("url") or "").strip()
        source_label = _EMAIL_SOURCE_LABELS.get(source, source)
    elif lj is not None:
        source = (lj.get("source") or "").strip()
        source_url = (lj.get("url") or "").strip()
        source_label = _job_source_label(source, lj.get("ats"))
    else:
        source, source_url, source_label = "", "", ""

    company_name = (d.get("company_name") or d.get("company") or "").strip()
    if category == "followup":
        found = (
            f"Follow-up to an earlier email sent to {company_name}"
            if company_name
            else "Follow-up to an earlier email you sent"
        )
    elif kind == "job":
        job_title = (lj.get("title") if lj else "") or (d.get("subject") or "") or "this job"
        found = f"Hiring contact found for job: {job_title}"
    elif category == "job_email":
        found = "Job post you gave; AI read the post and pulled out the apply email"
    else:
        found = (
            f"Startup listed on {source_label}. No job opening, so this is a cold email offering your skills"
            if source_label
            else "Startup found for outreach. No job opening, so this is a cold email offering your skills"
        )

    done: list[str] = []
    critic_score = d.get("critic_score")
    done.append(f"AI draft written (critic {critic_score}/10)" if critic_score is not None else "AI draft written")
    if (d.get("company_website") or "").strip():
        done.append("Company website researched")
    raw_flags = d.get("grounding_flags") if "grounding_flags" in d else d.get("reasons")
    flags = _as_list(db.jload(raw_flags, [])) if isinstance(raw_flags, str) else _as_list(raw_flags)
    if flags:
        done.append(f"{len(flags)} grounding warning" if len(flags) == 1 else f"{len(flags)} grounding warnings")

    on_approve = (
        "Moves to 'Approved – ready to send'. Nothing is emailed until you press Send there "
        "(CV attached for job emails)."
    )

    send_error = (d.get("send_error") or "").strip()
    status = (d.get("status") or "draft").strip()
    rcpt = (d.get("recipient") or "").strip()
    if send_error.startswith("send state unknown"):
        state, state_label = "send_unknown", "Check Gmail Sent"
    elif status == "send_failed":
        state, state_label = "send_failed", "Send failed"
    elif not rcpt or not mailer._EMAIL.match(rcpt):
        state, state_label = "missing_email", "Needs email address"
    else:
        state, state_label = "ready", "Ready"

    return {
        "category": category,
        "source": source,
        "source_label": source_label,
        "source_url": source_url,
        "found": found,
        "done": done,
        "on_approve": on_approve,
        "state": state,
        "state_label": state_label,
    }


def _build_email_item(r, job_posts_by_cid: dict[int, dict], linked_jobs_by_id: dict[int, dict]) -> dict:
    row = dict(r)
    links: dict[str, str] = {}
    if row.get("company_id"):
        links["company"] = f"/company/{row['company_id']}"
    if row.get("company_website"):
        links["website"] = row["company_website"]
    cid = row.get("company_id")
    jid = row.get("job_id")
    job_post = job_posts_by_cid.get(int(cid)) if cid is not None else None
    linked_job = linked_jobs_by_id.get(int(jid)) if jid is not None else None
    origin = origin_for_email(row, row.get("company_sources"), job_post, linked_job)
    return {
        "type": "email",
        "id": int(row["id"]),
        "title": row.get("subject") or "",
        "company": row.get("company_name") or "",
        "company_id": cid,
        "job_id": int(jid) if jid is not None else None,
        "recipient": row.get("recipient") or "",
        "subject": row.get("subject") or "",
        "body": row.get("body") or "",
        "kind": row.get("kind") or "pitch",
        "critic_score": row.get("critic_score"),
        "score": row.get("critic_score"),
        "reasons": _as_list(db.jload(row.get("grounding_flags"), [])),
        "links": links,
        "text": row.get("body") or "",
        "status": row.get("status") or "draft",
        "send_error": row.get("send_error") or "",
        "approved_at": row.get("approved_at") or "",
        "category": origin["category"],
        "attach_cv": origin["category"] == "job_email",
        "origin": origin,
    }


TYPE_LABELS = {
    "job_apply": "Job application",
    "job_email": "Job email",
    "pitch": "Cold pitch (no opening)",
    "followup": "Follow-up",
}

_HUMAN_CODES = {
    "easy_apply": "LinkedIn Easy Apply",
    "external": "Company website",
    "ats": "ATS form",
    "wellfound": "Wellfound",
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "workday": "Workday",
    "missing_answer": "A question needs your answer",
    "account_required": "Site needs an account",
    "agent_unavailable": "AI agent unavailable",
    "linkedin_external": "LinkedIn job on an external site",
}


def human_code(code) -> str:
    """Readable label for an internal code; unknown codes are returned unchanged."""
    raw = str(code or "").strip()
    return _HUMAN_CODES.get(raw.lower(), raw.replace("_", " ") if raw.islower() and "_" in raw else raw)


def default_tab(p: dict, approved_jobs: int = 0) -> str:
    """First non-empty queue tab, so /queue never opens on an empty list when work exists."""
    if p.get("jobs"):
        return "jobs"
    for key in ("job_emails", "pitches", "followups"):
        if p.get(key):
            return key
    if p.get("approved_emails") or approved_jobs:
        return "approved"
    return "jobs"


def pending() -> dict:
    """Return categorized pending jobs/emails and approved-ready-to-send emails."""
    with db.connect() as c:
        job_rows = c.execute(
            """SELECT j.*, a.id AS app_id, a.cv_pdf, a.cv_docx, a.cover_letter
               FROM jobs j
               LEFT JOIN applications a ON a.job_id = j.id
               WHERE j.status = 'awaiting_approval'
               ORDER BY COALESCE(j.score, 0) DESC, j.id ASC"""
        ).fetchall()
        email_rows = c.execute(
            """SELECT d.*, c.name AS company_name, c.website AS company_website, c.sources AS company_sources
               FROM drafts d
               LEFT JOIN companies c ON c.id = d.company_id
               WHERE d.status IN ('draft', 'send_failed')
               ORDER BY COALESCE(d.critic_score, 0) DESC, d.id ASC"""
        ).fetchall()
        approved_rows = c.execute(
            """SELECT d.*, c.name AS company_name, c.website AS company_website, c.sources AS company_sources
               FROM drafts d
               LEFT JOIN companies c ON c.id = d.company_id
               WHERE d.status = 'approved'
               ORDER BY COALESCE(d.approved_at, d.updated_at) DESC, d.id DESC"""
        ).fetchall()
        approved_jobs_count = int(c.execute("SELECT COUNT(*) FROM jobs WHERE status='approved'").fetchone()[0])

        all_drafts = list(email_rows) + list(approved_rows)
        company_ids = sorted({int(r["company_id"]) for r in all_drafts if r["company_id"] is not None})
        job_ids = sorted({int(r["job_id"]) for r in all_drafts if r["job_id"] is not None})

        job_posts_by_cid: dict[int, dict] = {}
        if company_ids:
            ph = ",".join("?" * len(company_ids))
            for jp in c.execute(
                f"SELECT * FROM job_posts WHERE company_id IN ({ph}) ORDER BY id DESC", company_ids
            ).fetchall():
                cid = int(jp["company_id"])
                if cid not in job_posts_by_cid:
                    job_posts_by_cid[cid] = dict(jp)

        linked_jobs_by_id: dict[int, dict] = {}
        if job_ids:
            ph = ",".join("?" * len(job_ids))
            for lj in c.execute(f"SELECT * FROM jobs WHERE id IN ({ph})", job_ids).fetchall():
                linked_jobs_by_id[int(lj["id"])] = dict(lj)

    jobs_out: list[dict] = []
    for r in job_rows:
        links: dict[str, str] = {}
        if r["url"]:
            links["job"] = r["url"]
        if r["app_id"] and r["cv_pdf"]:
            links["cv_pdf"] = f"/files/{r['app_id']}/cv_pdf"
        if r["app_id"] and r["cv_docx"]:
            links["cv_docx"] = f"/files/{r['app_id']}/cv_docx"
        dup_of = hunter_db.find_duplicate_role_job(
            int(r["id"]),
            r["company"] or "",
            r["title"] or "",
            ("awaiting_approval", "approved", "applying", "applied", "needs_you"),
            location=r["location"] or "",
        )
        item = {
            "type": "job",
            "id": int(r["id"]),
            "source": r["source"] or "",
            "title": r["title"] or "",
            "company": r["company"] or "",
            "location": r["location"] or "",
            "url": r["url"] or "",
            "score": r["score"],
            "reasons": _as_list(db.jload(r["reasons"], [])),
            "links": links,
            "text": r["cover_letter"] or "",
            "cover_letter": r["cover_letter"] or "",
            "application_id": r["app_id"],
            "has_cv_pdf": bool(r["app_id"] and r["cv_pdf"]),
            "has_cv_docx": bool(r["app_id"] and r["cv_docx"]),
            "ats": r["ats"] or "",
            "apply_type": r["apply_type"] or "",
            "possible_duplicate": dup_of is not None,
            "duplicate_of": dup_of,
        }
        item["origin"] = origin_for_job(item)
        jobs_out.append(item)

    emails_out: list[dict] = []
    job_emails: list[dict] = []
    pitches: list[dict] = []
    followups: list[dict] = []
    for r in email_rows:
        item = _build_email_item(r, job_posts_by_cid, linked_jobs_by_id)
        emails_out.append(item)
        cat = item["origin"]["category"]
        if cat == "job_email":
            job_emails.append(item)
        elif cat == "followup":
            followups.append(item)
        else:
            pitches.append(item)

    pitches.sort(key=lambda it: 1 if it["origin"]["state"] == "missing_email" else 0)
    approved_emails = [_build_email_item(r, job_posts_by_cid, linked_jobs_by_id) for r in approved_rows]

    return {
        "jobs": jobs_out,
        "job_emails": job_emails,
        "pitches": pitches,
        "followups": followups,
        "approved_emails": approved_emails,
        "approved_jobs_count": approved_jobs_count,
        "emails": emails_out,
    }


def _decide(
    item_type: str,
    item_id: int,
    decision: str,
    edited_text: str | None = None,
    recipient: str | None = None,
) -> None:
    if decision == "approved" and edited_text is not None and not edited_text.strip():
        raise ValueError("edited text cannot be blank")
    ts = db.now()
    with db.connect() as c:
        if item_type == "job":
            row = c.execute("SELECT status FROM jobs WHERE id=?", (item_id,)).fetchone()
            if row is None or row["status"] != "awaiting_approval":
                raise ValueError(f"job {item_id} is not awaiting approval")
            app_row = c.execute("SELECT id, cover_letter FROM applications WHERE job_id=?", (item_id,)).fetchone()
            if decision == "approved" and app_row is not None and edited_text is None:
                if not (app_row["cover_letter"] or "").strip():
                    raise ValueError("cover letter cannot be blank")
            c.execute("UPDATE jobs SET status=?, updated_at=? WHERE id=?", (decision, ts, item_id))
            if app_row is not None:
                if decision == "approved" and edited_text is not None:
                    c.execute(
                        "UPDATE applications SET cover_letter=?, status=?, updated_at=? WHERE id=?",
                        (edited_text, decision, ts, app_row["id"]),
                    )
                else:
                    c.execute(
                        "UPDATE applications SET status=?, updated_at=? WHERE id=?",
                        (decision, ts, app_row["id"]),
                    )
            elif decision == "approved":
                c.execute(
                    "INSERT INTO applications(job_id, cover_letter, status, created_at, updated_at) VALUES(?,?,?,?,?)",
                    (item_id, edited_text, decision, ts, ts),
                )
        elif item_type == "email":
            row = c.execute(
                "SELECT id, company_id, kind, status, recipient, body, send_error FROM drafts WHERE id=?",
                (item_id,),
            ).fetchone()
            if row is None or row["status"] not in ("draft", "send_failed"):
                raise ValueError(f"email draft {item_id} is not pending")
            if decision == "approved":
                # A crash mid-send may already have delivered it: never re-approve, reject only.
                if (row["send_error"] or "").startswith("send state unknown"):
                    raise ValueError("send state unknown: check Gmail Sent folder; reject this draft instead")
                final_recipient = (row["recipient"] or "").strip()
                if recipient is not None:
                    rcpt = recipient.strip()
                    if not rcpt or not mailer._EMAIL.match(rcpt):
                        raise ValueError("invalid email address")
                    final_recipient = rcpt
                if not final_recipient:
                    raise ValueError("email draft has no recipient")
                final_body = edited_text if edited_text is not None else (row["body"] or "")
                if not final_body.strip():
                    raise ValueError("email body cannot be blank")
                if recipient is not None and edited_text is not None:
                    c.execute(
                        "UPDATE drafts SET recipient=?, body=?, status='approved', approved_at=?, updated_at=? WHERE id=?",
                        (final_recipient, edited_text, ts, ts, item_id),
                    )
                elif recipient is not None:
                    c.execute(
                        "UPDATE drafts SET recipient=?, status='approved', approved_at=?, updated_at=? WHERE id=?",
                        (final_recipient, ts, ts, item_id),
                    )
                elif edited_text is not None:
                    c.execute(
                        "UPDATE drafts SET body=?, status='approved', approved_at=?, updated_at=? WHERE id=?",
                        (edited_text, ts, ts, item_id),
                    )
                else:
                    c.execute(
                        "UPDATE drafts SET status='approved', approved_at=?, updated_at=? WHERE id=?",
                        (ts, ts, item_id),
                    )
            else:
                c.execute("UPDATE drafts SET status='rejected', updated_at=? WHERE id=?", (ts, item_id))
            if row["company_id"] is not None and (row["kind"] or "pitch") == "pitch":
                c.execute(
                    "UPDATE companies SET status=?, updated_at=? WHERE id=? AND status!='do_not_contact'",
                    (decision, ts, row["company_id"]),
                )
        else:
            raise ValueError(f"unknown item_type: {item_type}")

        c.execute(
            "INSERT INTO approvals(item_type, item_id, decision, edited_text, decided_at) VALUES(?,?,?,?,?)",
            (item_type, item_id, decision, edited_text if decision == "approved" else None, ts),
        )


def approve(
    item_type: str,
    item_id: int,
    edited_text: str | None = None,
    recipient: str | None = None,
) -> None:
    """Approve a pending job or email draft. Never sends emails."""
    _decide(item_type, item_id, "approved", edited_text=edited_text, recipient=recipient)


def reject(item_type: str, item_id: int) -> None:
    """Reject a pending job or email draft."""
    _decide(item_type, item_id, "rejected", edited_text=None)


def approve_all(items: list[tuple[str, int]]) -> int:
    """Approve each (item_type, item_id) without edits, skipping non-pending items."""
    count = 0
    for item_type, item_id in items:
        try:
            approve(item_type, item_id)
            count += 1
        except ValueError:
            continue
    return count
