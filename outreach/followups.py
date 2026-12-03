"""Follow-up drafting and per-company email sending rules."""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

from . import db
from .agents import signature

VALID_KINDS = ("pitch", "job", "followup")
_RE_PREFIX = re.compile(r"^re:\s*", re.IGNORECASE)


def _as_utc_date(today: date | datetime | None) -> date:
    if today is None:
        return datetime.now(timezone.utc).date()
    if isinstance(today, datetime):
        return today.astimezone(timezone.utc).date() if today.tzinfo else today.date()
    return today


def _cutoff_sql(today: date | datetime | None, days: int, direction: str) -> tuple[str, tuple]:
    op = ">=" if direction == "since" else "<="
    if today is None:
        return f"sent_at IS NOT NULL AND datetime(sent_at) {op} datetime('now', ?)", (f"-{days} days",)
    cutoff = (_as_utc_date(today) - timedelta(days=days)).isoformat()
    return f"sent_at IS NOT NULL AND date(datetime(sent_at)) {op} ?", (cutoff,)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _draft_cols(conn: sqlite3.Connection) -> set[str]:
    return {r["name"] for r in conn.execute("PRAGMA table_info(drafts)")}


def _kind_expr(cols: set[str]) -> str:
    return "COALESCE(kind, 'pitch')" if "kind" in cols else "'pitch'"


def _latest_sent_primary(conn: sqlite3.Connection, company_id: int, kind_expr: str) -> sqlite3.Row | None:
    return conn.execute(
        f"""SELECT * FROM drafts
            WHERE company_id = ?
              AND status = 'sent'
              AND {kind_expr} IN ('pitch', 'job')
            ORDER BY datetime(sent_at) DESC, id DESC
            LIMIT 1""",
        (company_id,),
    ).fetchone()


def _has_followup_after(
    conn: sqlite3.Connection,
    company_id: int,
    latest_id: int,
    latest_sent_at: str | None,
    statuses: tuple[str, ...],
    kind_expr: str,
    exclude_draft_id: int | None = None,
) -> bool:
    placeholders = ",".join("?" * len(statuses))
    params: list = [company_id, *statuses]
    excl_sql = ""
    if exclude_draft_id is not None:
        excl_sql = " AND id != ?"
        params.append(exclude_draft_id)
    ref_ts = latest_sent_at or ""
    params.extend([ref_ts, latest_id, latest_id, ref_ts])
    row = conn.execute(
        f"""SELECT 1 FROM drafts
            WHERE company_id = ?
              AND {kind_expr} = 'followup'
              AND status IN ({placeholders})
              {excl_sql}
              AND (
                  (status = 'sent' AND ((sent_at IS NOT NULL AND datetime(sent_at) >= datetime(?)) OR (sent_at IS NULL AND id > ?)))
                  OR
                  (status != 'sent' AND (id > ? OR (created_at IS NOT NULL AND datetime(created_at) >= datetime(?))))
              )
            LIMIT 1""",
        params,
    ).fetchone()
    return row is not None


def _li_sent_recent(c: sqlite3.Connection, company_id: int, kinds: tuple, since_sql: str, since_args: tuple) -> bool:
    if not _has_table(c, "li_messages"):
        return False
    q = ",".join("?" * len(kinds))
    return c.execute(
        f"SELECT 1 FROM li_messages WHERE company_id = ? AND status = 'sent' AND kind IN ({q}) AND {since_sql} LIMIT 1",
        (company_id, *kinds, *since_args),
    ).fetchone() is not None


def li_pitch_pending(company_id: int, conn: sqlite3.Connection | None = None) -> bool:
    """True when a LinkedIn pitch (connect note / message) for the company is still draft or approved."""
    def _q(c: sqlite3.Connection) -> bool:
        if not _has_table(c, "li_messages"):
            return False
        return c.execute(
            "SELECT 1 FROM li_messages WHERE company_id = ? AND status IN ('draft','approved') "
            "AND kind IN ('connect_note','message') LIMIT 1", (company_id,),
        ).fetchone() is not None
    if conn is not None:
        return _q(conn)
    with db.connect() as c:
        return _q(c)


