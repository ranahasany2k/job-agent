"""Offline unit tests for executor, router, and CLI wiring."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from outreach import db, executor, hunter, hunter_db, queue, settings
from outreach.apply import agent_apply, caps, easy_apply, wellfound_apply
from tests.helpers import fake_profile


def _seed_approved_job(
    url: str,
    *,
    apply_type: str = "easy_apply",
    ats: str | None = None,
    status: str = "approved",
    company: str = "Acme",
    title: str = "AI Engineer",
    cover_letter: str = "Cover letter body.",
    cv_pdf: str | None = None,
    cv_docx: str | None = "cv.docx",
    with_app: bool = True,
    via_queue: bool = False,
) -> int:
    jid, _ = hunter_db.upsert_job({
        "source": "test",
        "url": url,
        "company": company,
        "title": title,
        "location": "Remote",
        "apply_type": apply_type,
        "ats": ats,
    })
    if via_queue and status == "approved":
        hunter_db.set_job_status(jid, "awaiting_approval")
        hunter_db.upsert_application(jid, cv_pdf=cv_pdf, cv_docx=cv_docx, cover_letter=cover_letter, status="awaiting_approval")
        queue.approve("job", jid)
    else:
        hunter_db.set_job_status(jid, status)
        if with_app:
            hunter_db.upsert_application(jid, cv_pdf=cv_pdf, cv_docx=cv_docx, cover_letter=cover_letter, status=status)
    return jid


def test_cap_hit_keeps_rest_approved(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    jids = [
        _seed_approved_job(f"https://www.linkedin.com/jobs/view/{100 + i}", company=f"Co{i}")
        for i in range(17)
    ]

    called: list[int] = []

    def fake_engine(job, app, profile, dry_run):
        called.append(job["id"])
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)

    summary = executor.run_once(dry_run=False, sleep=lambda _: None)

    assert summary["attempted"] == 15
    assert summary["applied"] == 15
    assert summary["skipped_cap"] == 2
    assert summary["failed"] == 0
    assert len(called) == 15
    assert caps.applies_today("linkedin") == 15
    assert len(hunter_db.jobs_by_status("applied")) == 15
    assert len(hunter_db.jobs_by_status("approved")) == 2
    assert len(hunter_db.jobs_by_status("failed")) == 0
    assert [j["id"] for j in hunter_db.jobs_by_status("approved")] == jids[15:]


def test_login_required_pauses_linkedin_only(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    li1 = _seed_approved_job("https://www.linkedin.com/jobs/view/1", apply_type="easy_apply", company="LI1")
    li2 = _seed_approved_job("https://www.linkedin.com/jobs/view/2", apply_type="easy_apply", company="LI2")
    gh1 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/3", apply_type="ats", ats="greenhouse", company="GH1")

    attempted_urls: list[str] = []

    def fake_engine(job, app, profile, dry_run):
        attempted_urls.append(job["url"])
        if "linkedin.com" in job["url"]:
            return {"status": "login_required", "reason": "login wall", "questions": [], "screenshot": "s1.png"}
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": "s2.png"}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)

    summary = executor.run_once(dry_run=False, sleep=lambda _: None)

    assert attempted_urls == ["https://www.linkedin.com/jobs/view/1", "https://boards.greenhouse.io/acme/jobs/3"]
    assert summary["attempted"] == 2
    assert summary["applied"] == 1
    assert summary["needs_you"] == 1
    assert summary["skipped_login"] == 1

    assert hunter_db.get_job(li1)["status"] == "needs_you"
    assert hunter_db.get_job(li2)["status"] == "approved"
    assert hunter_db.get_job(gh1)["status"] == "applied"

    with db.connect() as c:
        ny = c.execute("SELECT * FROM needs_you WHERE job_id=?", (li1,)).fetchall()
    assert len(ny) == 1
    assert ny[0]["reason"] == "login"
    assert ny[0]["question"] is None


def test_needs_you_records_questions(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    jid = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/10", apply_type="ats", ats="greenhouse")
    jid_no_q = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/11", apply_type="ats", ats="greenhouse", company="Beta")

    def fake_engine(job, app, profile, dry_run):
        if job["id"] == jid:
            return {
                "status": "needs_you",
                "reason": "missing_answer",
                "questions": [
                    {"question": "Years of Rust?", "field_type": "number", "options": []},
                    {"question": "Need visa?", "field_type": "select", "options": ["Yes", "No"]},
                ],
                "screenshot": "ny.png",
            }
        return {"status": "needs_you", "reason": "captcha", "questions": [], "screenshot": "cap.png"}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)

    summary = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert summary["needs_you"] == 2
    assert hunter_db.get_job(jid)["status"] == "needs_you"
    assert hunter_db.get_application_by_job(jid)["screenshot"] == "ny.png"

    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM needs_you WHERE job_id=? ORDER BY id", (jid,)).fetchall()]
        rows_no_q = [dict(r) for r in c.execute("SELECT * FROM needs_you WHERE job_id=?", (jid_no_q,)).fetchall()]

    assert len(rows) == 2
    assert [r["question"] for r in rows] == ["Years of Rust?", "Need visa?"]
    assert rows[1]["field_type"] == "select"
    assert json.loads(rows[1]["options"]) == ["Yes", "No"]

    assert len(rows_no_q) == 1
    assert rows_no_q[0]["reason"] == "captcha"
    assert rows_no_q[0]["question"] is None


def test_only_approved_attempted_and_oldest_first(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    _seed_approved_job("https://acme.example/awaiting", status="awaiting_approval", company="Awaiting")
    _seed_approved_job("https://acme.example/new", status="new", company="NewCo")
    _seed_approved_job("https://acme.example/rejected", status="rejected", company="RejCo")
    _seed_approved_job("https://acme.example/noapp", status="approved", company="NoApp", with_app=False)
    j_first = _seed_approved_job("https://acme.example/first", status="approved", company="First", via_queue=True)
    j_second = _seed_approved_job("https://acme.example/second", status="approved", company="Second", via_queue=True)

    seen: list[int] = []

    def fake_engine(job, app, profile, dry_run):
        seen.append(job["id"])
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)
    summary = executor.run_once(dry_run=False, sleep=lambda _: None)

    assert seen == [j_first, j_second]
    assert summary["attempted"] == 2
    assert summary["applied"] == 2


def test_router():
    fn_easy = executor.route({"apply_type": "easy_apply"})
    fn_wf = executor.route({"apply_type": "wellfound"})
    fn_ats = executor.route({"apply_type": "ats", "ats": "greenhouse"})
    fn_ext = executor.route({"apply_type": "external"})
    fn_none = executor.route({"apply_type": None})

    assert getattr(fn_easy, "__wrapped__", fn_easy) is easy_apply.apply
    assert getattr(fn_wf, "__wrapped__", fn_wf) is wellfound_apply.apply
    assert fn_ats is executor._ATS_ADAPTER  # Task 4: known ATS now routed to deterministic engine
    assert fn_ext is executor._AGENT_ADAPTER
    assert fn_none is executor._AGENT_ADAPTER


def test_dry_run_never_sets_applied_and_leaves_approved(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    jid = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/99", apply_type="ats", ats="greenhouse")
    sleeps: list[float] = []

    def fake_engine(job, app, profile, dry_run):
        assert dry_run is True
        return {"status": "applied", "reason": "dry_run", "questions": [], "screenshot": "dry.png"}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)
    summary = executor.run_once(dry_run=True, sleep=sleeps.append)

    assert summary["attempted"] == 1
    assert summary["applied"] == 0
    assert sleeps == []
    assert hunter_db.get_job(jid)["status"] == "approved"
    app = hunter_db.get_application_by_job(jid)
    assert app["status"] == "dry_run_ok"
    assert app["submitted_at"] is None
    assert app["screenshot"] == "dry.png"
    assert caps.applies_today("other") == 0


def test_engine_exception_marks_failed_and_continues(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    j1 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/1", apply_type="ats", company="Boom")
    j2 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/2", apply_type="ats", company="Good")

    def fake_engine(job, app, profile, dry_run):
        if job["id"] == j1:
            raise RuntimeError("browser crashed")
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)
    summary = executor.run_once(dry_run=False, sleep=lambda _: None)

    assert summary["attempted"] == 2
    assert summary["failed"] == 1
    assert summary["applied"] == 1
    assert hunter_db.get_job(j1)["status"] == "failed"
    assert "RuntimeError: browser crashed" in (hunter_db.get_application_by_job(j1)["error"] or "")
    assert hunter_db.get_job(j2)["status"] == "applied"


def test_stop_event_breaks_loop(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    j1 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/1", apply_type="ats", company="One")
    j2 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/2", apply_type="ats", company="Two")
    stop_ev = threading.Event()

    def fake_engine(job, app, profile, dry_run):
        stop_ev.set()
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)
    summary = executor.run_once(dry_run=False, stop=stop_ev, sleep=lambda _: None)

    assert summary["attempted"] == 1
    assert summary["applied"] == 1
    assert hunter_db.get_job(j1)["status"] == "applied"
    assert hunter_db.get_job(j2)["status"] == "approved"






def test_hunter_cli_executor_calls_run_once(tmp_db, monkeypatch, capsys):
    called: list[bool] = []

    def fake_run_once(dry_run=False, **kw):
        called.append(bool(dry_run))
        return {"attempted": 1, "applied": 0, "needs_you": 0, "failed": 0, "skipped_cap": 0, "skipped_login": 0}

    monkeypatch.setattr(executor, "run_once", fake_run_once)
    rc = hunter.main(["executor", "--dry-run"])
    assert rc == 0
    assert called == [True]
    out = capsys.readouterr().out
    assert "attempted: 1" in out


def test_executor_background_start_pause_stop(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    _seed_approved_job("https://boards.greenhouse.io/acme/jobs/1", apply_type="ats", company="C1")
    _seed_approved_job("https://boards.greenhouse.io/acme/jobs/2", apply_type="ats", company="C2")

    first_started = threading.Event()

    def slow_engine(job, app, profile, dry_run):
        first_started.set()
        time.sleep(0.05)
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: slow_engine)
    monkeypatch.setattr(caps, "human_delay", lambda **kw: 0.0)

    executor.start(dry_run=False)
    assert executor.state()["running"] is True
    assert first_started.wait(timeout=2.0)
    executor.pause()
    assert executor.state()["paused"] is True
    executor.stop()
    assert executor.state()["running"] is False


def test_open_context_session_rules(tmp_path, monkeypatch):
    from contextlib import contextmanager
    import sys
    import types
    from outreach.apply import browser

    monkeypatch.setattr(settings, "SESSIONS_DIR", tmp_path)
    (tmp_path / "linkedin.json").write_text("{}", encoding="utf-8")
    (tmp_path / "generic.json").write_text("{}", encoding="utf-8")

    seen_kwargs: list[dict] = []

    class FakeBrowser:
        def new_context(self, **kw):
            seen_kwargs.append(kw)
            return types.SimpleNamespace(new_page=lambda: "PAGE", close=lambda: None)

        def close(self):
            pass

    @contextmanager
    def fake_sync_pw():
        yield types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda **kw: FakeBrowser()))

    fake_mod = types.SimpleNamespace(sync_playwright=fake_sync_pw)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_mod)

    with browser.open_context("linkedin", headless=True) as (_ctx, page):
        assert page == "PAGE"
    with browser.open_context("generic", headless=True) as (_ctx, page):
        assert page == "PAGE"
    with browser.open_context("wellfound", headless=True) as (_ctx, page):
        assert page == "PAGE"

    assert seen_kwargs[0]["storage_state"] == str(tmp_path / "linkedin.json")
    assert "storage_state" not in seen_kwargs[1]
    assert "storage_state" not in seen_kwargs[2]


def test_db_write_failure_after_real_applied_retries_and_never_marks_failed(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    jid1 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/501", apply_type="ats", company="RetryCo")
    jid2 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/502", apply_type="ats", company="FailWriteCo")

    monkeypatch.setattr(
        executor,
        "route",
        lambda job: (lambda j, a, p, dry_run: {"status": "applied", "reason": "submitted", "questions": [], "screenshot": "ok.png"}),
    )

    real_upsert = hunter_db.upsert_application
    calls = {"jid1": 0, "jid2": 0}

    def flaky_upsert(job_id, **fields):
        if fields.get("status") == "applied":
            if job_id == jid1:
                calls["jid1"] += 1
                if calls["jid1"] == 1:
                    raise RuntimeError("transient sqlite lock")
            elif job_id == jid2:
                calls["jid2"] += 1
                raise RuntimeError("disk full")
        return real_upsert(job_id, **fields)

    monkeypatch.setattr(hunter_db, "upsert_application", flaky_upsert)
    summary = executor.run_once(dry_run=False, sleep=lambda _: None)

    assert calls["jid1"] == 2
    assert calls["jid2"] == 2
    assert hunter_db.get_job(jid1)["status"] == "applied"
    assert hunter_db.get_job(jid2)["status"] not in ("failed", "approved")
    assert summary["failed"] == 0
    err = executor.state()["last_error"] or ""
    assert f"APPLIED BUT DB WRITE FAILED job {jid2}:" in err
    assert "disk full" in err


def test_startup_sweep_marks_applying_jobs_needs_you_and_skips_engine(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    stale_jid = _seed_approved_job(
        "https://boards.greenhouse.io/acme/jobs/601", apply_type="ats", status="applying", company="CrashCo"
    )
    ok_jid = _seed_approved_job(
        "https://boards.greenhouse.io/acme/jobs/602", apply_type="ats", status="approved", company="OkCo"
    )

    called: list[int] = []

    def fake_engine(job, app, profile, dry_run):
        called.append(job["id"])
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)
    summary = executor.run_once(dry_run=False, sleep=lambda _: None)

    assert called == [ok_jid]
    assert stale_jid not in called
    assert summary["attempted"] == 1
    assert hunter_db.get_job(stale_jid)["status"] == "needs_you"
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM needs_you WHERE job_id=?", (stale_jid,)).fetchall()]
    assert len(rows) == 1
    assert rows[0]["reason"] == "interrupted: check manually if it was submitted"
    assert rows[0]["question"] is None


def test_start_stop_interrupts_slow_delay_and_restart_works(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    j1 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/701", apply_type="ats", company="Slow1")
    j2 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/702", apply_type="ats", company="Slow2")

    in_delay = threading.Event()
    called: list[int] = []

    def fake_engine(job, app, profile, dry_run):
        called.append(job["id"])
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    def slow_delay(*, sleep=time.sleep, **kw):
        in_delay.set()
        sleep(30.0)
        return 30.0

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)
    monkeypatch.setattr(caps, "human_delay", slow_delay)

    executor.start(dry_run=False)
    assert in_delay.wait(timeout=2.0), "worker never reached human_delay"
    t0 = time.monotonic()
    executor.stop()
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert executor.state()["running"] is False
    assert hunter_db.get_job(j1)["status"] == "applied"
    assert hunter_db.get_job(j2)["status"] == "approved"

    # Restart after previous thread ended
    monkeypatch.setattr(caps, "human_delay", lambda **kw: 0.0)
    done = threading.Event()

    def fast_engine(job, app, profile, dry_run):
        called.append(job["id"])
        done.set()
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fast_engine)
    executor.start(dry_run=False)
    assert done.wait(timeout=2.0), "restarted worker did not run"
    executor.stop()
    assert executor.state()["running"] is False
    assert hunter_db.get_job(j2)["status"] == "applied"


def test_dry_run_guard_when_engine_returns_submitted(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    jid = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/801", apply_type="ats")

    monkeypatch.setattr(
        executor,
        "route",
        lambda job: (lambda j, a, p, dry_run: {"status": "applied", "reason": "submitted", "questions": [], "screenshot": "g.png"}),
    )

    summary = executor.run_once(dry_run=True, sleep=lambda _: None)
    assert summary["applied"] == 0
    assert hunter_db.get_job(jid)["status"] == "approved"
    assert hunter_db.get_application_by_job(jid)["status"] == "dry_run_ok"




def test_unconfirmed_never_requeued(tmp_db, monkeypatch):
    from outreach.apply import browser

    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    jid = _seed_approved_job("https://www.linkedin.com/jobs/view/901", apply_type="easy_apply", company="UncCo")

    calls: list[int] = []

    def fake_engine(job, app, profile, dry_run):
        calls.append(job["id"])
        return browser.outcome("needs_you", reason=browser.UNCONFIRMED_REASON, screenshot="unc.png")

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)

    s1 = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert s1["attempted"] == 1
    assert s1["needs_you"] == 1
    assert hunter_db.get_job(jid)["status"] == "needs_you"
    assert hunter_db.get_application_by_job(jid)["submit_clicked_at"] is not None
    with db.connect() as c:
        ny = c.execute("SELECT reason FROM needs_you WHERE job_id=?", (jid,)).fetchone()
    assert ny["reason"] == "submitted? check manually"

    s2 = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert s2["attempted"] == 0
    assert calls == [jid]


def test_route_linkedin_non_easy_apply_returns_needs_you_without_browser(monkeypatch):
    from outreach.apply import browser

    def fail_browser(*a, **kw):
        raise AssertionError("must not open browser")

    def fail_subproc(*a, **kw):
        raise AssertionError("must not run subprocess")

    monkeypatch.setattr(browser, "open_context", fail_browser)
    monkeypatch.setattr(subprocess, "run", fail_subproc)

    for url in (
        "https://www.linkedin.com/jobs/view/12345/",
        "https://linkedin.com/jobs/view/12345/",
        "https://uk.linkedin.com/jobs/view/12345/",
    ):
        for apply_type in ("external", "ats", None):
            fn = executor.route({"url": url, "apply_type": apply_type})
            out = fn({"id": 1, "url": url, "apply_type": apply_type}, {}, fake_profile(), False)
            assert out["status"] == "needs_you"
            assert out["reason"] == "linkedin_external: apply manually or paste the company apply URL"

    # Also easy_apply adapter must refuse non-linkedin hosts without launching Playwright
    fn_ea = executor.route({"url": "https://www.indeed.com/viewjob?jk=9", "apply_type": "easy_apply"})
    out_ea = fn_ea({"id": 2, "url": "https://www.indeed.com/viewjob?jk=9", "apply_type": "easy_apply"}, {}, fake_profile(), False)
    assert out_ea["status"] == "needs_you"


def test_atomic_claim_skips_when_already_claimed(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    j1 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/911", apply_type="ats", company="Claim1")
    j2 = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/912", apply_type="ats", company="Claim2")

    assert hunter_db.claim_job_for_applying(j1) is True
    assert hunter_db.claim_job_for_applying(j1) is False
    # Reset j1 back to approved and simulate concurrent status change during run_once
    hunter_db.set_job_status(j1, "approved")

    called: list[int] = []

    def fake_engine(job, app, profile, dry_run):
        called.append(job["id"])
        # While handling the first job, another worker grabs the other one
        # (order-independent: run_once may pick either job first).
        other = j2 if job["id"] == j1 else j1
        hunter_db.claim_job_for_applying(other)
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)
    monkeypatch.setattr(caps, "human_delay", lambda **kw: 0.0)

    summary = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert len(called) == 1
    assert summary["attempted"] == 1
    other = j2 if called[0] == j1 else j1
    assert hunter_db.get_job(other)["status"] == "applying"


def test_single_instance_lock_blocks_concurrent_and_recovers_stale(tmp_db, tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    lock_file = tmp_path / "executor.lock"

    stale_jid = _seed_approved_job(
        "https://boards.greenhouse.io/acme/jobs/921", apply_type="ats", status="applying", company="StaleCo"
    )
    ok_jid = _seed_approved_job(
        "https://boards.greenhouse.io/acme/jobs/922", apply_type="ats", status="approved", company="LockOkCo"
    )

    called: list[int] = []

    def fake_engine(job, app, profile, dry_run):
        called.append(job["id"])
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)

    # 1) Live PID in executor.lock -> locked=True, sweep does NOT run, engine does NOT run, lock untouched
    lock_file.write_text(str(os.getpid()), encoding="utf-8")
    blocked = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert blocked.get("locked") is True
    assert blocked["attempted"] == 0
    assert called == []
    assert hunter_db.get_job(stale_jid)["status"] == "applying"
    assert hunter_db.get_job(ok_jid)["status"] == "approved"
    assert lock_file.exists()

    # 2) Dead PID in executor.lock -> stale lock reclaimed, sweep runs, ok_jid runs, lock removed on exit
    lock_file.write_text("999999", encoding="utf-8")
    summary = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert not summary.get("locked")
    assert called == [ok_jid]
    assert hunter_db.get_job(stale_jid)["status"] == "needs_you"
    assert hunter_db.get_job(ok_jid)["status"] == "applied"
    assert not lock_file.exists()




def test_duplicate_role_across_sources_skipped_at_claim_time(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    j1 = _seed_approved_job(
        "https://www.linkedin.com/jobs/view/941",
        apply_type="easy_apply",
        company="Acme AI",
        title="ML Engineer",
        status="approved",
    )
    with db.connect() as c:
        c.execute("UPDATE jobs SET location=? WHERE id=?", ("Dubai, UAE", j1))
    j2_id, _ = hunter_db.upsert_job({
        "source": "ats:greenhouse",
        "url": "https://boards.greenhouse.io/acme/jobs/942",
        "company": "ACME  AI",
        "title": "ML  Engineer",
        "location": "Dubai, UAE",
        "apply_type": "ats",
        "ats": "greenhouse",
    })
    hunter_db.set_job_status(j2_id, "approved")
    hunter_db.upsert_application(j2_id, cv_docx="cv.docx", cover_letter="Cover.", status="approved")

    called: list[int] = []

    def fake_engine(job, app, profile, dry_run):
        called.append(job["id"])
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)
    monkeypatch.setattr(caps, "human_delay", lambda **kw: 0.0)

    summary = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert called == [j1]
    assert hunter_db.get_job(j1)["status"] == "applied"
    j2_row = hunter_db.get_job(j2_id)
    assert j2_row["status"] == "skipped"
    assert j2_row["status_note"] == f"duplicate of job {j1}"


def test_post_submit_captcha_sets_submit_clicked_at_and_is_terminal(tmp_db, monkeypatch):
    from outreach import dashboard

    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    jid = _seed_approved_job("https://www.linkedin.com/jobs/view/951", apply_type="easy_apply", company="CapCo")

    monkeypatch.setattr(
        executor,
        "route",
        lambda job: (lambda j, a, p, dry_run: {"status": "needs_you", "reason": "submission state unknown: captcha", "questions": [], "screenshot": "c.png"}),
    )

    summary = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert summary["needs_you"] == 1
    assert hunter_db.get_job(jid)["status"] == "needs_you"
    assert hunter_db.get_application_by_job(jid)["submit_clicked_at"] is not None
    assert executor._is_submit_touched_reason("submission state unknown: captcha") is True
    assert dashboard._is_retryable_needs_you("submission state unknown: captcha") is False
    assert dashboard._is_retryable_needs_you("captcha") is True

    with db.connect() as c:
        nid = int(c.execute("SELECT id FROM needs_you WHERE job_id=?", (jid,)).fetchone()["id"])
    client = dashboard.app.test_client()
    assert client.post(f"/needs_you/{nid}/answer", data={"csrf": dashboard.CSRF, "answer": "done"}).status_code == 400
    assert hunter_db.get_job(jid)["status"] == "needs_you"




def test_dry_run_skips_unsupported_without_needs_you_or_db_writes(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")  # agent engine unavailable -> dry run skips it
    j_ats = _seed_approved_job(
        "https://boards.greenhouse.io/acme/jobs/961",
        apply_type="ats",
        company="DryAts",
        title="ML",
    )
    j_li = _seed_approved_job(
        "https://www.linkedin.com/jobs/view/962",
        apply_type="external",
        company="DryLi",
        title="AI",
    )
    app_ats_before = hunter_db.get_application_by_job(j_ats)
    app_li_before = hunter_db.get_application_by_job(j_li)

    summary = executor.run_once(dry_run=True, sleep=lambda _: None)
    assert summary["skipped_dry_run"] == 2
    assert summary["needs_you"] == 0
    assert summary["attempted"] == 0

    assert hunter_db.get_job(j_ats)["status"] == "approved"
    assert hunter_db.get_job(j_li)["status"] == "approved"
    assert hunter_db.get_application_by_job(j_ats) == app_ats_before
    assert hunter_db.get_application_by_job(j_li) == app_li_before
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM needs_you").fetchone()[0] == 0

    # Real (non-dry) run keeps current behaviour for linkedin_external
    summary_real = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert summary_real["needs_you"] >= 1
    assert hunter_db.get_job(j_li)["status"] == "needs_you"


def test_duplicate_check_submit_touched_needs_you_and_location_rules(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())

    # 1) needs_you with submit_clicked_at NOT NULL -> duplicate
    j_ny_clicked = _seed_approved_job(
        "https://www.linkedin.com/jobs/view/971",
        company="DupClicked",
        title="Backend Eng",
        status="needs_you",
    )
    hunter_db.upsert_application(j_ny_clicked, status="needs_you", submit_clicked_at=db.now())
    j_dup_of_clicked, _ = hunter_db.upsert_job({
        "source": "ats:greenhouse",
        "url": "https://boards.greenhouse.io/dupclicked/jobs/972",
        "company": "DupClicked",
        "title": "Backend Eng",
        "location": "",
        "apply_type": "ats",
    })
    hunter_db.set_job_status(j_dup_of_clicked, "approved")
    hunter_db.upsert_application(j_dup_of_clicked, cv_docx="cv.docx", cover_letter="Cover.", status="approved")

    # 2) needs_you with submit_clicked_at IS NULL -> NOT duplicate
    j_ny_unclicked = _seed_approved_job(
        "https://www.linkedin.com/jobs/view/973",
        company="NoClickCo",
        title="Data Eng",
        status="needs_you",
    )
    hunter_db.upsert_application(j_ny_unclicked, status="needs_you")
    j_not_dup, _ = hunter_db.upsert_job({
        "source": "ats:greenhouse",
        "url": "https://boards.greenhouse.io/noclick/jobs/974",
        "company": "NoClickCo",
        "title": "Data Eng",
        "location": "",
        "apply_type": "ats",
    })
    hunter_db.set_job_status(j_not_dup, "approved")
    hunter_db.upsert_application(j_not_dup, cv_docx="cv.docx", cover_letter="Cover.", status="approved")

    # 3) applied in Dubai, UAE vs approved in New York, NY -> different non-empty locations -> NOT duplicate
    j_dubai, _ = hunter_db.upsert_job({
        "source": "linkedin_alerts",
        "url": "https://www.linkedin.com/jobs/view/975",
        "company": "GeoCo",
        "title": "Platform Eng",
        "location": "Dubai, UAE",
        "apply_type": "easy_apply",
    })
    hunter_db.set_job_status(j_dubai, "applied")
    hunter_db.upsert_application(j_dubai, cv_docx="cv.docx", cover_letter="Cover.", status="applied")

    j_ny, _ = hunter_db.upsert_job({
        "source": "ats:greenhouse",
        "url": "https://boards.greenhouse.io/geoco/jobs/976",
        "company": "GeoCo",
        "title": "Platform Eng",
        "location": "New York, NY",
        "apply_type": "ats",
    })
    hunter_db.set_job_status(j_ny, "approved")
    hunter_db.upsert_application(j_ny, cv_docx="cv.docx", cover_letter="Cover.", status="approved")

    # 4) applied in London, UK vs approved with empty location -> IS duplicate
    j_london, _ = hunter_db.upsert_job({
        "source": "linkedin_alerts",
        "url": "https://www.linkedin.com/jobs/view/977",
        "company": "BlankLocCo",
        "title": "Systems Eng",
        "location": "London, UK",
        "apply_type": "easy_apply",
    })
    hunter_db.set_job_status(j_london, "applied")
    hunter_db.upsert_application(j_london, cv_docx="cv.docx", cover_letter="Cover.", status="applied")

    j_blank_loc, _ = hunter_db.upsert_job({
        "source": "ats:greenhouse",
        "url": "https://boards.greenhouse.io/blankloc/jobs/978",
        "company": "BlankLocCo",
        "title": "Systems Eng",
        "location": "",
        "apply_type": "ats",
    })
    hunter_db.set_job_status(j_blank_loc, "approved")
    hunter_db.upsert_application(j_blank_loc, cv_docx="cv.docx", cover_letter="Cover.", status="approved")

    called: list[int] = []

    def fake_engine(job, app, profile, dry_run):
        called.append(job["id"])
        return {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None}

    monkeypatch.setattr(executor, "route", lambda job: fake_engine)
    monkeypatch.setattr(caps, "human_delay", lambda **kw: 0.0)

    executor.run_once(dry_run=False, sleep=lambda _: None)

    assert hunter_db.get_job(j_dup_of_clicked)["status"] == "skipped"
    assert hunter_db.get_job(j_dup_of_clicked)["status_note"] == f"duplicate of job {j_ny_clicked}"
    assert hunter_db.get_job(j_blank_loc)["status"] == "skipped"
    assert hunter_db.get_job(j_blank_loc)["status_note"] == f"duplicate of job {j_london}"

    assert j_not_dup in called
    assert j_ny in called
    assert hunter_db.get_job(j_not_dup)["status"] == "applied"
    assert hunter_db.get_job(j_ny)["status"] == "applied"


def test_record_real_applied_false_counts_needs_you_not_applied(tmp_db, monkeypatch):
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    jid = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/981", apply_type="ats", company="DbFailCo")

    monkeypatch.setattr(
        executor,
        "route",
        lambda job: (lambda j, a, p, dry_run: {"status": "applied", "reason": "submitted", "questions": [], "screenshot": "s.png"}),
    )

    real_upsert = hunter_db.upsert_application

    def fail_applied(job_id, **fields):
        if fields.get("status") == "applied":
            raise RuntimeError("sqlite busy")
        return real_upsert(job_id, **fields)

    monkeypatch.setattr(hunter_db, "upsert_application", fail_applied)
    summary = executor.run_once(dry_run=False, sleep=lambda _: None)

    assert summary["applied"] == 0
    assert summary["needs_you"] == 1
    assert hunter_db.get_job(jid)["status"] == "needs_you"


def test_empty_lock_file_blocks_until_older_than_10_seconds(tmp_db, tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    lock_file = tmp_path / "executor.lock"
    jid = _seed_approved_job("https://boards.greenhouse.io/acme/jobs/991", apply_type="ats", company="EmptyLockCo")

    called: list[int] = []
    monkeypatch.setattr(
        executor,
        "route",
        lambda job: (lambda j, a, p, dry_run: (called.append(j["id"]), {"status": "applied", "reason": "submitted", "questions": [], "screenshot": None})[1]),
    )

    # Fresh empty lock file -> treated as locked
    lock_file.write_text("", encoding="utf-8")
    blocked = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert blocked.get("locked") is True
    assert blocked["attempted"] == 0
    assert called == []
    assert lock_file.exists()

    # Empty lock file older than 10 seconds -> reclaimed
    old_ts = time.time() - 15.0
    os.utime(lock_file, (old_ts, old_ts))
    summary = executor.run_once(dry_run=False, sleep=lambda _: None)
    assert not summary.get("locked")
    assert called == [jid]
    assert hunter_db.get_job(jid)["status"] == "applied"
    assert not lock_file.exists()
