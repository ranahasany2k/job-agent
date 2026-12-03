"""Background and CLI job application executor with caps, pause/stop, and routing."""
from __future__ import annotations

import functools
import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable

from . import db, hunter_db, settings
from .apply import agent_apply, ats_apply, browser, caps, easy_apply, wellfound_apply
from .profile import load_profile

log = logging.getLogger("outreach.executor")

_DEFAULT_DATA_DIR = Path(settings.DATA_DIR)
_EXEC_LOCK = threading.Lock()
_COND = threading.Condition()
_STATE: dict = {
    "running": False,
    "paused": False,
    "dry_run": False,
    "last_error": None,
    "last_summary": None,
}
_STOP_EVENT: threading.Event | None = None
_THREAD: threading.Thread | None = None


def _make_browser_adapter(site: str, module, attr: str = "apply") -> Callable:
    @functools.wraps(getattr(module, attr))
    def _adapter(job: dict, app: dict, profile, dry_run: bool = False) -> dict:
        if site == "linkedin" and caps.kind_for(job) != "linkedin":
            return browser.outcome("needs_you", reason="easy_apply requires a linkedin.com URL")
        out = None
        try:
            with browser.open_context(site, headless=False) as (_ctx, page):
                out = getattr(module, attr)(page, job, app, profile, dry_run=dry_run)
        except Exception:
            if out is not None:
                return out
            raise
        return out

    return _adapter


_EASY_APPLY_ADAPTER = _make_browser_adapter("linkedin", easy_apply)
_EASY_APPLY_ADAPTER.engine_name = "easy_apply"
_WELLFOUND_ADAPTER = _make_browser_adapter("wellfound", wellfound_apply)
_WELLFOUND_ADAPTER.engine_name = "wellfound"