def can_contact(
    company_id: int,
    kind: str,
    *,
    channel: str = "email",
    today: date | datetime | None = None,
) -> tuple[bool, str]:
    """Shared per-company contact rule across email and LinkedIn (1 pitch / 1 follow-up per 30 days)."""
    if channel != "li":
        return can_email(company_id, kind, today=today)
    if kind not in ("pitch", "followup"):
        return False, f"unknown contact kind '{kind}'"
    since_30_sql, since_30_args = _cutoff_sql(today, 30, "since")
    with db.connect() as c:
        comp = c.execute("SELECT id, status FROM companies WHERE id = ?", (company_id,)).fetchone()
        if comp is None:
            return False, "company not found"
        if comp["status"] == "do_not_contact":
            return False, "do not contact"
        kind_expr = _kind_expr(_draft_cols(c))
        if kind == "pitch":
            if c.execute(
                f"SELECT 1 FROM drafts WHERE company_id = ? AND status IN ('sent','sending','draft','approved') "
                f"AND {kind_expr} IN ('pitch','job') AND (status != 'sent' OR ({since_30_sql})) LIMIT 1",
                (company_id, *since_30_args),
            ).fetchone():
                return False, "company already emailed (or email pending) within the last 30 days"
            if _li_sent_recent(c, company_id, ("connect_note", "message"), since_30_sql, since_30_args):
                return False, "company already contacted on LinkedIn within the last 30 days"
            if li_pitch_pending(company_id, c):
                return False, "LinkedIn pitch already pending for this company"
            return True, "ok"
        if c.execute(
            f"SELECT 1 FROM drafts WHERE company_id = ? AND status = 'sent' AND {kind_expr} = 'followup' "
            f"AND {since_30_sql} LIMIT 1",
            (company_id, *since_30_args),
        ).fetchone() or _li_sent_recent(c, company_id, ("followup",), since_30_sql, since_30_args):
            return False, "follow-up already sent within the last 30 days"
        return True, "ok"


