"""Send ONE approved draft. Only called from the dashboard after explicit human confirmation.
Credentials come from env/.env (GMAIL_SENDER, GMAIL_APP_PASSWORD); nothing is hardcoded."""
from __future__ import annotations

from pathlib import Path

import re
import smtplib
from datetime import datetime, timedelta, timezone
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from . import db, followups
from .settings import CV_PATH, DAILY_SEND_CAP, SMTP_HOST, SMTP_PASSWORD, SMTP_PORT, SMTP_USER

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")  # use with fullmatch (no trailing-newline gap)


def _header(value: str | None) -> str:
    """Single-line header value: CR/LF removed so web/LLM text can never inject extra headers."""
    return re.sub(r"[\r\n]+", " ", value or "").strip()
STALE_SENDING_NOTE = "send state unknown: check Sent folder"


class SendBlocked(Exception):
    pass


def _ensure_sending_at(conn) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(drafts)")}
    if "sending_at" not in cols:
        conn.execute("ALTER TABLE drafts ADD COLUMN sending_at TEXT")


def sweep_stale_sending(conn, older_than_minutes: int = 15) -> int:
    """Move drafts stuck in 'sending' older than the threshold to 'send_failed'."""
    _ensure_sending_at(conn)
    if conn.execute("SELECT 1 FROM drafts WHERE status = 'sending' LIMIT 1").fetchone() is None:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        """UPDATE drafts
           SET status = 'send_failed',
               send_error = ?,
               updated_at = ?
           WHERE status = 'sending'
             AND (COALESCE(sending_at, updated_at) IS NULL
                  OR datetime(COALESCE(sending_at, updated_at)) < ?)""",
        (STALE_SENDING_NOTE, db.now(), cutoff),
    )
    return int(cur.rowcount or 0)


def _sends_today_conn(c) -> int:
    _ensure_sending_at(c)
    return c.execute(
        "SELECT COUNT(*) FROM drafts WHERE "
        "(status='sent' AND date(sent_at, 'localtime')=date('now', 'localtime')) OR "
        "(status='sending' AND date(COALESCE(sending_at, updated_at), 'localtime')=date('now', 'localtime'))"
    ).fetchone()[0]


def sends_today() -> int:
    with db.connect() as c:
        return _sends_today_conn(c)


def cv_for_draft(d) -> Path | None:
    """The CV tailored for this draft's job if one exists, else the main CV (None if neither exists)."""
    keys = d.keys() if hasattr(d, "keys") else []
    jid = d["job_id"] if "job_id" in keys else None
    if jid is not None:
        try:
            with db.connect() as c:
                row = c.execute("SELECT cv_pdf FROM applications WHERE job_id=?", (jid,)).fetchone()
            if row and row["cv_pdf"] and Path(row["cv_pdf"]).is_file():
                return Path(row["cv_pdf"])
        except Exception:
            pass
    return CV_PATH if CV_PATH.exists() else None


def send_draft(draft_id: int, attach_cv: bool = True) -> str:
    with db.connect() as c:
        sweep_stale_sending(c)
        d = c.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if d is None:
            raise SendBlocked("draft not found")
        if d["status"] != "approved":
            raise SendBlocked("not approved or already sending")
        comp = c.execute("SELECT status FROM companies WHERE id=?", (d["company_id"],)).fetchone()
        if comp and comp["status"] == "do_not_contact":
            raise SendBlocked("company is marked do-not-contact")
        if d["company_id"] is not None:
            kind = (d["kind"] if "kind" in d.keys() else None) or "pitch"
            ok, reason = followups.can_email(d["company_id"], kind, exclude_draft_id=draft_id, conn=c)
            if not ok:
                raise SendBlocked(reason)
        if not d["recipient"] or not _EMAIL.fullmatch(d["recipient"]):
            raise SendBlocked("missing or invalid recipient")
        from .job_hub import email_rank, is_recruiter_email
        if email_rank(d["recipient"]) is None:
            raise SendBlocked(f"{d['recipient']} is a support / security / no-reply style inbox - never emailed")
        keys = d.keys()
        is_job_email = (("kind" in keys and d["kind"] == "job")
                        or ("job_post_id" in keys and d["job_post_id"] is not None)
                        or ("job_id" in keys and d["job_id"] is not None))
        if is_job_email:
            if not is_recruiter_email(d["recipient"]):
                raise SendBlocked("job emails go only to an HR / careers / recruiter address, "
                                  f"not a general inbox ({d['recipient']}) - change the recipient")
        if not SMTP_USER or not SMTP_PASSWORD:
            raise SendBlocked("GMAIL_SENDER / GMAIL_APP_PASSWORD not set in .env")
        if _sends_today_conn(c) >= DAILY_SEND_CAP:
            raise SendBlocked(f"daily send cap reached ({DAILY_SEND_CAP})")
        ts = db.now()
        cur = c.execute(
            "UPDATE drafts SET status='sending', sending_at=?, updated_at=? WHERE id=? AND status='approved'",
            (ts, ts, draft_id),
        )
        if cur.rowcount != 1:
            raise SendBlocked("not approved or already sending")

    try:
        msg = MIMEMultipart()
        msg["From"] = SMTP_USER
        msg["To"] = _header(d["recipient"])
        msg["Subject"] = _header(d["subject"])
        msg.attach(MIMEText(d["body"], "plain", "utf-8"))
        cv_file = cv_for_draft(d) if attach_cv else None
        if cv_file is not None:
            part = MIMEApplication(cv_file.read_bytes(), Name=cv_file.name)
            part["Content-Disposition"] = f'attachment; filename="{cv_file.name}"'
            msg.attach(part)
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASSWORD.replace(" ", ""))
            s.send_message(msg)
    except Exception as e:
        with db.connect() as c:
            c.execute(
                "UPDATE drafts SET status='send_failed', send_error=?, updated_at=? WHERE id=?",
                (f"{type(e).__name__}: {e}"[:300], db.now(), draft_id),
            )
        raise
    with db.connect() as c:
        c.execute(
            "UPDATE drafts SET status='sent', sent_at=?, send_error=NULL, updated_at=? WHERE id=?",
            (db.now(), db.now(), draft_id),
        )
    db.set_status(d["company_id"], "sent")
    return d["recipient"]