def _agent_adapter(job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    """agent_apply.apply, looked up at call time so it can be swapped in tests."""
    return agent_apply.apply(job, app, profile, dry_run)


_agent_adapter.engine_name = "agent"
_AGENT_ADAPTER = _agent_adapter


def _agent_fallback(job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    """ATS fallback to the agent; respects the agent pause/cap and tags the outcome engine='agent'."""
    if caps.agent_paused_today() or not caps.agent_allowed():
        return browser.outcome("failed", reason="unsupported_form (agent paused or capped today)")
    out = agent_apply.apply(job, app, profile, dry_run)
    if isinstance(out, dict):
        out = {**out, "engine": "agent"}
    return out


def _with_fallback(primary: Callable, fallback: Callable) -> Callable:
    """Run fallback only on failed/unsupported_form (a submit-touched result is never that status)."""

    def _run(job: dict, app: dict, profile, dry_run: bool = False) -> dict:
        out = primary(job, app, profile, dry_run)
        if (
            isinstance(out, dict)
            and out.get("status") == "failed"
            and (out.get("reason") or "").strip() == "unsupported_form"
        ):
            return fallback(job, app, profile, dry_run)
        return out

    return _run


_ATS_ENGINES = ("greenhouse", "lever", "ashby")
# Deterministic ATS engine; falls back to the agent only on failed/unsupported_form (Submit never clicked).
_ATS_ADAPTER = _with_fallback(_make_browser_adapter("generic", ats_apply), _agent_fallback)
_ATS_ADAPTER.engine_name = "ats"


def _workday_adapter(job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    return browser.outcome("needs_you", reason="account_required")


_workday_adapter.engine_name = "workday"


def _linkedin_external_adapter(job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    return browser.outcome(
        "needs_you",
        reason="linkedin_external: apply manually or paste the company apply URL",
    )


_linkedin_external_adapter.engine_name = "linkedin_external"


def engine_name(fn: Callable) -> str:
    """Name stored in applications.engine for a routed callable ('other' for unknown/test callables)."""
    known = (
        (_AGENT_ADAPTER, "agent"), (_ATS_ADAPTER, "ats"), (_EASY_APPLY_ADAPTER, "easy_apply"),
        (_WELLFOUND_ADAPTER, "wellfound"), (_workday_adapter, "workday"),
        (_linkedin_external_adapter, "linkedin_external"),
    )
    for ref, name in known:  # module globals looked up at call time (tests may swap them)
        if fn is ref:
            return name
    return str(getattr(fn, "engine_name", None) or "other")


def route(job: dict) -> Callable:
    """Return a unified callable fn(job, app, profile, dry_run) for this job."""
    apply_type = (job or {}).get("apply_type")
    if caps.kind_for(job) == "linkedin" and apply_type != "easy_apply":
        return _linkedin_external_adapter
    if apply_type == "easy_apply":
        return _EASY_APPLY_ADAPTER
    if apply_type == "wellfound":
        return _WELLFOUND_ADAPTER
    if apply_type == "ats":
        ats = ((job or {}).get("ats") or "").strip().lower()
        if ats in _ATS_ENGINES:
            return _ATS_ADAPTER
        if ats == "workday":
            return _workday_adapter
    return _AGENT_ADAPTER


ENGINE_LABELS = {
    "easy_apply": "LinkedIn Easy Apply",
    "ats": "ATS form",
    "agent": "AI agent",
    "wellfound": "Wellfound",
    "workday": "Workday (goes to Needs you)",
    "linkedin_external": "LinkedIn external (goes to Needs you)",
}


def ready_summary() -> dict:
    """Approved jobs the executor would process next, with the engine each one routes to."""
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, title, company, url, source, apply_type, ats FROM jobs "
            "WHERE status = 'approved' ORDER BY id"
        )]
    by_engine: dict[str, int] = {}
    for r in rows:
        eng = engine_name(route(r))
        r["engine"] = ENGINE_LABELS.get(eng, eng)
        by_engine[r["engine"]] = by_engine.get(r["engine"], 0) + 1
    return {"count": len(rows), "by_engine": by_engine, "jobs": rows}


def _approved_job_ids() -> list[int]:
    with db.connect() as c:
        rows = c.execute(
            """SELECT j.id AS job_id
               FROM jobs j
               JOIN applications a ON a.job_id = j.id
               LEFT JOIN (
                   SELECT item_id, MAX(id) AS approval_id, MAX(decided_at) AS decided_at
                   FROM approvals
                   WHERE item_type = 'job' AND decision = 'approved'
                   GROUP BY item_id
               ) ap ON ap.item_id = j.id
               WHERE j.status = 'approved'
               ORDER BY COALESCE(ap.decided_at, j.updated_at, a.created_at) ASC,
                        COALESCE(ap.approval_id, j.id) ASC,
                        j.id ASC"""
        ).fetchall()
    return [int(r["job_id"]) for r in rows]


def _wait_if_paused(stop_ev: threading.Event | None) -> None:
    with _COND:
        while _STATE["running"] and _STATE["paused"] and not (stop_ev is not None and stop_ev.is_set()):
            _COND.wait(timeout=0.2)


def _is_submit_touched_reason(reason: str | None) -> bool:
    """Terminal reasons: Submit was (or may have been) clicked. Includes agent_apply.AGENT_SUBMITTED_REASON."""
    r = (reason or "").strip()
    return (
        r == browser.UNCONFIRMED_REASON
        or r.startswith("submission state unknown")
        or r.startswith("interrupted")
        or r.startswith("APPLIED BUT DB WRITE FAILED")
    )


def _record_needs_you(job_id: int, reason: str, questions: list[dict], screenshot: str | None) -> None:
    ts = db.now()
    with db.connect() as c:
        if questions:
            for q in questions:
                c.execute(
                    "INSERT INTO needs_you(job_id, reason, question, field_type, options, created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        job_id,
                        reason,
                        q.get("question"),
                        q.get("field_type") or "text",
                        db.jdump(q.get("options") or []),
                        ts,
                    ),
                )
        else:
            c.execute(
                "INSERT INTO needs_you(job_id, reason, question, field_type, options, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (job_id, reason, None, None, None, ts),
            )
    app_fields: dict = {"status": "needs_you", "error": reason, "screenshot": screenshot}
    if _is_submit_touched_reason(reason):
        app_fields["submit_clicked_at"] = ts
    hunter_db.upsert_application(job_id, **app_fields)
    hunter_db.set_job_status(job_id, "needs_you", reason)


def _mark_failed(job_id: int, err: str, screenshot: str | None = None) -> None:
    msg = (err or "failed")[:300]
    try:
        hunter_db.upsert_application(job_id, status="failed", error=msg, screenshot=screenshot)
        hunter_db.set_job_status(job_id, "failed", msg)
    except Exception as exc:
        log.warning("failed to record failure for job %s: %s", job_id, exc)


def _sweep_interrupted() -> None:
    """Move any crash-interrupted 'applying' jobs to 'needs_you' without re-attempting."""
    reason = "interrupted: check manually if it was submitted"
    for job in hunter_db.jobs_by_status("applying"):
        jid = int(job["id"])
        app = hunter_db.get_application_by_job(jid)
        _record_needs_you(jid, reason, [], (app or {}).get("screenshot"))


def _record_real_applied(job_id: int, shot: str | None) -> bool:
    """Persist real 'applied' DB state with one retry; never mark failed/approved if DB fails."""
    last_exc: Exception | None = None
    for _attempt in range(2):
        try:
            ts = db.now()
            hunter_db.upsert_application(
                job_id, status="applied", error=None, screenshot=shot,
                submitted_at=ts, submit_clicked_at=ts,
            )
            hunter_db.set_job_status(job_id, "applied")
            return True
        except Exception as exc:
            last_exc = exc
    msg = f"APPLIED BUT DB WRITE FAILED job {job_id}: {last_exc}"
    log.error(msg)
    with _COND:
        _STATE["last_error"] = msg
    try:
        _record_needs_you(job_id, msg[:300], [], shot)
    except Exception:
        pass
    return False


def _lock_path() -> Path:
    if Path(settings.DATA_DIR) != _DEFAULT_DATA_DIR:
        return Path(settings.DATA_DIR) / "executor.lock"
    return Path(db.DB_PATH).parent / "executor.lock"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x00101000, False, pid)
        if not h:
            return ctypes.get_last_error() == 5
        try:
            return k32.WaitForSingleObject(h, 0) == 258
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _acquire_file_lock(lock_path: Path) -> int | None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
    for _ in range(3):
        try:
            fd = os.open(str(lock_path), flags)
            try:
                os.write(fd, str(os.getpid()).encode("utf-8"))
            except Exception:
                os.close(fd)
                raise
            return fd
        except FileExistsError:
            raw = ""
            for _wait in range(3):
                try:
                    raw = lock_path.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    return None
                if raw:
                    break
                time.sleep(0.02)
            if not raw:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                except FileNotFoundError:
                    continue
                except OSError:
                    return None
                if age <= 10.0:
                    return None
            try:
                holder_pid = int(raw)
            except ValueError:
                holder_pid = -1
            if holder_pid > 0 and _pid_alive(holder_pid):
                return None
            stale_tmp = lock_path.with_name(f".{lock_path.name}.stale.{os.getpid()}.{time.monotonic_ns()}")
            try:
                os.rename(lock_path, stale_tmp)
            except FileNotFoundError:
                continue
            except OSError:
                return None
            try:
                stale_tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return None


