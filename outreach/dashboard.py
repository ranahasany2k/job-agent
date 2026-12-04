"""Local dashboard (http://127.0.0.1:5057): companies, site issues, analysis, debate, drafts, approve-to-send.
Run:  python -m outreach.dashboard
Bound to 127.0.0.1 only. Every POST needs a per-process CSRF token; sending also needs status=approved
AND typing SEND in the confirm box."""
from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, send_file, url_for

from . import (connections, db, executor, gemini, hunter_db, jobs, linkedin_msgs, linkedin_top, mailer, post_apply,
               profile, queue, settings, setup_cli)
from . import job_hub
from .apply import caps
from .llm import available_backend
from .settings import (CV_PATH, DAILY_SEND_CAP, DASHBOARD_PORT, DATA_DIR, LOG_DIR, ROOT_DIR, SMTP_PASSWORD,
                       SMTP_USER)

app = Flask(__name__, template_folder=str(Path(__file__).parent / "templates"))
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # uploads (screenshots, CSV) are small
app.secret_key = secrets.token_hex(16)
CSRF = secrets.token_urlsafe(24)
_run_lock = threading.Lock()
_run_proc: subprocess.Popen | None = None
_li_fetch_lock = threading.Lock()
_li_fetch_active = False

STATUSES = ["new", "processing", "researched", "drafted", "needs_contact", "approved", "sent", "rejected", "skipped", "error", "do_not_contact"]


def _is_hx() -> bool:
    return request.headers.get("HX-Request") == "true"


@app.before_request
def _csrf():
    # DNS-rebinding guard: only answer requests addressed to this machine by name.
    if request.host.split(":")[0] not in ("127.0.0.1", "localhost"):
        abort(403, "unexpected Host header")
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).hostname not in ("127.0.0.1", "localhost"):
            abort(403, "cross-origin POST refused")
        token = request.form.get("csrf") or request.headers.get("X-CSRF-Token") or ""
        if not secrets.compare_digest(str(token).encode("utf-8"), CSRF.encode("utf-8")):
            # HTMX callers get 400; classic forms keep the original 403.
            abort(400 if _is_hx() else 403, "bad CSRF token (reload the page)")
    _ensure_schema()


def _ensure_schema() -> None:
    with db.connect() as c:
        has_jobs = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
        conn_cols = {r["name"] for r in c.execute("PRAGMA table_info(connections)")}
    if not has_jobs or not {"degree", "source", "added_at"}.issubset(conn_cols):
        hunter_db.init()


NAV = [
    ("today", "/today", "Today", "home"),
    ("queue", "/queue", "Review queue", "inbox"),
    ("needs_you", "/needs_you", "Needs you", "help"),
    ("all_jobs", "/jobs/all", "All jobs", "list"),
    ("linkedin_jobs", "/linkedin/jobs", "LinkedIn Jobs", "search"),
    ("connections", "/connections", "People", "users"),
    ("linkedin", "/linkedin", "LinkedIn messages", "link"),
    ("outreach", "/companies", "Startups (pitch)", "mail"),
    ("jobs", "/jobs", "Add job / post", "briefcase"),
    ("stats", "/stats", "Stats", "chart"),
    ("setup", "/setup", "Setup", "gear"),
    ("guide", "/guide", "Guide", "book"),
]


def _active_nav() -> str:
    path = request.path
    if path.startswith("/partials/"):
        path = urlsplit(request.headers.get("HX-Current-URL", "")).path or "/"
    if path.startswith("/company/"):
        return "outreach"
    for key, href, _label, _icon in sorted(NAV, key=lambda item: len(item[1]), reverse=True):
        if path == href or path.startswith(href + "/"):
            return key
    if path == "/runs":
        return "runs"
    return "queue" if path == "/" else ""


def nav_counts() -> dict:
    with db.connect() as c:
        jobs_n = c.execute("SELECT COUNT(*) FROM jobs WHERE status='awaiting_approval'").fetchone()[0]
        emails_n = c.execute("SELECT COUNT(*) FROM drafts WHERE status IN ('draft','send_failed')").fetchone()[0]
        ny = c.execute("SELECT COUNT(*) FROM needs_you WHERE resolved_at IS NULL").fetchone()[0]
        li = c.execute("SELECT COUNT(*) FROM li_messages WHERE status IN ('draft','approved')").fetchone()[0]
        li += c.execute("SELECT COUNT(*) FROM li_unmatched WHERE resolved=0").fetchone()[0]
    return {"queue": jobs_n + emails_n, "needs_you": ny, "linkedin": li}


app.jinja_env.globals["type_labels"] = queue.TYPE_LABELS


@app.template_filter("human_code")
def human_code_filter(code) -> str:
    return queue.human_code(code)


def strip_stats() -> dict:
    li_today, other_today = caps.applies_today("linkedin"), caps.applies_today("other")
    with db.connect() as c:
        replies = c.execute(
            "SELECT COUNT(*) FROM li_messages WHERE replied_at IS NOT NULL "
            "AND date(replied_at, 'localtime') >= date('now', 'localtime', '-6 days')").fetchone()[0]
        ny = c.execute("SELECT COUNT(*) FROM needs_you WHERE resolved_at IS NULL").fetchone()[0]
        confirmed = c.execute(
            "SELECT COUNT(*) FROM applications WHERE status = 'applied' "
            "AND date(submitted_at, 'localtime') = date('now', 'localtime')").fetchone()[0]
    return {
        "confirmed": confirmed,
        "applied": li_today + other_today,
        "applied_cap": settings.HUNTER_CAP_LINKEDIN + settings.HUNTER_CAP_OTHER,
        "li_today": li_today, "li_cap": settings.HUNTER_CAP_LINKEDIN,
        "other_today": other_today, "other_cap": settings.HUNTER_CAP_OTHER,
        "emails": mailer.sends_today(), "email_cap": DAILY_SEND_CAP,
        "replies": replies, "needs_you": ny,
    }


@app.context_processor
def _ctx():
    return {"csrf": CSRF, "jload": db.jload, "run_active": _run_active(), "nav": NAV,
            "active_nav": _active_nav(), "nav_counts": nav_counts, "strip_stats": strip_stats}


def _conn_count(company: str | None) -> dict:
    """Saved-connection count for a company badge; one DB read per request, cached on g."""
    if not company:
        return {"n": 0, "hr": 0}
    cache = g.setdefault("_conn_counts", {})
    if company not in cache:
        cache.update(job_hub.connection_counts([company]))
    return cache.get(company) or {"n": 0, "hr": 0}


def _job_id_for(url: str | None) -> int | None:
    if not url:
        return None
    cache = g.setdefault("_job_ids", {})
    if url not in cache:
        try:
            cache[url] = job_hub.job_id_for_url(url)
        except Exception:
            cache[url] = None
    return cache[url]


