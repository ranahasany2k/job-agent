"""Nightly Job Hunter pipeline and CLI.

Usage:
    python -X utf8 -m outreach.hunter run [--max-prepare N] [--sources a,b]
    python -X utf8 -m outreach.hunter status
    python -X utf8 -m outreach.hunter migrate
    python -X utf8 -m outreach.hunter executor [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from . import db, discovery, executor, followups, hunter_db, jobs, linkedin_msgs, linkedin_top, mailer, matching, migrate, pipeline, settings, tailor
from .profile import load_profile

log = logging.getLogger("outreach.hunter")

APPLICATIONS_DIR: Path | None = None
_OUTREACH_DEFAULT_MIN_FIT = 45
JOB_EMAILS_PER_RUN = 5
LI_DRAFTS_PER_RUN = 5


def _applications_dir() -> Path:
    return Path(APPLICATIONS_DIR) if APPLICATIONS_DIR is not None else Path(settings.DATA_DIR) / "applications"


def _matched_unprepared() -> list[dict]:
    with db.connect() as c:
        rows = c.execute(
            "SELECT j.* FROM jobs j "
            "LEFT JOIN applications a ON a.job_id = j.id "
            "WHERE j.status = 'matched' AND a.id IS NULL "
            "ORDER BY COALESCE(j.score, 0) DESC, j.id ASC"
        ).fetchall()
        return [dict(r) for r in rows]


def _legacy_prepared_today() -> int:
    with db.connect() as c:
        return int(
            c.execute(
                "SELECT COUNT(*) FROM applications a JOIN jobs j ON j.id = a.job_id "
                "WHERE j.source LIKE 'legacy:%' AND date(a.created_at, 'localtime') = date('now', 'localtime')"
            ).fetchone()[0]
        )


def _validate_tailor_result(tailored: dict | None) -> tuple[str, str]:
    """Validate tailor output has an existing cv_docx file and non-empty cover_letter."""
    if not isinstance(tailored, dict):
        raise ValueError(f"tailor returned invalid payload: {type(tailored).__name__}")
    cv_docx = tailored.get("cv_docx")
    cv_docx_str = str(cv_docx).strip() if isinstance(cv_docx, (str, Path)) else ""
    if not cv_docx_str or not Path(cv_docx_str).is_file():
        raise ValueError(f"tailor missing cv_docx file: {cv_docx!r}")
    cover_letter = tailored.get("cover_letter")
    if not isinstance(cover_letter, str) or not cover_letter.strip():
        raise ValueError("tailor returned empty cover_letter")
    return cv_docx_str, cover_letter


def _record_job_failure(job_id: int | None, stage: str, exc: Exception, stats: dict) -> None:
    """Record a per-job error and safely mark the job failed without aborting the loop."""
    log.warning("%s failed for job %s: %s", stage, job_id, exc)
    msg = f"{type(exc).__name__}: {exc}"[:300]
    stats["errors"].append(f"{stage} job {job_id}: {msg[:150]}")
    try:
        hunter_db.set_job_status(job_id, "failed", msg)
    except Exception as rec_exc:
        log.warning("failed to mark job %s failed: %s", job_id, rec_exc)
        stats["errors"].append(
            f"set_job_status failed for job {job_id}: {type(rec_exc).__name__}: {rec_exc}"[:150]
        )


def _find_matching_company(job: dict) -> dict | None:
    """Match a prepared job to a company row by company_id, website domain, or case-insensitive name."""
    with db.connect() as c:
        if job.get("company_id") is not None:
            row = c.execute("SELECT * FROM companies WHERE id = ?", (job["company_id"],)).fetchone()
            if row is not None:
                return dict(row)
        dom = db.normalize_domain(job.get("website"))
        if dom:
            row = c.execute("SELECT * FROM companies WHERE key = ?", (dom,)).fetchone()
            if row is not None:
                return dict(row)
            for r in c.execute("SELECT * FROM companies WHERE website IS NOT NULL AND website <> ''").fetchall():
                if db.normalize_domain(r["website"]) == dom:
                    return dict(r)
        cname = (job.get("company") or "").strip()
        if cname:
            row = c.execute("SELECT * FROM companies WHERE LOWER(TRIM(name)) = LOWER(?)", (cname,)).fetchone()
            if row is not None:
                return dict(row)
    return None


def _company_first_email(company_id: int) -> str | None:
    with db.connect() as c:
        row = c.execute("SELECT emails FROM research WHERE company_id = ?", (company_id,)).fetchone()
    emails = db.jload(row["emails"], []) if row else []
    if isinstance(emails, list):
        for email in emails:
            if isinstance(email, str) and email.strip():
                return email.strip()
    return None


def _draft_job_emails(prepared_jobs: list[dict], stats: dict) -> None:
    """Draft at most JOB_EMAILS_PER_RUN job-application emails for score>=8 prepared jobs."""
    handled_cids: set[int] = set()
    for job in prepared_jobs:
        if stats["job_emails"] >= JOB_EMAILS_PER_RUN:
            break
        if float(job.get("score") or 0) < 8:
            continue
        try:
            comp = _find_matching_company(job)
            if comp is None:
                continue
            cid = int(comp["id"])
            if cid in handled_cids:
                continue
            handled_cids.add(cid)
            with db.connect() as c:
                pending = c.execute(
                    "SELECT 1 FROM drafts WHERE company_id = ? AND status IN ('draft', 'approved', 'sending') LIMIT 1",
                    (cid,),
                ).fetchone()
            if pending is not None:
                continue
            recipient = _company_first_email(cid)
            if not recipient:
                continue
            ok, _ = followups.can_email(cid, "job")
            if not ok:
                continue
            website = (job.get("website") or comp.get("website") or "").strip()
            job_post_id = jobs.create_job(
                job.get("url") or "",
                job.get("company") or comp["name"],
                job.get("title") or "",
                job.get("description") or "",
                website,
                recipient,
            )
            with db.connect() as c:
                jp_row = c.execute(
                    "SELECT company_id FROM job_posts WHERE id = ?",
                    (job_post_id,),
                ).fetchone()
            jp_cid = jp_row["company_id"] if jp_row is not None else None
            if jp_cid is None or int(jp_cid) != cid:
                stats["errors"].append(f"job {job.get('id')}: company mismatch")
                continue
            jobs.process_job(job_post_id)
            with db.connect() as c:
                cur = c.execute(
                    """UPDATE drafts
                       SET kind = 'job', job_id = ?
                       WHERE id = (
                           SELECT id FROM drafts
                           WHERE company_id = ? AND status = 'draft'
                           ORDER BY id DESC LIMIT 1
                       )""",
                    (job["id"], cid),
                )
            if cur.rowcount:
                stats["job_emails"] += 1
            else:
                stats["errors"].append(f"job {job.get('id')}: no draft created")
        except Exception as e:
            log.warning("job email failed for job %s: %s", job.get("id"), e)
            stats["errors"].append(f"job_email job {job.get('id')}: {type(e).__name__}: {e}"[:150])


def run_nightly(max_prepare: int | None = None, sources: list[str] | None = None, outreach_max_new: int | None = None) -> dict:
    """Discover -> score -> tailor up to max_prepare jobs + startup outreach + followups."""
    max_prepare = settings.HUNTER_MAX_PREPARE if max_prepare is None else max_prepare
    outreach_max_new = settings.HUNTER_OUTREACH_MAX_NEW if outreach_max_new is None else outreach_max_new
    hunter_db.init()
    started_at = db.now()
    with db.connect() as c:
        run_id = c.execute("INSERT INTO runs (started_at, status) VALUES (?, 'running')", (started_at,)).lastrowid

    stats: dict = {
        "fetched": 0,
        "new": 0,
        "matched": 0,
        "prepared": 0,
        "job_emails": 0,
        "outreach_drafts": 0,
        "followups": 0,
        "li_drafts": 0,
        "li_replies": 0,
        "errors": [],
    }
    run_status = "ok"
    try:
        profile = load_profile()
        cv = matching.cv_text()

        leads: list[dict] = []
        try:
            leads, src_stats = discovery.collect(profile, sources)
            for src_name, val in (src_stats or {}).items():
                if isinstance(val, str):
                    stats["errors"].append(f"source {src_name}: {val[:200]}")
        except Exception as e:
            log.warning("discovery failed: %s", e)
            stats["errors"].append(f"discovery: {type(e).__name__}: {e}"[:200])
        stats["fetched"] = len(leads)

        for lead in leads:
            try:
                _, is_new = hunter_db.upsert_job(lead)
                if is_new:
                    stats["new"] += 1
            except Exception as e:
                log.warning("upsert failed: %s", e)
                stats["errors"].append(f"upsert: {type(e).__name__}: {e}"[:200])

        # Free keyword pre-filter; only the top HUNTER_LLM_SCORE_CAP survivors cost an agy call.
        ranked = []
        for job in hunter_db.jobs_by_status("new"):
            try:
                h = matching.heuristic_score(job, profile, cv)
                if h["score"] < settings.HUNTER_PREFILTER_MIN:
                    hunter_db.set_job_score(job["id"], h["score"], h.get("reasons"))
                    hunter_db.set_job_status(job["id"], "skipped", f"prefilter {h['score']}")
                else:
                    ranked.append((h["score"], job))
            except Exception as e:
                _record_job_failure(job.get("id"), "score", e, stats)
        ranked.sort(key=lambda t: -t[0])
        for hscore, job in ranked[settings.HUNTER_LLM_SCORE_CAP:]:
            hunter_db.set_job_status(job["id"], "skipped", f"llm cap (prefilter {hscore})")
        for _hscore, job in ranked[:settings.HUNTER_LLM_SCORE_CAP]:
            try:
                scored = matching.score_job(job, profile, cv)
                score = scored["score"]
                hunter_db.set_job_score(job["id"], score, scored.get("reasons"))
                if score < settings.HUNTER_MIN_SCORE:
                    hunter_db.set_job_status(job["id"], "skipped", f"score {score}")
                else:
                    note = "legacy" if job.get("status_note") == "legacy" else None
                    hunter_db.set_job_status(job["id"], "matched", note)
                    stats["matched"] += 1
            except Exception as e:
                _record_job_failure(job.get("id"), "score", e, stats)

        out_dir = _applications_dir()
        legacy_today = _legacy_prepared_today()
        legacy_cap = migrate.LEGACY_DAILY_CAP
        prepared_jobs: list[dict] = []
        for job in _matched_unprepared():
            if stats["prepared"] >= max_prepare:
                break
            is_legacy = (job.get("source") or "").startswith("legacy:")
            if is_legacy and legacy_today >= legacy_cap:
                continue
            try:
                tailored = tailor.tailor(job, profile, cv, out_dir)
                cv_docx, cover_letter = _validate_tailor_result(tailored)
                hunter_db.upsert_application(
                    job["id"],
                    cv_pdf=tailored.get("cv_pdf"),
                    cv_docx=cv_docx,
                    cover_letter=cover_letter,
                    status="awaiting_approval",
                )
                hunter_db.set_job_status(
                    job["id"],
                    "awaiting_approval",
                    "legacy" if is_legacy else None,
                )
                stats["prepared"] += 1
                prepared_jobs.append(job)
                if is_legacy:
                    legacy_today += 1
            except Exception as e:
                _record_job_failure(job.get("id"), "tailor", e, stats)

        _draft_job_emails(prepared_jobs, stats)

        try:
            out_stats = pipeline.run(None, outreach_max_new, _OUTREACH_DEFAULT_MIN_FIT)
            if isinstance(out_stats, dict):
                stats["outreach_drafts"] = int((out_stats.get("processed") or {}).get("drafted", 0))
                if out_stats.get("error"):
                    stats["errors"].append(f"outreach: {str(out_stats['error'])[:200]}")
        except Exception as e:
            log.warning("outreach pipeline failed: %s", e)
            stats["errors"].append(f"outreach: {type(e).__name__}: {e}"[:200])

        try:
            stats["followups"] = int(followups.draft_due())
        except Exception as e:
            log.warning("followups failed: %s", e)
            stats["errors"].append(f"followups: {type(e).__name__}: {e}"[:200])

        try:
            for job in prepared_jobs:
                if stats["li_drafts"] >= LI_DRAFTS_PER_RUN:
                    break
                if linkedin_msgs.draft_for_job(job["id"]) is not None:
                    stats["li_drafts"] += 1
            remaining = LI_DRAFTS_PER_RUN - stats["li_drafts"]
            if remaining > 0:
                stats["li_drafts"] += int(linkedin_msgs.draft_followups(limit=remaining))
        except Exception as e:
            log.warning("li_drafts failed: %s", e)
            stats["errors"].append(f"li_drafts: {type(e).__name__}: {e}"[:200])

        try:
            from .discovery import li_notifications
            res = linkedin_msgs.apply_notifications(li_notifications.fetch())
            stats["li_replies"] = int(res["matched"])
        except Exception as e:
            log.warning("li_replies failed: %s", e)
            stats["errors"].append(f"li_replies: {type(e).__name__}: {e}"[:200])

        run_status = "ok_with_errors" if stats["errors"] else "ok"
    except Exception as e:
        run_status = "failed"
        log.error("nightly run failed: %s", e)
        stats["errors"].append(f"fatal: {type(e).__name__}: {e}"[:200])
    finally:
        summary = (
            f"status={run_status} fetched={stats['fetched']} new={stats['new']} "
            f"matched={stats['matched']} prepared={stats['prepared']} "
            f"job_emails={stats['job_emails']} outreach_drafts={stats['outreach_drafts']} "
            f"followups={stats['followups']} li_drafts={stats['li_drafts']} li_replies={stats['li_replies']}"
        )
        if stats["errors"]:
            summary += "\n" + "\n".join(stats["errors"])
        with db.connect() as c:
            c.execute(
                "UPDATE runs SET finished_at=?, status=?, stats=?, log=? WHERE id=?",
                (db.now(), run_status, db.jdump(stats), summary[:20000], run_id),
            )
    return stats


def status() -> dict:
    """Return job counts by status plus needs_you, sends_today, and applies_today."""
    hunter_db.init()
    counts = {s: 0 for s in hunter_db.JOB_STATUSES}
    with db.connect() as c:
        for r in c.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall():
            counts[r["status"]] = int(r["n"])
        needs_you = int(c.execute("SELECT COUNT(*) FROM needs_you WHERE resolved_at IS NULL").fetchone()[0])
        applies_today = int(
            c.execute(
                "SELECT COUNT(*) FROM applications "
                "WHERE date(COALESCE(submit_clicked_at, CASE WHEN status='applied' THEN submitted_at END), 'localtime') "
                "= date('now', 'localtime')"
            ).fetchone()[0]
        )
    return {
        "jobs": counts,
        "needs_you": needs_you,
        "sends_today": int(mailer.sends_today()),
        "applies_today": applies_today,
    }


def _print_dict(d: dict) -> None:
    for k, v in d.items():
        if isinstance(v, dict):
            parts = ", ".join(f"{sk}={sv}" for sk, sv in v.items() if sv)
            print(f"{k}: {parts or 'none'}")
        elif isinstance(v, list):
            print(f"{k}: {len(v)}" + (f" ({'; '.join(map(str, v))})" if v else ""))
        else:
            print(f"{k}: {v}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="outreach.hunter")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run nightly discovery, scoring, tailoring, and outreach")
    r.add_argument("--max-prepare", type=int, default=None)
    r.add_argument("--sources", default=None, help="comma-separated discovery sources")

    sub.add_parser("status", help="print queue and daily cap counts")

    m = sub.add_parser("migrate", help="import legacy job histories read-only")
    m.add_argument("--days", type=int, default=21)
    m.add_argument("--first-day-cap", type=int, default=20)

    e = sub.add_parser("executor", help="submit approved applications")
    e.add_argument("--dry-run", action="store_true")

    lt = sub.add_parser("linkedin-top", help="fetch guest LinkedIn jobs and print top-matched list")
    lt.add_argument("--remote", action="store_true", help="only return remote jobs")
    lt.add_argument("--roles", default=None, help="comma-separated roles")
    lt.add_argument("--locations", default=None, help="comma-separated locations")
    lt.add_argument("--hours", type=int, default=None, help="max job age in hours")
    lt.add_argument("--top", type=int, default=None, help="number of top jobs to keep")

    args = ap.parse_args(argv)
    if args.cmd == "run":
        src_list = [s.strip() for s in args.sources.split(",") if s.strip()] if args.sources else None
        st = run_nightly(max_prepare=args.max_prepare, sources=src_list)
        _print_dict(st)
        return 1 if any(str(err).startswith("fatal:") for err in st.get("errors", [])) else 0
    if args.cmd == "status":
        _print_dict(status())
        return 0
    if args.cmd == "migrate":
        _print_dict(migrate.import_legacy(days=args.days, first_day_cap=args.first_day_cap))
        return 0
    if args.cmd == "executor":
        _print_dict(executor.run_once(dry_run=args.dry_run))
        return 0
    if args.cmd == "linkedin-top":
        roles = [s.strip() for s in args.roles.split(",") if s.strip()] if args.roles else None
        locations = [s.strip() for s in args.locations.split(",") if s.strip()] if args.locations else None
        rows = linkedin_top.run_top(
            remote_only=True if args.remote else None,
            roles=roles,
            locations=locations,
            hours_old=args.hours,
            top_n=args.top,
        )
        if not rows:
            print("No jobs found.")
        else:
            for row in rows:
                print(
                    f"{row['rank']:>2}  {row['score']}  {row['tz']:<17}  "
                    f"{row['title']} — {row['company']} ({row['location']})  {row['url']}"
                )
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