def _release_file_lock(fd: int, lock_path: Path) -> None:
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def _claim_or_skip_duplicate(
    job_id: int,
    company: str,
    title: str,
    location: str = "",
) -> tuple[bool, int | None]:
    """Atomically check duplicate role and claim job from 'approved' to 'applying'."""
    with db.connect() as c:
        dup_id = hunter_db.find_duplicate_role_job(
            job_id,
            company,
            title,
            ("applied", "applying"),
            location=location,
            include_submit_touched_needs_you=True,
        )
        if dup_id is not None:
            note = f"duplicate of job {dup_id}"
            ts = db.now()
            cur = c.execute(
                "UPDATE jobs SET status='skipped', status_note=?, updated_at=? WHERE id=? AND status='approved'",
                (note, ts, job_id),
            )
            if cur.rowcount == 1:
                c.execute(
                    "UPDATE applications SET status='skipped', error=?, updated_at=? WHERE job_id=?",
                    (note, ts, job_id),
                )
            return False, dup_id
        return hunter_db.claim_job_for_applying(job_id), None


def run_once(
    dry_run: bool = False,
    stop: threading.Event | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Process approved jobs oldest-first respecting daily caps, login pauses, and stop/pause."""
    summary = {
        "attempted": 0,
        "applied": 0,
        "needs_you": 0,
        "failed": 0,
        "skipped_cap": 0,
        "skipped_login": 0,
        "skipped_dry_run": 0,
        "agent_paused": False,
    }
    if not _EXEC_LOCK.acquire(blocking=False):
        return {**summary, "locked": True}
    lock_path = _lock_path()
    lock_fd: int | None = None
    try:
        lock_fd = _acquire_file_lock(lock_path)
        if lock_fd is None:
            return {**summary, "locked": True}

        _sweep_interrupted()
        profile = load_profile()
        linkedin_paused = False
        agent_stopped = False  # set on a Gemini quota error: skip the remaining agent jobs this run
        had_real_attempt = False

        for job_id in _approved_job_ids():
            _wait_if_paused(stop)
            if stop is not None and stop.is_set():
                break

            job = hunter_db.get_job(job_id)
            app = hunter_db.get_application_by_job(job_id)
            if not job or job.get("status") != "approved" or not app:
                continue

            kind = caps.kind_for(job)
            if not caps.allowed(kind):
                summary["skipped_cap"] += 1
                continue
            if linkedin_paused and kind == "linkedin":
                summary["skipped_login"] += 1
                continue

            engine = route(job)
            eng_name = engine_name(engine)
            if eng_name == "agent" and (agent_stopped or caps.agent_paused_today() or not caps.agent_allowed()):
                summary["skipped_cap"] += 1
                continue

            company = job.get("company") or ""
            title = job.get("title") or ""
            location = job.get("location") or ""

            # Fast pre-delay duplicate check so we don't sleep unnecessarily before skipping
            if hunter_db.find_duplicate_role_job(
                job_id,
                company,
                title,
                ("applied", "applying"),
                location=location,
                include_submit_touched_needs_you=True,
            ) is not None:
                _claim_or_skip_duplicate(job_id, company, title, location)
                continue

            if not dry_run and had_real_attempt:
                caps.human_delay(sleep=sleep)
                _wait_if_paused(stop)
                if stop is not None and stop.is_set():
                    break

            claimed, _dup_id = _claim_or_skip_duplicate(job_id, company, title, location)
            if not claimed:
                continue

            counted_attempt = False
            try:
                if not dry_run:
                    hunter_db.upsert_application(job_id, engine=eng_name)
                    attempts = int(app.get("attempts") or 0) + 1
                    hunter_db.upsert_application(job_id, attempts=attempts, status="applying")
                    summary["attempted"] += 1
                    counted_attempt = True
                    had_real_attempt = True

                out = engine(job, app, profile, dry_run)
                if not isinstance(out, dict) or out.get("status") not in browser.OUTCOME_STATUSES:
                    out = browser.outcome("failed", reason="invalid engine outcome")
                if not dry_run and out.get("engine") and out.get("engine") != eng_name:
                    hunter_db.upsert_application(job_id, engine=str(out["engine"])[:30])

                status = out["status"]
                shot = out.get("screenshot")
                raw_reason = (out.get("reason") or "").strip()
                if status == "failed" and raw_reason == "agent_quota":
                    # Gemini quota/rate limit: Submit was never clicked. Pause the agent today, put the job back.
                    try:
                        caps.pause_agent_today("agent_quota")
                    except Exception as exc:
                        log.warning("could not write agent pause file: %s", exc)
                    agent_stopped = True
                    summary["agent_paused"] = True
                    summary["skipped_cap"] += 1
                    with db.connect() as c:
                        c.execute(
                            "UPDATE jobs SET status='approved', updated_at=? WHERE id=? AND status='applying'",
                            (db.now(), job_id),
                        )
                    hunter_db.upsert_application(job_id, status="approved", error="agent_quota",
                                                 engine=str(out.get("engine") or eng_name)[:30])
                    continue
                if dry_run and status == "needs_you" and (
                    raw_reason.startswith("dry run not supported")
                    or raw_reason.startswith("linkedin_external")
                    or raw_reason == "agent_unavailable"
                ):
                    with db.connect() as c:
                        c.execute(
                            "UPDATE jobs SET status='approved', updated_at=? WHERE id=? AND status='applying'",
                            (db.now(), job_id),
                        )
                    summary["skipped_dry_run"] += 1
                    continue

                if dry_run:
                    attempts = int(app.get("attempts") or 0) + 1
                    hunter_db.upsert_application(
                        job_id, attempts=attempts, status="applying", engine=str(out.get("engine") or eng_name)[:30]
                    )
                    summary["attempted"] += 1
                    counted_attempt = True

                if status == "applied":
                    if dry_run or out.get("reason") == "dry_run":
                        hunter_db.upsert_application(job_id, status="dry_run_ok", error=None, screenshot=shot)
                        hunter_db.set_job_status(job_id, "approved", "dry_run_ok")
                    else:
                        if _record_real_applied(job_id, shot):
                            summary["applied"] += 1
                        else:
                            summary["needs_you"] += 1
                elif status == "needs_you":
                    reason = (out.get("reason") or "needs_you")[:300]
                    _record_needs_you(job_id, reason, list(out.get("questions") or []), shot)
                    summary["needs_you"] += 1
                elif status == "login_required":
                    _record_needs_you(job_id, "login", [], shot)
                    summary["needs_you"] += 1
                    if kind == "linkedin":
                        linkedin_paused = True
                else:
                    _mark_failed(job_id, out.get("reason") or "failed", shot)
                    summary["failed"] += 1
            except Exception as exc:
                if not counted_attempt:
                    summary["attempted"] += 1
                _mark_failed(job_id, f"{type(exc).__name__}: {exc}")
                summary["failed"] += 1

        return summary
    finally:
        if lock_fd is not None:
            _release_file_lock(lock_fd, lock_path)
        _EXEC_LOCK.release()


def _worker(dry_run: bool, stop_ev: threading.Event) -> None:
    try:
        # Brief grace window so immediate status/pause checks after start() observe running=True.
        stop_ev.wait(0.2)
        _wait_if_paused(stop_ev)
        if not stop_ev.is_set():
            summary = run_once(dry_run=dry_run, stop=stop_ev, sleep=stop_ev.wait)
            with _COND:
                _STATE["last_summary"] = summary
    except Exception as exc:
        with _COND:
            _STATE["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        with _COND:
            if _STOP_EVENT is stop_ev:
                _STATE["running"] = False
                _STATE["paused"] = False
                _COND.notify_all()


def start(dry_run: bool = False) -> None:
    """Start the background executor thread if not already running (one at a time)."""
    global _STOP_EVENT, _THREAD
    with _COND:
        if _STATE["running"] and _THREAD is not None and _THREAD.is_alive():
            if _STATE["paused"]:
                _STATE["paused"] = False
                _COND.notify_all()
            return
        stop_ev = threading.Event()
        _STOP_EVENT = stop_ev
        _STATE["running"] = True
        _STATE["paused"] = False
        _STATE["dry_run"] = bool(dry_run)
        _STATE["last_error"] = None
        t = threading.Thread(target=_worker, args=(bool(dry_run), stop_ev), daemon=True)
        _THREAD = t
        t.start()


def pause() -> None:
    """Pause the running executor between jobs."""
    with _COND:
        _STATE["paused"] = True
        _COND.notify_all()


def stop() -> None:
    """Signal the running executor to stop and wait briefly for clean shutdown."""
    with _COND:
        if _STOP_EVENT is not None:
            _STOP_EVENT.set()
        _STATE["paused"] = False
        thread = _THREAD
        _COND.notify_all()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=2.0)
    with _COND:
        if thread is None or not thread.is_alive():
            _STATE["running"] = False
            _STATE["paused"] = False
            _COND.notify_all()


def state() -> dict:
    """Return current executor state snapshot."""
    with _COND:
        return dict(_STATE)