app.jinja_env.globals["conn_count"] = _conn_count
app.jinja_env.globals["job_id_for"] = _job_id_for
app.jinja_env.globals["csrf_value"] = CSRF
app.jinja_env.globals["li_links"] = connections.search_links


@app.template_filter("safe_url")
def safe_url(url: str | None) -> str:
    """Allow only http/https URLs with a host; return '' for javascript:/data:/invalid."""
    s = (url or "").strip()
    if not s:
        return ""
    try:
        parsed = urlsplit(s)
    except ValueError:
        return ""
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return s
    return ""


_RETRYABLE_NEEDS_YOU_REASONS = frozenset({"missing_answer", "login", "captcha", "account_required"})


def _is_retryable_needs_you(reason: str | None) -> bool:
    return (reason or "").strip() in _RETRYABLE_NEEDS_YOU_REASONS


def _run_active() -> bool:
    return _run_proc is not None and _run_proc.poll() is None


_VALID_QUEUE_TABS = ("jobs", "job_emails", "pitches", "followups", "approved")


def _queue_context() -> dict:
    with db.connect() as c:
        mailer.sweep_stale_sending(c)
        ny_count = c.execute("SELECT COUNT(*) FROM needs_you WHERE resolved_at IS NULL").fetchone()[0]
    pending = queue.pending()
    ready = executor.ready_summary()
    raw_tab = request.values.get("tab") or ""
    if raw_tab == "emails":
        raw_tab = "pitches"
    if raw_tab not in _VALID_QUEUE_TABS:
        raw_tab = queue.default_tab(pending, ready["count"])
    active_tab = raw_tab
    return {
        "q": pending,
        "ready": ready,
        "exec_state": executor.state(),
        "needs_you_count": ny_count,
        "sent_today": mailer.sends_today(),
        "cap": DAILY_SEND_CAP,
        "active_tab": active_tab,
    }


def _queue_partial(notice: str = "", error: bool = False):
    return render_template("_queue_items.html", notice=notice, notice_error=error, **_queue_context())


@app.get("/")
def root():
    return redirect(url_for("today_page"))


def _today_context() -> dict:
    p = queue.pending()
    ready = executor.ready_summary()
    with db.connect() as c:
        ny = c.execute("SELECT COUNT(*) FROM needs_you WHERE resolved_at IS NULL").fetchone()[0]
        li_draft = c.execute("SELECT COUNT(*) FROM li_messages WHERE status='draft'").fetchone()[0]
        li_ready = c.execute("SELECT COUNT(*) FROM li_messages WHERE status='approved'").fetchone()[0]
        replies = c.execute(
            "SELECT COUNT(*) FROM li_messages WHERE replied_at IS NOT NULL "
            "AND date(replied_at, 'localtime') >= date('now', 'localtime', '-6 days')").fetchone()[0]
    pitches = p.get("pitches") or []
    no_email = sum(1 for it in pitches if (it.get("origin") or {}).get("state") == "missing_email")
    todo = [
        {"label": "Needs you", "n": ny, "href": url_for("needs_you_page"), "urgent": True,
         "hint": "Questions or checks only you can answer"},
        {"label": "Emails ready to send", "n": len(p.get("approved_emails") or []), "urgent": True,
         "href": url_for("queue_page", tab="approved"), "hint": "Approved — press Send now to email them"},
        {"label": "Job applications to review", "n": len(p.get("jobs") or []),
         "href": url_for("queue_page", tab="jobs"), "hint": "Approve and the executor applies"},
        {"label": "Job emails to review", "n": len(p.get("job_emails") or []),
         "href": url_for("queue_page", tab="job_emails"), "hint": "From LinkedIn posts / job links you gave"},
        {"label": "Cold pitches to review", "n": len(pitches),
         "href": url_for("queue_page", tab="pitches"),
         "hint": f"Startups, no job opening{f' · {no_email} need an email address' if no_email else ''}"},
        {"label": "Follow-ups to review", "n": len(p.get("followups") or []),
         "href": url_for("queue_page", tab="followups"), "hint": "Second emails after no reply"},
        {"label": "LinkedIn messages to send", "n": li_ready + li_draft, "href": url_for("linkedin_page"),
         "hint": f"{li_ready} approved · {li_draft} drafts — you send them on LinkedIn"},
        {"label": "LinkedIn replies (7 days)", "n": replies, "href": url_for("linkedin_page"), "hint": "People who answered"},
    ]
    top_jobs = []
    try:
        import json as _json
        top_path = Path(linkedin_top.OUTPUT_PATH)
        if top_path.is_file():
            top_jobs = (_json.loads(top_path.read_text(encoding="utf-8")) or [])[:5]
    except Exception:
        top_jobs = []
    return {"todo": todo, "ready": ready, "exec_state": executor.state(), "top_jobs": top_jobs}


@app.get("/today")
def today_page():
    return render_template("today.html", **_today_context())


@app.get("/queue")
def queue_page():
    return render_template("queue.html", **_queue_context())


@app.post("/queue/<item_type>/<int:item_id>/approve")
def queue_approve(item_type: str, item_id: int):
    edited_text: str | None = None
    if "edited_text" in request.form:
        submitted = request.form.get("edited_text", "")
        if "original_text" in request.form:
            original = request.form.get("original_text", "")
            if submitted.replace("\r\n", "\n") != original.replace("\r\n", "\n"):
                edited_text = submitted.replace("\r\n", "\n")
        else:
            edited_text = submitted
    recipient: str | None = None
    if item_type == "email":
        raw_rcpt = (request.form.get("recipient") or "").strip()
        recipient = raw_rcpt or None
    try:
        queue.approve(item_type, item_id, edited_text=edited_text, recipient=recipient)
    except ValueError as e:
        if _is_hx():
            return _queue_partial(str(e), error=True)
        flash(str(e), "error")
        return render_template("queue.html", **_queue_context()), 400
    if _is_hx():
        return _queue_partial("Approved.")
    flash("Approved.")
    return redirect(url_for("queue_page", tab=request.form.get("tab") or None))


@app.post("/queue/<item_type>/<int:item_id>/reject")
def queue_reject(item_type: str, item_id: int):
    try:
        queue.reject(item_type, item_id)
    except ValueError as e:
        if _is_hx():
            return _queue_partial(str(e), error=True)
        flash(str(e), "error")
        return render_template("queue.html", **_queue_context()), 400
    if _is_hx():
        return _queue_partial("Rejected.")
    flash("Rejected.")
    return redirect(url_for("queue_page", tab=request.form.get("tab") or None))