def can_email(
    company_id: int,
    kind: str,
    *,
    exclude_draft_id: int | None = None,
    today: date | datetime | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[bool, str]:
    """Enforce per-company email rules for pitch, job, and followup emails."""
    if kind not in VALID_KINDS:
        return False, f"unknown email kind '{kind}'"
    if conn is not None:
        return _can_email_conn(conn, company_id, kind, exclude_draft_id=exclude_draft_id, today=today)
    with db.connect() as c:
        return _can_email_conn(c, company_id, kind, exclude_draft_id=exclude_draft_id, today=today)


def _can_email_conn(
    c: sqlite3.Connection,
    company_id: int,
    kind: str,
    *,
    exclude_draft_id: int | None = None,
    today: date | datetime | None = None,
) -> tuple[bool, str]:
    from . import mailer
    mailer.sweep_stale_sending(c)
    comp = c.execute("SELECT id, status FROM companies WHERE id = ?", (company_id,)).fetchone()
    if comp is None:
        return False, "company not found"
    if comp["status"] == "do_not_contact":
        return False, "do not contact"

    cols = _draft_cols(c)
    kind_expr = _kind_expr(cols)
    since_30_sql, since_30_args = _cutoff_sql(today, 30, "since")

    excl_sql = " AND id != ?" if exclude_draft_id is not None else ""
    excl_args = (exclude_draft_id,) if exclude_draft_id is not None else ()

    if kind == "pitch":
        sending_row = c.execute(
            f"""SELECT 1 FROM drafts
                WHERE company_id = ?
                  AND status = 'sending'
                  AND {kind_expr} IN ('pitch', 'job'){excl_sql}
                LIMIT 1""",
            (company_id, *excl_args),
        ).fetchone()
        if sending_row is not None:
            return False, "email already sending to this company"
        row = c.execute(
            f"""SELECT 1 FROM drafts
                WHERE company_id = ?
                  AND status = 'sent'
                  AND {kind_expr} IN ('pitch', 'job')
                  AND {since_30_sql}
                LIMIT 1""",
            (company_id, *since_30_args),
        ).fetchone()
        if row is not None:
            return False, "company already emailed within the last 30 days"
        if _li_sent_recent(c, company_id, ("connect_note", "message"), since_30_sql, since_30_args):
            return False, "company already contacted on LinkedIn within the last 30 days"
        if li_pitch_pending(company_id, c):
            return False, "LinkedIn pitch already pending for this company"
        return True, "ok"

    if kind == "job":
        sending_row = c.execute(
            f"""SELECT 1 FROM drafts
                WHERE company_id = ?
                  AND status = 'sending'
                  AND {kind_expr} IN ('pitch', 'job'){excl_sql}
                LIMIT 1""",
            (company_id, *excl_args),
        ).fetchone()
        if sending_row is not None:
            return False, "email already sending to this company"
        job_recent = c.execute(
            f"""SELECT 1 FROM drafts
                WHERE company_id = ?
                  AND status = 'sent'
                  AND {kind_expr} = 'job'
                  AND {since_30_sql}
                LIMIT 1""",
            (company_id, *since_30_args),
        ).fetchone()
        if job_recent is not None:
            return False, "job email already sent within the last 30 days"
        if li_pitch_pending(company_id, c):
            return False, "LinkedIn pitch already pending for this company"
        since_14_sql, since_14_args = _cutoff_sql(today, 14, "since")
        if _li_sent_recent(c, company_id, ("connect_note", "message"), since_14_sql, since_14_args):
            return False, "pitch sent less than 14 days ago"

        latest_pitch = c.execute(
            f"""SELECT id FROM drafts
                WHERE company_id = ?
                  AND status = 'sent'
                  AND {kind_expr} = 'pitch'
                ORDER BY datetime(sent_at) DESC, id DESC
                LIMIT 1""",
            (company_id,),
        ).fetchone()
        if latest_pitch is not None:
            before_14_sql, before_14_args = _cutoff_sql(today, 14, "before")
            old_enough = c.execute(
                f"SELECT 1 FROM drafts WHERE id = ? AND {before_14_sql}",
                (latest_pitch["id"], *before_14_args),
            ).fetchone()
            if old_enough is None:
                return False, "pitch sent less than 14 days ago"
        return True, "ok"

    # kind == "followup"
    latest = _latest_sent_primary(c, company_id, kind_expr)
    if latest is None:
        return False, "no sent pitch or job email to follow up on"

    before_7_sql, before_7_args = _cutoff_sql(today, 7, "before")
    old_enough = c.execute(
        f"SELECT 1 FROM drafts WHERE id = ? AND {before_7_sql}",
        (latest["id"], *before_7_args),
    ).fetchone()
    if old_enough is None:
        return False, "latest email was sent less than 7 days ago"

    recent_fu = c.execute(
        f"""SELECT 1 FROM drafts
            WHERE company_id = ?
              AND status = 'sent'
              AND {kind_expr} = 'followup'
              AND {since_30_sql}
            LIMIT 1""",
        (company_id, *since_30_args),
    ).fetchone()
    if recent_fu is not None:
        return False, "follow-up already sent within the last 30 days"

    if _li_sent_recent(c, company_id, ("followup",), since_30_sql, since_30_args):
        return False, "follow-up already sent within the last 30 days"

    if _has_followup_after(
        c,
        company_id,
        int(latest["id"]),
        latest["sent_at"],
        ("sent", "sending", "draft", "approved"),
        kind_expr,
        exclude_draft_id=exclude_draft_id,
    ):
        return False, "follow-up already sent or pending"
    return True, "ok"


def _followup_subject(orig_subject: str | None, company_name: str) -> str:
    subj = (orig_subject or "").strip()
    if _RE_PREFIX.match(subj):
        return subj
    if subj:
        return f"Re: {subj}"
    return f"Re: {company_name}"


def _followup_body(company_name: str, role: str | None) -> str:
    if role:
        intro = f"I wanted to follow up on my earlier email regarding the {role} role at {company_name}."
    else:
        intro = f"I wanted to follow up on my earlier email to {company_name}."
    return (
        f"Hi {company_name} team,\n\n"
        f"{intro} "
        "I know inboxes get busy, so I wanted to politely check whether you had a chance to look it over. "
        "If it would be helpful to connect, I would be glad to have a brief conversation at your convenience. "
        "Thank you for your time and consideration.\n\n"
        "Best regards,\n"
        f"{signature()}"
    )


def draft_due(today: date | datetime | None = None) -> int:
    """Draft one follow-up email (status='draft') for each company with a sent pitch/job 7..30 days old."""
    today_date = _as_utc_date(today)
    before_7_sql, before_7_args = _cutoff_sql(today_date, 7, "before")
    since_30_sql, since_30_args = _cutoff_sql(today_date, 30, "since")
    drafted = 0

    with db.connect() as c:
        cols = _draft_cols(c)
        kind_expr = _kind_expr(cols)
        has_jobs = _has_table(c, "jobs")
        companies = c.execute(
            "SELECT id, name, status FROM companies WHERE status != 'do_not_contact' ORDER BY id"
        ).fetchall()

        for comp in companies:
            cid = int(comp["id"])
            latest = _latest_sent_primary(c, cid, kind_expr)
            if latest is None:
                continue
            due = c.execute(
                f"SELECT 1 FROM drafts WHERE id = ? AND {before_7_sql} AND {since_30_sql}",
                (latest["id"], *before_7_args, *since_30_args),
            ).fetchone()
            if due is None:
                continue

            ok, _ = can_email(cid, "followup", today=today_date)
            if not ok:
                continue

            if _has_followup_after(
                c,
                cid,
                int(latest["id"]),
                latest["sent_at"],
                ("draft", "approved", "rejected", "sent", "send_failed"),
                kind_expr,
            ):
                continue

            job_id = latest["job_id"] if "job_id" in latest.keys() else None
            role: str | None = None
            if job_id is not None and has_jobs:
                jrow = c.execute("SELECT title FROM jobs WHERE id = ?", (job_id,)).fetchone()
                if jrow and jrow["title"]:
                    role = str(jrow["title"]).strip()

            subject = _followup_subject(latest["subject"], comp["name"])
            body = _followup_body(comp["name"], role)
            ts = db.now()
            c.execute(
                """INSERT INTO drafts (
                       company_id, recipient, subject, body, critic_score, grounding_flags,
                       llm_backend, status, kind, job_id, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cid,
                    latest["recipient"],
                    subject,
                    body,
                    None,
                    db.jdump([]),
                    "none",
                    "draft",
                    "followup",
                    job_id,
                    ts,
                    ts,
                ),
            )
            drafted += 1

    return drafted