@app.post("/queue/email/<int:did>/send")
def queue_email_send(did: int):
    with db.connect() as c:
        row = c.execute("SELECT status FROM drafts WHERE id=?", (did,)).fetchone()
    if row is None or row["status"] != "approved":
        msg = "Draft is not approved for sending." if row is not None else "Draft not found."
        if _is_hx():
            return _queue_partial(msg, error=True)
        flash(msg, "error")
        return render_template("queue.html", **_queue_context()), 400
    try:
        to = mailer.send_draft(did, attach_cv=request.form.get("attach_cv") == "1")
    except mailer.SendBlocked as e:
        msg = f"Not sent: {e}"
        if _is_hx():
            return _queue_partial(msg, error=True)
        flash(msg, "error")
        return redirect(url_for("queue_page", tab=request.form.get("tab") or "approved"))
    except Exception as e:
        msg = f"Send failed: {type(e).__name__}: {e}"
        if _is_hx():
            return _queue_partial(msg, error=True)
        flash(msg, "error")
        return redirect(url_for("queue_page", tab=request.form.get("tab") or "approved"))
    if _is_hx():
        return _queue_partial(f"Sent to {to}.")
    flash(f"Sent to {to}.")
    return redirect(url_for("queue_page", tab=request.form.get("tab") or "approved"))


@app.post("/queue/job/<int:jid>/unapprove")
def queue_job_unapprove(jid: int):
    """Move an approved (not yet started) job back to the approval queue."""
    with db.connect() as c:
        cur = c.execute(
            "UPDATE jobs SET status='awaiting_approval', updated_at=? WHERE id=? AND status='approved'",
            (db.now(), jid),
        )
        if cur.rowcount == 1:
            c.execute(
                "UPDATE applications SET status='awaiting_approval', updated_at=? WHERE job_id=? AND status='approved'",
                (db.now(), jid),
            )
    msg = "Moved back to the queue." if cur.rowcount == 1 else "Job is not approved (it may already be running)."
    if _is_hx():
        return _queue_partial(msg, error=cur.rowcount != 1)
    flash(msg, "success" if cur.rowcount == 1 else "error")
    return redirect(url_for("queue_page", tab="approved"))


@app.post("/queue/email/<int:did>/unapprove")
def queue_email_unapprove(did: int):
    with db.connect() as c:
        row = c.execute("SELECT company_id FROM drafts WHERE id=?", (did,)).fetchone()
        if row is None:
            abort(404)
        cur = c.execute(
            "UPDATE drafts SET status='draft', updated_at=? WHERE id=? AND status='approved'",
            (db.now(), did),
        )
    if cur.rowcount == 1 and row["company_id"] is not None:
        db.set_status(row["company_id"], "drafted")
    if _is_hx():
        return _queue_partial("Moved back to draft.")
    flash("Moved back to draft.")
    return redirect(url_for("queue_page", tab=request.form.get("tab") or "approved"))


@app.post("/queue/approve_all")
def queue_approve_all():
    parsed: list[tuple[str, int]] = []
    for raw in request.form.getlist("items"):
        if ":" not in raw:
            continue
        kind, sid = raw.split(":", 1)
        if kind not in ("job", "email") or not sid.isdigit():
            continue
        parsed.append((kind, int(sid)))
    count = queue.approve_all(parsed)
    if _is_hx():
        return _queue_partial(f"Approved {count} item(s).")
    flash(f"Approved {count} item(s).")
    return redirect(url_for("queue_page", tab=request.form.get("tab") or None))


@app.post("/executor/start")
def executor_start():
    dry_run = request.form.get("dry_run") in ("1", "true", "on")
    executor.start(dry_run=dry_run)
    if _is_hx():
        return _executor_partial()
    flash("Executor started (dry-run)." if dry_run else "Executor started.")
    return redirect(url_for("queue_page"))


@app.post("/executor/pause")
def executor_pause():
    executor.pause()
    if _is_hx():
        return _executor_partial()
    flash("Executor paused.")
    return redirect(url_for("queue_page"))


@app.post("/executor/stop")
def executor_stop():
    executor.stop()
    if _is_hx():
        return _executor_partial()
    flash("Executor stopped.")
    return redirect(url_for("queue_page"))


def _li_back():
    ref = request.referrer
    if ref and urlsplit(ref).netloc == request.host:
        return redirect(ref)
    return redirect(url_for("queue_page"))


@app.get("/li/<int:mid>/open")
def li_open(mid: int):
    """JSON only: the page's JS opens the URL in a new tab and copies the body. Server never opens a browser."""
    m = linkedin_msgs.get_message(mid)
    if m is None:
        abort(404)
    u = urlsplit(m["profile_url"] or "")
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not (host == "linkedin.com" or host.endswith(".linkedin.com")):
        abort(400, "unsafe profile url")
    if m["status"] != "approved":
        abort(409, "message is not approved")
    return jsonify({"url": m["profile_url"], "body": m["body"]})


@app.post("/li/<int:mid>/<action>")
def li_action(mid: int, action: str):
    if action not in ("approve", "reject", "save", "sent"):
        abort(404)
    try:
        if action == "approve":
            linkedin_msgs.set_status(mid, "approved")
        elif action == "reject":
            linkedin_msgs.set_status(mid, "rejected")
        elif action == "save":
            linkedin_msgs.save_body(mid, request.form.get("body", "").replace("\r\n", "\n"))
        else:
            linkedin_msgs.mark_sent(mid)
    except ValueError as e:
        flash(str(e), "error")
    return _li_back()


@app.post("/li/unmatched/<int:uid>/resolve")
def li_unmatched_resolve(uid: int):
    linkedin_msgs.resolve_unmatched(uid)
    return _li_back()


@app.get("/needs_you")
def needs_you_page():
    with db.connect() as c:
        rows = [
            dict(r)
            for r in c.execute(
                """SELECT n.*, j.company, j.title, j.url, j.status AS job_status
                   FROM needs_you n
                   LEFT JOIN jobs j ON j.id = n.job_id
                   WHERE n.resolved_at IS NULL
                   ORDER BY n.id ASC"""
            ).fetchall()
        ]
    for r in rows:
        opts = db.jload(r.get("options"), [])
        r["options_list"] = opts if isinstance(opts, list) else []
        r["retryable"] = _is_retryable_needs_you(r.get("reason"))
    return render_template("needs_you.html", items=rows)


@app.post("/needs_you/<int:nid>/answer")
@app.post("/needs_you/<int:nid>/resolve")
def needs_you_answer(nid: int):
    action = (request.form.get("action") or "").strip()
    answer = (request.form.get("answer") or "").strip()
    with db.connect() as c:
        row = c.execute(
            "SELECT * FROM needs_you WHERE id=? AND resolved_at IS NULL",
            (nid,),
        ).fetchone()
        if row is None:
            exists = c.execute("SELECT 1 FROM needs_you WHERE id=?", (nid,)).fetchone()
            if exists is None:
                abort(404)
            abort(400, "This item is already resolved.")

        retryable = _is_retryable_needs_you(row["reason"])
        ts = db.now()

        if action in ("mark_applied", "skip"):
            cur = c.execute(
                "UPDATE needs_you SET resolved_at=? WHERE id=? AND resolved_at IS NULL",
                (ts, nid),
            )
            if cur.rowcount != 1:
                abort(400, "This item is already resolved.")
            jid = row["job_id"]
            if jid is not None:
                c.execute(
                    "UPDATE needs_you SET resolved_at=? WHERE job_id=? AND resolved_at IS NULL",
                    (ts, jid),
                )
                if action == "mark_applied":
                    c.execute(
                        "UPDATE jobs SET status='applied', status_note=?, updated_at=? WHERE id=?",
                        ("marked applied manually", ts, jid),
                    )
                    app_row = c.execute(
                        "SELECT id FROM applications WHERE job_id=?",
                        (jid,),
                    ).fetchone()
                    if app_row is not None:
                        c.execute(
                            "UPDATE applications SET status='applied', error=NULL, "
                            "submitted_at=COALESCE(submitted_at, ?), updated_at=? WHERE id=?",
                            (ts, ts, app_row["id"]),
                        )
                    else:
                        c.execute(
                            "INSERT INTO applications(job_id, status, submitted_at, created_at, updated_at) "
                            "VALUES(?,?,?,?,?)",
                            (jid, "applied", ts, ts, ts),
                        )
                else:
                    c.execute(
                        "UPDATE jobs SET status='skipped', status_note=?, updated_at=? WHERE id=?",
                        ("skipped manually", ts, jid),
                    )
                    app_row = c.execute("SELECT id FROM applications WHERE job_id=?", (jid,)).fetchone()
                    if app_row is not None:
                        c.execute(
                            "UPDATE applications SET status='skipped', updated_at=? WHERE id=?",
                            (ts, app_row["id"]),
                        )
            flash("Marked applied." if action == "mark_applied" else "Skipped.")
            return redirect(url_for("needs_you_page"))

        if action:
            abort(400, "Unknown action.")
        if not retryable:
            abort(400, "This item cannot be requeued; mark it applied or skip it.")
        if not answer:
            abort(400, "Answer is required.")

        cur = c.execute(
            "UPDATE needs_you SET resolved_at=? WHERE id=? AND resolved_at IS NULL",
            (ts, nid),
        )
        if cur.rowcount != 1:
            abort(400, "This item is already resolved.")

        requeued = False
        if row["job_id"] is not None:
            rem = c.execute(
                "SELECT COUNT(*) FROM needs_you WHERE job_id=? AND resolved_at IS NULL",
                (row["job_id"],),
            ).fetchone()[0]
            if rem == 0:
                all_reasons = [
                    r["reason"]
                    for r in c.execute(
                        "SELECT reason FROM needs_you WHERE job_id=?",
                        (row["job_id"],),
                    ).fetchall()
                ]
                if all(_is_retryable_needs_you(rsn) for rsn in all_reasons):
                    job = c.execute("SELECT status FROM jobs WHERE id=?", (row["job_id"],)).fetchone()
                    if job and job["status"] == "needs_you":
                        c.execute(
                            "UPDATE jobs SET status='approved', status_note=?, updated_at=? WHERE id=?",
                            ("needs_you resolved", ts, row["job_id"]),
                        )
                        requeued = True

    if row["question"] and row["question"].strip():
        profile.save_answer(row["question"], answer)
    flash("Answer saved." + (" Job re-queued." if requeued else ""))
    return redirect(url_for("needs_you_page"))


@app.get("/files/<int:app_id>/<which>")
def serve_file(app_id: int, which: str):
    if which not in ("cv_pdf", "cv_docx"):
        abort(404)
    with db.connect() as c:
        row = c.execute("SELECT cv_pdf, cv_docx FROM applications WHERE id=?", (app_id,)).fetchone()
    if row is None or not row[which]:
        abort(404)
    p = Path(str(row[which]))
    if not p.is_absolute() and not p.is_file():
        p = ROOT_DIR / p
    if not p.is_file():
        abort(404)
    rp = p.resolve()
    allowed = [Path(DATA_DIR).resolve(), (ROOT_DIR / "output").resolve()]
    if not any(rp.is_relative_to(a) for a in allowed):  # only files this app generated
        abort(404)
    return send_file(rp)


@app.get("/companies")
def index():
    status = request.args.get("status", "")
    source = request.args.get("source", "")
    q = request.args.get("q", "").strip()
    sql = """SELECT c.*, d.id AS draft_id, d.status AS draft_status, d.critic_score, d.grounding_flags, d.recipient,
             r.site_issues FROM companies c
             LEFT JOIN drafts d ON d.id = (SELECT MAX(id) FROM drafts WHERE company_id=c.id)
             LEFT JOIN research r ON r.company_id=c.id WHERE 1=1"""
    args: list = []
    if status:
        sql += " AND c.status=?"
        args.append(status)
    if source:
        sql += " AND c.sources LIKE ?"
        args.append(f'%"source": "{source}"%')
    if q:
        sql += " AND (c.name LIKE ? OR c.one_liner LIKE ? OR c.key LIKE ?)"
        args += [f"%{q}%"] * 3
    order = {"new": "c.fit_score DESC"}.get(status, "CASE c.status WHEN 'drafted' THEN 0 WHEN 'needs_contact' THEN 1 "
                                                    "WHEN 'approved' THEN 2 ELSE 3 END, c.updated_at DESC, c.fit_score DESC")
    sql += f" ORDER BY {order} LIMIT 300"
    with db.connect() as c:
        mailer.sweep_stale_sending(c)
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
        counts = dict(c.execute("SELECT status, COUNT(*) FROM companies GROUP BY status").fetchall())
        total = c.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
        src_counts: dict[str, int] = {}
        for (s,) in c.execute("SELECT sources FROM companies").fetchall():
            for x in db.jload(s, []):
                src_counts[x["source"]] = src_counts.get(x["source"], 0) + 1
        last_run = c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    return render_template("index.html", rows=rows, counts=counts, total=total, src_counts=src_counts,
                           statuses=STATUSES, status=status, source=source, q=q,
                           last_run=dict(last_run) if last_run else None, sent_today=mailer.sends_today(),
                           cap=DAILY_SEND_CAP)


@app.get("/company/<int:cid>")
def company(cid: int):
    with db.connect() as c:
        mailer.sweep_stale_sending(c)
        comp = c.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
        if comp is None:
            abort(404)
        res = c.execute("SELECT * FROM research WHERE company_id=?", (cid,)).fetchone()
        turns = [dict(t) for t in c.execute("SELECT * FROM debate_turns WHERE company_id=? ORDER BY id", (cid,))]
        drafts = [dict(d) for d in c.execute("SELECT * FROM drafts WHERE company_id=? ORDER BY id DESC", (cid,))]
        job = c.execute("SELECT * FROM job_posts WHERE company_id=? ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
    analysis = db.jload(res["analysis"], {}) if res else {}
    return render_template("company.html", c=dict(comp), r=dict(res) if res else None, turns=turns, drafts=drafts,
                           li_links=jobs.linkedin_links(comp["name"]), li_note=jobs.linkedin_note(dict(comp), analysis),
                           job=dict(job) if job else None,
                           smtp_ready=bool(SMTP_USER and SMTP_PASSWORD), sent_today=mailer.sends_today(), cap=DAILY_SEND_CAP)


def _draft_company(did: int) -> int:
    with db.connect() as c:
        row = c.execute("SELECT company_id FROM drafts WHERE id=?", (did,)).fetchone()
    if row is None:
        abort(404)
    return row["company_id"]


@app.post("/draft/<int:did>/save")
def draft_save(did: int):
    cid = _draft_company(did)
    with db.connect() as c:
        c.execute("""UPDATE drafts SET recipient=?, subject=?, body=?, updated_at=?,
                     status=CASE WHEN status='approved' THEN 'draft' ELSE status END WHERE id=? AND status NOT IN ('sent','sending')""",
                  (request.form.get("recipient", "").strip() or None, request.form.get("subject", "").strip(),
                   request.form.get("body", ""), db.now(), did))
    comp = db.get_company(cid)
    if comp and comp["status"] in ("needs_contact", "approved") and request.form.get("recipient", "").strip():
        db.set_status(cid, "drafted")
    flash("Draft saved (approval reset if it was approved — re-approve after edits).")
    return redirect(url_for("company", cid=cid))


@app.post("/draft/<int:did>/<action>")
def draft_action(did: int, action: str):
    cid = _draft_company(did)
    if action == "approve":
        with db.connect() as c:
            d = c.execute("SELECT recipient, body, status FROM drafts WHERE id=?", (did,)).fetchone()
            if not (d["recipient"] or "").strip():
                flash("Add a recipient email before approving.", "error")
                return redirect(url_for("company", cid=cid))
            if not (d["body"] or "").strip():
                flash("Email body cannot be blank.", "error")
                return redirect(url_for("company", cid=cid))
            c.execute("UPDATE drafts SET status='approved', approved_at=?, updated_at=? WHERE id=? AND status IN ('draft','send_failed')",
                      (db.now(), db.now(), did))
        db.set_status(cid, "approved")
        flash("Approved. Nothing is sent until you press Send and type SEND.")
    elif action == "reject":
        with db.connect() as c:
            c.execute("UPDATE drafts SET status='rejected', updated_at=? WHERE id=? AND status NOT IN ('sent','sending')", (db.now(), did))
        db.set_status(cid, "rejected")
        flash("Rejected.")
    elif action == "unapprove":
        with db.connect() as c:
            c.execute("UPDATE drafts SET status='draft', updated_at=? WHERE id=? AND status='approved'", (db.now(), did))
        db.set_status(cid, "drafted")
    elif action == "send":
        if request.form.get("confirm", "").strip() != "SEND":
            flash("Type SEND exactly to confirm sending.", "error")
            return redirect(url_for("company", cid=cid))
        try:
            to = mailer.send_draft(did, attach_cv=request.form.get("attach_cv") == "1")
            flash(f"Sent to {to}.")
        except mailer.SendBlocked as e:
            flash(f"Not sent: {e}", "error")
        except Exception as e:  # SMTP / network
            flash(f"Send failed: {type(e).__name__}: {e}", "error")
    else:
        abort(400)
    return redirect(url_for("company", cid=cid))


@app.post("/company/<int:cid>/update")
def company_update(cid: int):
    comp = db.get_company(cid) or abort(404)
    action = request.form.get("action")
    if action == "website":
        site = request.form.get("website", "").strip()
        key = db.company_key(comp["name"], site)
        with db.connect() as c:
            clash = c.execute("SELECT id FROM companies WHERE key=? AND id!=?", (key, cid)).fetchone()
            if clash:
                flash("Another company already has that domain.", "error")
                return redirect(url_for("company", cid=cid))
            c.execute("UPDATE companies SET website=?, key=?, status='new', updated_at=? WHERE id=?", (site, key, db.now(), cid))
        flash("Website set; company will be researched on the next run.")
    elif action == "do_not_contact":
        db.set_status(cid, "do_not_contact", "set manually in dashboard")
    elif action == "requeue":
        db.set_status(cid, "new", "re-queued manually")
        flash("Re-queued for research on the next run.")
    return redirect(url_for("company", cid=cid))


@app.post("/run")
def run_pipeline():
    global _run_proc
    with _run_lock:
        if _run_active():
            flash("A run is already in progress.", "error")
            return redirect(url_for("index"))
        max_new = max(1, min(30, int(request.form.get("max_new", "6") or 6)))
        logf = open(LOG_DIR / "dashboard_run.log", "w", encoding="utf-8")
        _run_proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-m", "outreach.pipeline", "run", "--max-new", str(max_new)],
            cwd=str(ROOT_DIR), stdout=logf, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    flash(f"Pipeline started (drafts only, up to {max_new} new companies). Refresh in a few minutes.")
    return redirect(url_for("index"))


@app.get("/runs")
def runs():
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 30")]
    return render_template("runs.html", runs=rows)


# ---------------------------------------------------------------- job posts (LinkedIn link + JD -> draft)
_ALL_JOBS_PAGE = 50


@app.get("/jobs/all")
def all_jobs_page():
    """Every job from every source with the same action strip (apply yourself / email HR / connections)."""
    src = (request.args.get("source") or "").strip()
    status = (request.args.get("status") or "").strip()
    q = (request.args.get("q") or "").strip()
    try:
        page = max(1, int(request.args.get("page") or 1))
    except ValueError:
        page = 1
    where, args = [], []
    if src:
        where.append("source = ?")
        args.append(src)
    if status:
        where.append("status = ?")
        args.append(status)
    if q:
        where.append("(company LIKE ? OR title LIKE ?)")
        args += [f"%{q}%", f"%{q}%"]
    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    with db.connect() as c:
        total = c.execute(f"SELECT COUNT(*) FROM jobs{sql_where}", args).fetchone()[0]
        rows = [dict(r) for r in c.execute(
            f"SELECT id, source, url, company, title, location, score, status, apply_type, ats, first_seen FROM jobs"
            f"{sql_where} ORDER BY COALESCE(score, -1) DESC, id DESC LIMIT ? OFFSET ?",
            (*args, _ALL_JOBS_PAGE, (page - 1) * _ALL_JOBS_PAGE)).fetchall()]
        sources = [r[0] for r in c.execute("SELECT DISTINCT source FROM jobs WHERE source IS NOT NULL ORDER BY source")]
        statuses = [r[0] for r in c.execute("SELECT DISTINCT status FROM jobs ORDER BY status")]
    for r in rows:
        r["source_label"] = queue._job_source_label(r.get("source") or "", r.get("ats"))
    return render_template("all_jobs.html", rows=rows, total=total, page=page, pages=max(1, -(-total // _ALL_JOBS_PAGE)),
                           sources=[(s_, queue._job_source_label(s_)) for s_ in sources], statuses=statuses,
                           f_source=src, f_status=status, q=q)


@app.get("/jobs")
def jobs_page():
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM job_posts ORDER BY id DESC LIMIT 100")]
    return render_template("jobs.html", jobs=rows)


@app.post("/jobs/new")
def jobs_new():
    f = request.form
    company_name, title = f.get("company_name", "").strip(), f.get("job_title", "").strip()
    jd, url = f.get("jd_text", "").strip(), f.get("url", "").strip()
    if not company_name or not title:
        flash("Company name and job title are required.", "error")
        return redirect(url_for("jobs_page"))
    if not jd and (not url or jobs.is_linkedin(url)):
        flash("LinkedIn does not allow automated reading. Open the job, copy the description and paste it in the box.", "error")
        return redirect(url_for("jobs_page"))
    jid = jobs.create_job(url, company_name, title, jd, f.get("website", ""), f.get("recipient", ""))
    jobs.start(jid)
    flash(f"Job #{jid} queued: drafting takes about 1 minute. This page refreshes on its own.")
    return redirect(url_for("jobs_page"))


@app.post("/jobs/from_post")
def jobs_from_post():
    url = (request.form.get("url") or "").strip()
    text = (request.form.get("text") or request.form.get("post_text") or "").strip()
    raw_files = request.files.getlist("images") or request.files.getlist("image")
    files = [f for f in raw_files if f and (f.filename or "").strip()]

    if len(files) > gemini.MAX_IMAGES:
        flash(f"Upload at most {gemini.MAX_IMAGES} images.", "error")
        return redirect(url_for("jobs_page"))

    images: list[bytes] = []
    for f in files:
        data = f.read()
        if len(data) > gemini.MAX_IMAGE_BYTES:
            flash("Each image must be 5 MB or smaller.", "error")
            return redirect(url_for("jobs_page"))
        if gemini.detect_image_mime(data) is None:
            flash("Only PNG, JPEG, or WebP images are supported.", "error")
            return redirect(url_for("jobs_page"))
        images.append(data)

    if not url and not text and not images:
        flash("Provide a LinkedIn post URL, paste the post text, or upload an image.", "error")
        return redirect(url_for("jobs_page"))

    jid = jobs.create_job(url, "Reading post…", "Reading post…", "(reading post)", "", "")
    post_apply.start_from_post(jid, url=url, text=text, images=images)
    flash("Reading post… draft will appear in Queue for approval (CV attached on send).")
    return redirect(url_for("jobs_page"))


@app.post("/jobs/<int:jid>/retry")
def jobs_retry(jid: int):
    jobs.start(jid)
    flash(f"Re-drafting job #{jid}.")
    return redirect(url_for("jobs_page"))


# ---------------------------------------------------------------- guide (what is done / what is pending)
def _schedule_info(name: str = "JobHunterNightly") -> dict:
    try:
        out = subprocess.run(["schtasks", "/Query", "/TN", name, "/FO", "LIST"], capture_output=True,
                             text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        out = ""
    info = {"registered": name in out}
    for line in out.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            info[k.strip()] = v.strip()
    return info


def _render_guide_md() -> tuple[str, bool]:
    """GUIDE.md is a local, repo-owned file: the only content rendered with |safe. Returns (content, is_html)."""
    path = Path(ROOT_DIR) / "GUIDE.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "GUIDE.md not found.", False
    try:
        import markdown  # optional: falls back to <pre>
    except ImportError:
        return text, False
    return markdown.markdown(text, extensions=["fenced_code", "tables"]), True


@app.get("/guide")
def guide():
    content, is_html = _render_guide_md()
    return render_template("guide.html", guide_content=content, guide_is_html=is_html)


# ---------------------------------------------------------------- partials (HTMX)
def _executor_partial():
    return render_template("_executor.html", exec_state=executor.state(), ready=executor.ready_summary())


@app.get("/partials/counts")
def partial_counts():
    return render_template("_counts.html")


@app.get("/partials/stats")
def partial_stats():
    return render_template("_stats.html")


@app.get("/partials/executor")
def partial_executor():
    return _executor_partial()


# ---------------------------------------------------------------- linkedin (manual send only)
@app.get("/linkedin")
def linkedin_page():
    base = ("SELECT m.*, co.name AS company_name, j.title AS job_title FROM li_messages m "
            "LEFT JOIN companies co ON co.id = m.company_id LEFT JOIN jobs j ON j.id = m.job_id ")
    with db.connect() as c:
        def q(sql: str) -> list[dict]:
            return [dict(r) for r in c.execute(sql).fetchall()]
        drafts = q(base + "WHERE m.status='draft' ORDER BY m.id DESC LIMIT 200")
        approved = q(base + "WHERE m.status='approved' ORDER BY m.approved_at ASC, m.id ASC LIMIT 200")
        replies = q(base + "WHERE m.replied_at IS NOT NULL ORDER BY m.replied_at DESC LIMIT 100")
        unmatched = q("SELECT * FROM li_unmatched WHERE resolved=0 ORDER BY id DESC LIMIT 100")
        sent_today = c.execute("SELECT COUNT(*) FROM li_messages WHERE status='sent' "
                               "AND date(sent_at,'localtime') = date('now','localtime')").fetchone()[0]
    return render_template("linkedin.html", drafts=drafts, approved=approved, replies=replies,
                           unmatched=unmatched, li_sent_today=sent_today)


# ---------------------------------------------------------------- linkedin guest jobs
def _load_linkedin_top() -> tuple[list[dict], str | None]:
    path = Path(linkedin_top.OUTPUT_PATH)
    if not path.is_file():
        return [], None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data if isinstance(data, list) else []
    except Exception:
        rows = []
    try:
        updated_at = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        updated_at = None
    return rows, updated_at


@app.get("/linkedin/jobs")
def linkedin_jobs_page():
    rows, updated_at = _load_linkedin_top()
    cfg = profile.load_profile().linkedin_search
    with _li_fetch_lock:
        fetching = _li_fetch_active
    return render_template(
        "linkedin_jobs.html",
        rows=rows,
        updated_at=updated_at,
        cfg=cfg,
        fetching=fetching,
        hr_bulk=dict(job_hub.bulk_state),
    )


# Short windows surface fresh posts first (fewer applicants yet).
HOURS_OLD_CHOICES = (1, 3, 5, 12, 24, 72, 168)


@app.post("/linkedin/jobs/fetch")
def linkedin_jobs_fetch():
    global _li_fetch_active
    roles = [r.strip() for r in request.form.getlist("roles") if r.strip()]
    locations = [loc.strip() for loc in request.form.getlist("locations") if loc.strip()]
    remote_only = request.form.get("remote_only") in ("1", "true", "on")
    try:
        hours_old = int(request.form.get("hours_old", "72") or 72)
    except ValueError:
        hours_old = 72
    if hours_old not in HOURS_OLD_CHOICES:
        hours_old = 72

    with _li_fetch_lock:
        if _li_fetch_active:
            flash("A LinkedIn job fetch is already running.", "error")
            return redirect(url_for("linkedin_jobs_page"))
        _li_fetch_active = True

    def _worker():
        global _li_fetch_active
        try:
            linkedin_top.run_top(
                remote_only=remote_only,
                roles=roles or None,
                locations=locations or None,
                hours_old=hours_old,
            )
        except Exception:
            app.logger.exception("LinkedIn jobs fetch failed")
        finally:
            with _li_fetch_lock:
                _li_fetch_active = False

    threading.Thread(target=_worker, daemon=True).start()
    flash("Fetching… refresh in ~2 min")
    return redirect(url_for("linkedin_jobs_page"))


# ---------------------------------------------------------------- connections (company-first search + manual paste, no scraping)
MAX_CONNECTIONS_CSV_BYTES = 10 * 1024 * 1024


# ---------------------------------------------------------------- per-job hub (all ways to apply)
_hub_drafting: set[int] = set()
_hub_lock = threading.Lock()


def _hub_render(jid: int, emails: list | None = None, website: str = "", status: int = 200):
    data = job_hub.hub(jid)
    if data is None:
        abort(404, "job not found")
    if emails is not None:
        data["emails"] = emails
    if website:
        data["website"] = website
    with _hub_lock:
        data["drafting"] = jid in _hub_drafting
    data["auto"] = job_hub.auto_state.get(jid) or {}
    return render_template("job_hub.html", **data), status


@app.get("/job/<int:jid>")
def job_hub_page(jid: int):
    return _hub_render(jid)


@app.post("/job/<int:jid>/auto-email")
def job_hub_auto_email(jid: int):
    """One click: find website + HR email, tailor CV, write the draft. Never sends."""
    hunter_db.get_job(jid) or abort(404, "job not found")
    if job_hub.start_auto_email(jid):
        flash("Finding the HR email, tailoring your CV and writing the draft… (about 1 minute). Nothing is sent until you approve and press Send.")
    else:
        flash("Already working on this job — see progress below.", "error")
    return redirect(url_for("job_hub_page", jid=jid) + "#email")


@app.get("/job/<int:jid>/auto-status")
def job_hub_auto_status(jid: int):
    return render_template("_auto_status.html", st=job_hub.auto_state.get(jid) or {}, jid=jid)


@app.post("/job/<int:jid>/find-emails")
def job_hub_find_emails(jid: int):
    job = hunter_db.get_job(jid) or abort(404, "job not found")
    website = (request.form.get("website") or "").strip()
    emails = job_hub.hr_emails(job, website=website, scrape=True)
    if not emails:
        flash("No HR / careers email found. Try the company website field, or find a recruiter on LinkedIn below.", "error")
    else:
        flash(f"Found {len(emails)} email(s).")
    return _hub_render(jid, emails=emails, website=website)


@app.post("/job/<int:jid>/email-draft")
def job_hub_email_draft(jid: int):
    hunter_db.get_job(jid) or abort(404, "job not found")
    email = (request.form.get("email") or request.form.get("custom_email") or "").strip()
    website = (request.form.get("website") or "").strip()
    if not job_hub.is_recruiter_email(email):
        flash("Use a recruiter / HR / careers email or a person's address. General inboxes (info@, hello@, contact@) "
              "and support@ / security@ / noreply@ are blocked for job applications.", "error")
        return redirect(url_for("job_hub_page", jid=jid) + "#email")
    with _hub_lock:
        if jid in _hub_drafting:
            flash("A draft for this job is already being written.", "error")
            return redirect(url_for("job_hub_page", jid=jid))
        _hub_drafting.add(jid)

    def _worker():
        try:
            job_hub.draft_for_job(jid, email, website)
        except Exception:
            app.logger.exception("job hub draft failed for job %s", jid)
        finally:
            with _hub_lock:
                _hub_drafting.discard(jid)

    threading.Thread(target=_worker, daemon=True).start()
    flash(f"Writing the email to {email}… it appears in Review queue → Job emails in ~1 min. Nothing is sent until you approve and press Send.")
    return redirect(url_for("job_hub_page", jid=jid))


@app.post("/job/<int:jid>/applied")
def job_hub_mark_applied(jid: int):
    hunter_db.get_job(jid) or abort(404, "job not found")
    hunter_db.set_job_status(jid, "applied", "applied by user (manual)")
    flash("Marked as applied.")
    nxt = request.form.get("next") or ""
    if not re.match(r"^/(?![/\\])", nxt):  # local paths only: no //host or /\host (open redirect)
        nxt = url_for("job_hub_page", jid=jid)
    return redirect(nxt)


@app.post("/linkedin/jobs/hr-drafts")
def linkedin_hr_drafts():
    if job_hub.bulk_state.get("running"):
        flash("Already finding HR emails — refresh in a minute.", "error")
        return redirect(url_for("linkedin_jobs_page"))
    try:
        limit = max(1, min(20, int(request.form.get("limit") or 20)))
    except ValueError:
        limit = 20
    job_hub.bulk_state["running"] = True
    threading.Thread(target=job_hub.draft_top_companies, args=(Path(linkedin_top.OUTPUT_PATH), limit),
                     daemon=True).start()
    flash(f"Finding HR emails for the top {limit} companies and writing drafts… they land in Review queue → Job emails.")
    return redirect(url_for("linkedin_jobs_page"))


def _connections_context() -> dict:
    q = (request.args.get("q") or "").strip()
    csv_has_co = connections.csv_has_company()
    return {
        "stats": connections.stats(),
        "companies": connections.target_companies(q=q or None),
        "csv_has_company": csv_has_co,
        "well_placed": connections.well_placed(q=q or None) if csv_has_co else [],
        "q": q,
    }


@app.get("/connections")
def connections_page():
    return render_template("connections.html", **_connections_context())


@app.post("/connections/add")
def connections_add():
    profile_url = (request.form.get("profile_url") or "").strip()
    full_name = (request.form.get("full_name") or "").strip()
    position = (request.form.get("position") or "").strip()
    company = (request.form.get("company") or "").strip()
    raw_degree = (request.form.get("degree") or "1").strip()
    raw_jid = (request.form.get("job_id") or "").strip()
    job_title = (request.form.get("job_title") or "").strip()
    q = (request.form.get("q") or "").strip()
    want_draft = request.form.get("draft") == "1"

    try:
        if raw_degree not in ("1", "2"):
            raise ValueError("Degree must be 1 (1st connection) or 2 (2nd/3rd).")
        cid = connections.add_contact(
            profile_url=profile_url,
            full_name=full_name,
            position=position,
            company=company,
            degree=int(raw_degree),
        )
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("connections_page", q=q or None))

    if want_draft:
        job: dict | None = None
        if raw_jid.isdigit():
            job = hunter_db.get_job(int(raw_jid))
        elif job_title:
            job = {"id": None, "title": job_title, "company": company}
        connections.draft_message(cid, job=job)
        flash("Draft saved — review and send it on the LinkedIn page", "li_draft")
    else:
        flash("Contact saved.")

    return redirect(url_for("connections_page", q=q or None))


@app.post("/connections/import")
def connections_import():
    f = request.files.get("file")
    filename = (f.filename or "").strip() if f else ""
    if not f or not filename.lower().endswith(".csv"):
        flash("Please choose a .csv file (Connections.csv).", "error")
        return render_template("connections.html", **_connections_context()), 400
    data = f.read(MAX_CONNECTIONS_CSV_BYTES + 1)
    if len(data) > MAX_CONNECTIONS_CSV_BYTES:
        flash("CSV file is too large (max 10 MB).", "error")
        return render_template("connections.html", **_connections_context()), 400
    try:
        res = connections.import_csv(data)
    except ValueError as e:
        flash(str(e), "error")
        return render_template("connections.html", **_connections_context()), 400
    flash(f"Imported {res['imported']} connection(s) ({res['updated']} updated, {res['skipped']} skipped).")
    return redirect(url_for("connections_page"))


@app.post("/connections/<int:cid>/draft")
def connections_draft(cid: int):
    raw_jid = (request.form.get("job_id") or "").strip()
    job_title = (request.form.get("job_title") or "").strip()
    company_name = (request.form.get("company_name") or "").strip()
    job: dict | None = None
    if raw_jid.isdigit():
        job = hunter_db.get_job(int(raw_jid))
    elif job_title:
        job = {"id": None, "title": job_title, "company": company_name}
    try:
        connections.draft_message(cid, job=job)
    except ValueError as e:
        flash(str(e), "error")
        return render_template("connections.html", **_connections_context()), 404
    flash("Draft saved — review and send it on the LinkedIn page", "li_draft")
    return redirect(url_for(
        "connections_page",
        tab=request.form.get("tab") or None,
        q=(request.form.get("q") or "").strip() or None,
    ))


# ---------------------------------------------------------------- stats
def _per_day(c, sql: str) -> dict[str, int]:
    return {r[0]: r[1] for r in c.execute(sql).fetchall() if r[0]}


@app.get("/stats")
def stats_page():
    today = date.today()
    days = [(today - timedelta(days=i)).isoformat() for i in range(30)]
    with db.connect() as c:
        applied = _per_day(c, "SELECT date(COALESCE(submitted_at, submit_clicked_at), 'localtime') d, COUNT(*) "
                              "FROM applications WHERE status='applied' GROUP BY d")
        emails = _per_day(c, "SELECT date(sent_at, 'localtime') d, COUNT(*) FROM drafts "
                             "WHERE status='sent' AND sent_at IS NOT NULL GROUP BY d")
        replies = _per_day(c, "SELECT date(replied_at, 'localtime') d, COUNT(*) FROM li_messages "
                              "WHERE replied_at IS NOT NULL GROUP BY d")
        by_status = dict(c.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
    rows = [{"day": d, "applied": applied.get(d, 0), "emails": emails.get(d, 0), "replies": replies.get(d, 0)}
            for d in days]
    peak = max([1] + [max(r["applied"], r["emails"], r["replies"]) for r in rows])
    totals = {k: sum(r[k] for r in rows) for k in ("applied", "emails", "replies")}
    return render_template("stats.html", rows=rows, peak=peak, totals=totals, since=days[-1], by_status=by_status)


# ---------------------------------------------------------------- setup (key NAMES only, never values)
SETUP_COMMANDS = [
    ("Check everything", "python -X utf8 -m outreach.setup_cli check"),
    ("Save LinkedIn login", "python -X utf8 -m outreach.setup_cli login linkedin"),
    ("Save Wellfound login", "python -X utf8 -m outreach.setup_cli login wellfound"),
    ("Open dashboard", "python -X utf8 -m outreach.dashboard"),
    ("Run nightly job now", "run_hunter_nightly.bat"),
    ("Register nightly task", "powershell -ExecutionPolicy Bypass -File setup_hunter.ps1"),
]


def _profile_checks() -> list[tuple[str, str]]:
    p = Path(settings.PROFILE_PATH)
    if not p.is_file():
        return [("MISSING", "profile.yaml: not found")]
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return [("MISSING", "profile.yaml: cannot be parsed")]
    return setup_cli.check_profile(data)


@app.get("/setup")
def setup_page():
    # check_env_keys returns (status, KEY_NAME) only; values are never read into the response.
    groups = [
        ("Secrets in .env (names only)", setup_cli.check_env_keys()),
        ("Packages", setup_cli.check_packages()),
        ("Browser", setup_cli.check_browsers()),
        ("Profile", _profile_checks()),
        ("Saved logins", setup_cli.check_sessions()),
        ("LaTeX (PDF CVs)", setup_cli.check_latex()),
    ]
    caps_rows = [("LinkedIn applications / day", settings.HUNTER_CAP_LINKEDIN),
                 ("Other applications / day", settings.HUNTER_CAP_OTHER),
                 ("Emails / day", DAILY_SEND_CAP)]
    agent_cap = getattr(settings, "AGENT_DAILY_CAP", None)
    if agent_cap is not None:
        caps_rows.append(("Agent applications / day", agent_cap))
    return render_template("setup.html", groups=groups, sched=_schedule_info("JobHunterNightly"),
                           commands=SETUP_COMMANDS, caps_rows=caps_rows, backend=available_backend(),
                           port=DASHBOARD_PORT)


def main() -> None:
    hunter_db.init()
    print(f"Outreach dashboard: http://127.0.0.1:{DASHBOARD_PORT}")
    app.run(host="127.0.0.1", port=DASHBOARD_PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
