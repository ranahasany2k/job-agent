"""Offline tests for follow-ups, per-company email rules, mailer enforcement, and nightly job emails."""
from __future__ import annotations

import smtplib
from datetime import date, datetime, timedelta, timezone

import pytest

from outreach import agents, db, followups, hunter, hunter_db, jobs, mailer, tailor as tailor_mod
from tests.helpers import fake_profile


def _seed_company(name: str = "Acme AI", website: str | None = "https://acme.ai", status: str = "new") -> int:
    cid, _ = db.upsert_company({
        "source": "yc",
        "name": name,
        "website": website,
        "one_liner": "AI tools",
        "fit_score": 80,
    })
    if status != "new":
        db.set_status(cid, status)
    return cid


def _seed_draft(
    company_id: int,
    *,
    kind: str = "pitch",
    status: str = "sent",
    recipient: str = "founder@acme.ai",
    subject: str = "Engineering help for Acme AI",
    body: str = "Hi Acme AI team,\nQuick note.",
    sent_at: str | None = None,
    created_at: str | None = None,
    job_id: int | None = None,
) -> int:
    ts = created_at or db.now()
    with db.connect() as c:
        cur = c.execute(
            """INSERT INTO drafts (
                   company_id, recipient, subject, body, critic_score, grounding_flags,
                   llm_backend, status, kind, job_id, created_at, updated_at, sent_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (company_id, recipient, subject, body, 8, "[]", "none", status, kind, job_id, ts, ts, sent_at),
        )
        return int(cur.lastrowid)


def _iso_days_ago(days: int, ref: date | None = None) -> str:
    if ref is None:
        dt = datetime.now(timezone.utc) - timedelta(days=days)
        return dt.isoformat(timespec="seconds")
    d = ref - timedelta(days=days)
    return datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=timezone.utc).isoformat(timespec="seconds")


def test_followup_drafted_on_day_7_and_idempotent(tmp_db):
    today = date(2026, 11, 30)
    cid = _seed_company("Acme AI", "https://acme.ai")
    jid, _ = hunter_db.upsert_job({
        "source": "fake",
        "url": "https://acme.ai/jobs/1",
        "company": "Acme AI",
        "title": "ML Engineer",
        "location": "Remote",
    })
    _seed_draft(
        cid,
        kind="job",
        status="sent",
        recipient="hiring@acme.ai",
        subject="Application: ML Engineer",
        sent_at=_iso_days_ago(7, ref=today),
        job_id=jid,
    )

    # 6 days ago for another company -> not due yet
    cid_recent = _seed_company("Recent Co", "https://recent.ai")
    _seed_draft(
        cid_recent,
        kind="pitch",
        status="sent",
        recipient="hi@recent.ai",
        subject="Hello Recent Co",
        sent_at=_iso_days_ago(6, ref=today),
    )

    assert followups.draft_due(today=today) == 1
    assert followups.draft_due(today=today) == 0

    with db.connect() as c:
        rows = c.execute("SELECT * FROM drafts WHERE kind='followup'").fetchall()
    assert len(rows) == 1
    fu = dict(rows[0])
    assert fu["company_id"] == cid
    assert fu["status"] == "draft"
    assert fu["recipient"] == "hiring@acme.ai"
    assert fu["subject"] == "Re: Application: ML Engineer"
    assert fu["job_id"] == jid
    assert "Acme AI" in fu["body"]
    assert "ML Engineer" in fu["body"]
    assert agents.signature() in fu["body"]


def test_job_email_allowed_14_days_after_pitch(tmp_db):
    cid10 = _seed_company("TenDays", "https://tendays.ai")
    _seed_draft(cid10, kind="pitch", status="sent", sent_at=_iso_days_ago(10))
    ok10, reason10 = followups.can_email(cid10, "job")
    assert ok10 is False
    assert reason10

    cid15 = _seed_company("FifteenDays", "https://fifteendays.ai")
    _seed_draft(cid15, kind="pitch", status="sent", sent_at=_iso_days_ago(15))
    ok15, _ = followups.can_email(cid15, "job")
    assert ok15 is True


def test_pitch_blocked_within_30_days_of_pitch_and_followup(tmp_db):
    cid = _seed_company("Pitched Co", "https://pitched.ai")
    _seed_draft(cid, kind="pitch", status="sent", sent_at=_iso_days_ago(20))
    _seed_draft(cid, kind="followup", status="sent", sent_at=_iso_days_ago(13))

    ok, reason = followups.can_email(cid, "pitch")
    assert ok is False
    assert reason

    cid_old = _seed_company("Old Co", "https://oldco.ai")
    _seed_draft(cid_old, kind="pitch", status="sent", sent_at=_iso_days_ago(35))
    ok_old, _ = followups.can_email(cid_old, "pitch")
    assert ok_old is True


def test_do_not_contact_blocks_followup_and_send(tmp_db, monkeypatch):
    today = date(2026, 11, 30)
    cid = _seed_company("Blocked Co", "https://blocked.ai")
    _seed_draft(cid, kind="pitch", status="sent", sent_at=_iso_days_ago(10, ref=today))
    did = _seed_draft(cid, kind="pitch", status="approved")
    db.set_status(cid, "do_not_contact")

    assert followups.draft_due(today=today) == 0
    ok, reason = followups.can_email(cid, "followup")
    assert ok is False
    assert "do not contact" in reason.lower()

    monkeypatch.setattr(mailer, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(mailer, "SMTP_PASSWORD", "app-pass")
    with pytest.raises(mailer.SendBlocked):
        mailer.send_draft(did, attach_cv=False)


def test_all_kinds_count_toward_daily_send_cap(tmp_db, monkeypatch):
    today_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    kinds = ["pitch"] * 4 + ["job"] * 3 + ["followup"] * 3
    for i, kind in enumerate(kinds):
        cid = _seed_company(f"CapCo{i}", f"https://capco{i}.ai")
        _seed_draft(cid, kind=kind, status="sent", sent_at=today_iso)

    assert mailer.sends_today() == 10

    cid_extra = _seed_company("ExtraCo", "https://extraco.ai")
    did = _seed_draft(cid_extra, kind="pitch", status="approved")
    monkeypatch.setattr(mailer, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(mailer, "SMTP_PASSWORD", "app-pass")
    monkeypatch.setattr(mailer, "DAILY_SEND_CAP", 10)
    with pytest.raises(mailer.SendBlocked, match="cap"):
        mailer.send_draft(did, attach_cv=False)


def test_pending_followup_blocks_second_followup_draft(tmp_db):
    today = date(2026, 11, 30)
    cid = _seed_company("PendingFU", "https://pendingfu.ai")
    _seed_draft(cid, kind="pitch", status="sent", sent_at=_iso_days_ago(10, ref=today))
    _seed_draft(cid, kind="followup", status="draft", subject="Re: Engineering help")

    ok, _ = followups.can_email(cid, "followup", today=today)
    assert ok is False
    assert followups.draft_due(today=today) == 0


def test_re_prefix_not_doubled(tmp_db):
    today = date(2026, 11, 30)
    cid = _seed_company("RePrefix", "https://reprefix.ai")
    _seed_draft(
        cid,
        kind="pitch",
        status="sent",
        subject="Re: Quick question",
        sent_at=_iso_days_ago(8, ref=today),
    )

    assert followups.draft_due(today=today) == 1
    with db.connect() as c:
        subj = c.execute("SELECT subject FROM drafts WHERE company_id=? AND kind='followup'", (cid,)).fetchone()[0]
    assert subj == "Re: Quick question"


def test_send_draft_blocks_second_pitch_within_30_days_and_skips_smtp(tmp_db, monkeypatch):
    cid = _seed_company("NoDoublePitch", "https://nodouble.ai")
    _seed_draft(cid, kind="pitch", status="sent", sent_at=_iso_days_ago(10))
    did = _seed_draft(cid, kind="pitch", status="approved", recipient="cto@nodouble.ai")

    smtp_called = []
    monkeypatch.setattr(mailer, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(mailer, "SMTP_PASSWORD", "app-pass")
    monkeypatch.setattr(smtplib, "SMTP", lambda *a, **kw: smtp_called.append((a, kw)))

    with pytest.raises(mailer.SendBlocked):
        mailer.send_draft(did, attach_cv=False)
    assert smtp_called == []


def test_run_nightly_drafts_job_emails_with_rules_and_cap(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setenv("OUTREACH_LLM", "none")
    import outreach.llm as llm_mod
    monkeypatch.setattr(llm_mod, "LLM_BACKEND", "none")

    prof = fake_profile(
        target_roles=["AI Engineer"],
        regions=["Remote"],
        skills=["Python", "PyTorch", "Docker", "LLM"],
    )
    monkeypatch.setattr(hunter, "load_profile", lambda: prof)
    monkeypatch.setattr(hunter.matching, "cv_text", lambda: "Python PyTorch Docker LLM")
    monkeypatch.setattr(hunter, "APPLICATIONS_DIR", tmp_path / "apps")
    monkeypatch.setattr(tailor_mod, "compile_latex", lambda tex, out: None)
    monkeypatch.setattr(hunter.pipeline, "run", lambda *a, **k: {"processed": {"drafted": 0}})

    # Seed companies + research emails
    cid_good = _seed_company("GoodCo", "https://goodco.ai")
    cid_low = _seed_company("LowScoreCo", "https://lowscore.ai")
    cid_recent = _seed_company("RecentPitchCo", "https://recentpitch.ai")
    with db.connect() as c:
        for cid, email in [(cid_good, "jobs@goodco.ai"), (cid_low, "jobs@lowscore.ai"), (cid_recent, "jobs@recentpitch.ai")]:
            c.execute("INSERT INTO research (company_id, fetched_at, site_ok, emails) VALUES (?,?,1,?)",
                      (cid, db.now(), db.jdump([email])))
    _seed_draft(cid_recent, kind="pitch", status="sent", sent_at=_iso_days_ago(5))

    leads = [
        {"source": "fake", "url": "https://goodco.ai/jobs/1", "company": "GoodCo", "title": "AI Engineer",
         "location": "Remote", "description": "Python PyTorch Docker", "posted_at": None, "apply_type": "external", "ats": None},
        {"source": "fake", "url": "https://lowscore.ai/jobs/2", "company": "LowScoreCo", "title": "AI Engineer",
         "location": "Remote", "description": "Python PyTorch Docker", "posted_at": None, "apply_type": "external", "ats": None},
        {"source": "fake", "url": "https://recentpitch.ai/jobs/3", "company": "RecentPitchCo", "title": "AI Engineer",
         "location": "Remote", "description": "Python PyTorch Docker", "posted_at": None, "apply_type": "external", "ats": None},
    ]
    monkeypatch.setattr(hunter.discovery, "collect", lambda p, sources=None: (list(leads), {"fake": len(leads)}))

    score_map = {"GoodCo": 9, "LowScoreCo": 7, "RecentPitchCo": 9}
    monkeypatch.setattr(hunter.matching, "score_job", lambda j, p, cv: {"score": score_map[j["company"]], "reasons": ["fit"]})

    created_calls: list[tuple] = []

    def fake_create_job(url, company_name, job_title, jd_text, website, recipient):
        created_calls.append((url, company_name, job_title, website, recipient))
        jobs.init()
        cid, _ = db.upsert_company({"source": "job_post", "name": company_name, "website": website or None})
        ts = db.now()
        with db.connect() as c:
            jid = c.execute(
                "INSERT INTO job_posts (url, company_id, company_name, job_title, jd_text, recipient, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (url, cid, company_name, job_title, jd_text, recipient, "queued", ts, ts),
            ).lastrowid
        return int(jid)

    def fake_process_job(job_post_id):
        ts = db.now()
        with db.connect() as c:
            jp = c.execute("SELECT * FROM job_posts WHERE id=?", (job_post_id,)).fetchone()
            c.execute("DELETE FROM drafts WHERE company_id=? AND status='draft'", (jp["company_id"],))
            c.execute(
                """INSERT INTO drafts (company_id, recipient, subject, body, critic_score, grounding_flags,
                                       llm_backend, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (jp["company_id"], jp["recipient"], f"Application: {jp['job_title']}", "Body", 9, "[]", "none", "draft", ts, ts),
            )

    monkeypatch.setattr(jobs, "create_job", fake_create_job)
    monkeypatch.setattr(jobs, "process_job", fake_process_job)

    stats = hunter.run_nightly()
    assert stats["job_emails"] == 1
    assert stats["errors"] == []
    assert len(created_calls) == 1
    assert created_calls[0][1] == "GoodCo"
    assert created_calls[0][4] == "jobs@goodco.ai"

    good_job = [j for j in hunter_db.jobs_by_status("awaiting_approval") if j["company"] == "GoodCo"][0]
    with db.connect() as c:
        drafts_good = c.execute("SELECT * FROM drafts WHERE company_id=?", (cid_good,)).fetchall()
        drafts_low = c.execute("SELECT * FROM drafts WHERE company_id=?", (cid_low,)).fetchall()
        drafts_recent = c.execute("SELECT * FROM drafts WHERE company_id=? AND status='draft'", (cid_recent,)).fetchall()
    assert len(drafts_good) == 1
    assert drafts_good[0]["kind"] == "job"
    assert drafts_good[0]["job_id"] == good_job["id"]
    assert drafts_low == []
    assert drafts_recent == []


def test_approved_followup_can_be_sent_and_second_blocked(tmp_db, monkeypatch):
    cid = _seed_company("SendableFU", "https://sendable.ai")
    _seed_draft(cid, kind="pitch", status="sent", sent_at=_iso_days_ago(9))
    assert followups.draft_due() == 1
    with db.connect() as c:
        fu_id = c.execute("SELECT id FROM drafts WHERE company_id=? AND kind='followup'", (cid,)).fetchone()[0]
        c.execute("UPDATE drafts SET status='approved' WHERE id=?", (fu_id,))

    sent_msgs = []

    class FakeSMTP:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg):
            sent_msgs.append(msg)

    monkeypatch.setattr(mailer, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(mailer, "SMTP_PASSWORD", "app-pass")
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    assert mailer.send_draft(fu_id, attach_cv=False) == "founder@acme.ai"
    assert len(sent_msgs) == 1
    assert mailer.sends_today() == 1

    # Second follow-up for same pitch must be blocked
    fu2 = _seed_draft(cid, kind="followup", status="approved")
    with pytest.raises(mailer.SendBlocked):
        mailer.send_draft(fu2, attach_cv=False)


def test_run_nightly_job_emails_capped_at_5(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setenv("OUTREACH_LLM", "none")
    import outreach.llm as llm_mod
    monkeypatch.setattr(llm_mod, "LLM_BACKEND", "none")

    prof = fake_profile(target_roles=["AI Engineer"], regions=["Remote"], skills=["Python", "PyTorch", "Docker"])
    monkeypatch.setattr(hunter, "load_profile", lambda: prof)
    monkeypatch.setattr(hunter.matching, "cv_text", lambda: "Python PyTorch Docker")
    monkeypatch.setattr(hunter, "APPLICATIONS_DIR", tmp_path / "apps")
    monkeypatch.setattr(tailor_mod, "compile_latex", lambda tex, out: None)
    monkeypatch.setattr(hunter.pipeline, "run", lambda *a, **k: {"processed": {"drafted": 0}})

    leads = []
    for i in range(7):
        name = f"CapJobCo{i}"
        cid = _seed_company(name, f"https://capjob{i}.ai")
        with db.connect() as c:
            c.execute("INSERT INTO research (company_id, fetched_at, site_ok, emails) VALUES (?,?,1,?)",
                      (cid, db.now(), db.jdump([f"hr@capjob{i}.ai"])))
        leads.append({
            "source": "fake", "url": f"https://capjob{i}.ai/jobs/1", "company": name, "title": "AI Engineer",
            "location": "Remote", "description": "Python PyTorch Docker", "posted_at": None, "apply_type": "external", "ats": None,
        })

    monkeypatch.setattr(hunter.discovery, "collect", lambda p, sources=None: (list(leads), {"fake": len(leads)}))
    monkeypatch.setattr(hunter.matching, "score_job", lambda j, p, cv: {"score": 9, "reasons": ["fit"]})

    def fake_create_job(url, company_name, job_title, jd_text, website, recipient):
        jobs.init()
        cid, _ = db.upsert_company({"source": "job_post", "name": company_name, "website": website or None})
        ts = db.now()
        with db.connect() as c:
            jid = c.execute(
                "INSERT INTO job_posts (url, company_id, company_name, job_title, jd_text, recipient, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (url, cid, company_name, job_title, jd_text, recipient, "queued", ts, ts),
            ).lastrowid
        return int(jid)

    def fake_process_job(job_post_id):
        ts = db.now()
        with db.connect() as c:
            jp = c.execute("SELECT * FROM job_posts WHERE id=?", (job_post_id,)).fetchone()
            c.execute("DELETE FROM drafts WHERE company_id=? AND status='draft'", (jp["company_id"],))
            c.execute(
                """INSERT INTO drafts (company_id, recipient, subject, body, critic_score, grounding_flags,
                                       llm_backend, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (jp["company_id"], jp["recipient"], "Application", "Body", 9, "[]", "none", "draft", ts, ts),
            )

    monkeypatch.setattr(jobs, "create_job", fake_create_job)
    monkeypatch.setattr(jobs, "process_job", fake_process_job)

    stats = hunter.run_nightly()
    assert stats["prepared"] == 7
    assert stats["job_emails"] == hunter.JOB_EMAILS_PER_RUN == 5


def _setup_nightly_env(monkeypatch, tmp_path, leads, score=9):
    monkeypatch.setenv("OUTREACH_LLM", "none")
    import outreach.llm as llm_mod
    monkeypatch.setattr(llm_mod, "LLM_BACKEND", "none")

    prof = fake_profile(
        target_roles=["AI Engineer"],
        regions=["Remote"],
        skills=["Python", "PyTorch", "Docker", "LLM"],
    )
    monkeypatch.setattr(hunter, "load_profile", lambda: prof)
    monkeypatch.setattr(hunter.matching, "cv_text", lambda: "Python PyTorch Docker LLM")
    monkeypatch.setattr(hunter, "APPLICATIONS_DIR", tmp_path / "apps")
    monkeypatch.setattr(tailor_mod, "compile_latex", lambda tex, out: None)
    monkeypatch.setattr(hunter.pipeline, "run", lambda *a, **k: {"processed": {"drafted": 0}})
    monkeypatch.setattr(hunter.discovery, "collect", lambda p, sources=None: (list(leads), {"fake": len(leads)}))
    monkeypatch.setattr(hunter.matching, "score_job", lambda j, p, cv: {"score": score, "reasons": ["fit"]})


def test_run_nightly_skips_job_email_when_pending_draft_exists(tmp_db, tmp_path, monkeypatch):
    cid = _seed_company("PendingPitchCo", "https://pendingpitch.ai")
    with db.connect() as c:
        c.execute(
            "INSERT INTO research (company_id, fetched_at, site_ok, emails) VALUES (?,?,1,?)",
            (cid, db.now(), db.jdump(["founders@pendingpitch.ai"])),
        )
    pitch_id = _seed_draft(
        cid,
        kind="pitch",
        status="draft",
        recipient="founders@pendingpitch.ai",
        subject="Unreviewed Pitch",
        body="Please do not delete me.",
    )

    leads = [{
        "source": "fake",
        "url": "https://pendingpitch.ai/jobs/1",
        "company": "PendingPitchCo",
        "title": "AI Engineer",
        "location": "Remote",
        "description": "Python PyTorch Docker",
        "posted_at": None,
        "apply_type": "external",
        "ats": None,
    }]
    _setup_nightly_env(monkeypatch, tmp_path, leads, score=9)

    called = []
    monkeypatch.setattr(jobs, "create_job", lambda *a, **k: called.append(("create", a)))
    monkeypatch.setattr(jobs, "process_job", lambda *a, **k: called.append(("process", a)))

    stats = hunter.run_nightly()
    assert stats["job_emails"] == 0
    assert called == []
    with db.connect() as c:
        rows = c.execute("SELECT * FROM drafts WHERE company_id=?", (cid,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["id"] == pitch_id
    assert rows[0]["kind"] == "pitch"
    assert rows[0]["status"] == "draft"
    assert rows[0]["subject"] == "Unreviewed Pitch"


def test_run_nightly_skips_second_job_for_same_company(tmp_db, tmp_path, monkeypatch):
    cid = _seed_company("MultiRoleCo", "https://multirole.ai")
    with db.connect() as c:
        c.execute(
            "INSERT INTO research (company_id, fetched_at, site_ok, emails) VALUES (?,?,1,?)",
            (cid, db.now(), db.jdump(["jobs@multirole.ai"])),
        )

    leads = [
        {
            "source": "fake",
            "url": "https://multirole.ai/jobs/1",
            "company": "MultiRoleCo",
            "title": "AI Engineer",
            "location": "Remote",
            "description": "Python PyTorch Docker",
            "posted_at": None,
            "apply_type": "external",
            "ats": None,
        },
        {
            "source": "fake",
            "url": "https://multirole.ai/jobs/2",
            "company": "MultiRoleCo",
            "title": "ML Engineer",
            "location": "Remote",
            "description": "Python PyTorch Docker",
            "posted_at": None,
            "apply_type": "external",
            "ats": None,
        },
    ]
    _setup_nightly_env(monkeypatch, tmp_path, leads, score=9)

    created = []

    def fake_create_job(url, company_name, job_title, jd_text, website, recipient):
        created.append(job_title)
        jobs.init()
        matched_cid, _ = db.upsert_company({"source": "job_post", "name": company_name, "website": website or None})
        ts = db.now()
        with db.connect() as c:
            jid = c.execute(
                "INSERT INTO job_posts (url, company_id, company_name, job_title, jd_text, recipient, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (url, matched_cid, company_name, job_title, jd_text, recipient, "queued", ts, ts),
            ).lastrowid
        return int(jid)

    def fake_process_job(job_post_id):
        ts = db.now()
        with db.connect() as c:
            jp = c.execute("SELECT * FROM job_posts WHERE id=?", (job_post_id,)).fetchone()
            c.execute("DELETE FROM drafts WHERE company_id=? AND status='draft'", (jp["company_id"],))
            c.execute(
                """INSERT INTO drafts (company_id, recipient, subject, body, critic_score, grounding_flags,
                                       llm_backend, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (jp["company_id"], jp["recipient"], f"Application: {jp['job_title']}", "Body", 9, "[]", "none", "draft", ts, ts),
            )

    monkeypatch.setattr(jobs, "create_job", fake_create_job)
    monkeypatch.setattr(jobs, "process_job", fake_process_job)

    stats = hunter.run_nightly()
    assert stats["prepared"] == 2
    assert stats["job_emails"] == 1
    assert len(created) == 1
    with db.connect() as c:
        rows = c.execute("SELECT * FROM drafts WHERE company_id=? AND kind='job'", (cid,)).fetchall()
    assert len(rows) == 1


def test_run_nightly_records_error_on_job_posts_company_mismatch(tmp_db, tmp_path, monkeypatch):
    _seed_company("TargetCo", "https://targetco.ai")
    other_cid = _seed_company("OtherCo", "https://otherco.ai")
    with db.connect() as c:
        target_cid = c.execute("SELECT id FROM companies WHERE name='TargetCo'").fetchone()[0]
        c.execute(
            "INSERT INTO research (company_id, fetched_at, site_ok, emails) VALUES (?,?,1,?)",
            (target_cid, db.now(), db.jdump(["jobs@targetco.ai"])),
        )

    leads = [{
        "source": "fake",
        "url": "https://targetco.ai/jobs/1",
        "company": "TargetCo",
        "title": "AI Engineer",
        "location": "Remote",
        "description": "Python PyTorch Docker",
        "posted_at": None,
        "apply_type": "external",
        "ats": None,
    }]
    _setup_nightly_env(monkeypatch, tmp_path, leads, score=9)

    def mismatch_create_job(url, company_name, job_title, jd_text, website, recipient):
        jobs.init()
        ts = db.now()
        with db.connect() as c:
            jid = c.execute(
                "INSERT INTO job_posts (url, company_id, company_name, job_title, jd_text, recipient, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (url, other_cid, "OtherCo", job_title, jd_text, recipient, "queued", ts, ts),
            ).lastrowid
        return int(jid)

    process_called = []
    monkeypatch.setattr(jobs, "create_job", mismatch_create_job)
    monkeypatch.setattr(jobs, "process_job", lambda jid: process_called.append(jid))

    stats = hunter.run_nightly()
    assert stats["job_emails"] == 0
    assert process_called == []
    assert any("company mismatch" in e for e in stats["errors"])


def test_run_nightly_records_error_when_process_job_creates_no_draft(tmp_db, tmp_path, monkeypatch):
    cid = _seed_company("NoDraftCo", "https://nodraft.ai")
    with db.connect() as c:
        c.execute(
            "INSERT INTO research (company_id, fetched_at, site_ok, emails) VALUES (?,?,1,?)",
            (cid, db.now(), db.jdump(["jobs@nodraft.ai"])),
        )

    leads = [{
        "source": "fake",
        "url": "https://nodraft.ai/jobs/1",
        "company": "NoDraftCo",
        "title": "AI Engineer",
        "location": "Remote",
        "description": "Python PyTorch Docker",
        "posted_at": None,
        "apply_type": "external",
        "ats": None,
    }]
    _setup_nightly_env(monkeypatch, tmp_path, leads, score=9)

    def fake_create_job(url, company_name, job_title, jd_text, website, recipient):
        jobs.init()
        ts = db.now()
        with db.connect() as c:
            jid = c.execute(
                "INSERT INTO job_posts (url, company_id, company_name, job_title, jd_text, recipient, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (url, cid, company_name, job_title, jd_text, recipient, "queued", ts, ts),
            ).lastrowid
        return int(jid)

    monkeypatch.setattr(jobs, "create_job", fake_create_job)
    monkeypatch.setattr(jobs, "process_job", lambda jid: None)

    stats = hunter.run_nightly()
    assert stats["job_emails"] == 0
    assert len(stats["errors"]) == 1


def test_followup_age_cap_45_days_skipped_20_days_drafted(tmp_db):
    today = date(2026, 11, 30)
    cid_45 = _seed_company("Stale45", "https://stale45.ai")
    _seed_draft(cid_45, kind="pitch", status="sent", sent_at=_iso_days_ago(45, ref=today))

    cid_20 = _seed_company("Recent20", "https://recent20.ai")
    _seed_draft(cid_20, kind="pitch", status="sent", sent_at=_iso_days_ago(20, ref=today))

    assert followups.draft_due(today=today) == 1
    with db.connect() as c:
        fu_45 = c.execute("SELECT * FROM drafts WHERE company_id=? AND kind='followup'", (cid_45,)).fetchall()
        fu_20 = c.execute("SELECT * FROM drafts WHERE company_id=? AND kind='followup'", (cid_20,)).fetchall()
    assert fu_45 == []
    assert len(fu_20) == 1


def test_followup_day_6_vs_day_7_boundary(tmp_db):
    today = date(2026, 11, 30)
    cid_6 = _seed_company("SixDays", "https://sixdays.ai")
    _seed_draft(cid_6, kind="pitch", status="sent", sent_at=_iso_days_ago(6, ref=today))
    assert followups.draft_due(today=today) == 0

    cid_7 = _seed_company("SevenDays", "https://sevendays.ai")
    _seed_draft(cid_7, kind="pitch", status="sent", sent_at=_iso_days_ago(7, ref=today))
    assert followups.draft_due(today=today) == 1
    with db.connect() as c:
        assert c.execute("SELECT 1 FROM drafts WHERE company_id=? AND kind='followup'", (cid_6,)).fetchone() is None
        assert c.execute("SELECT 1 FROM drafts WHERE company_id=? AND kind='followup'", (cid_7,)).fetchone() is not None


def test_job_email_day_13_vs_day_14_after_pitch_boundary(tmp_db):
    today = date(2026, 11, 30)
    cid_13 = _seed_company("ThirteenDays", "https://thirteendays.ai")
    _seed_draft(cid_13, kind="pitch", status="sent", sent_at=_iso_days_ago(13, ref=today))
    ok13, _ = followups.can_email(cid_13, "job", today=today)
    assert ok13 is False

    cid_14 = _seed_company("FourteenDays", "https://fourteendays.ai")
    _seed_draft(cid_14, kind="pitch", status="sent", sent_at=_iso_days_ago(14, ref=today))
    ok14, _ = followups.can_email(cid_14, "job", today=today)
    assert ok14 is True


def test_send_draft_atomic_claim_sequential_and_sending_blocks(tmp_db, monkeypatch):
    cid = _seed_company("AtomicCo", "https://atomic.ai")
    did = _seed_draft(cid, kind="pitch", status="approved", recipient="cto@atomic.ai")

    sent_msgs = []

    class FakeSMTP:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg):
            sent_msgs.append(msg)

    monkeypatch.setattr(mailer, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(mailer, "SMTP_PASSWORD", "app-pass")
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    assert mailer.send_draft(did, attach_cv=False) == "cto@atomic.ai"
    with pytest.raises(mailer.SendBlocked, match="not approved or already sending"):
        mailer.send_draft(did, attach_cv=False)
    assert len(sent_msgs) == 1

    # Draft already in 'sending' (in-flight) cannot be sent again and counts toward sends_today cap
    cid2 = _seed_company("InFlightCo", "https://inflight.ai")
    did2 = _seed_draft(cid2, kind="pitch", status="sending", recipient="cto@inflight.ai")
    with pytest.raises(mailer.SendBlocked, match="not approved or already sending"):
        mailer.send_draft(did2, attach_cv=False)
    assert len(sent_msgs) == 1
    assert mailer.sends_today() == 2  # 1 sent + 1 sending

    # 'sending' counts toward DAILY_SEND_CAP so a 3rd approved draft is blocked when cap=2
    cid3 = _seed_company("CapCheckCo", "https://capcheck.ai")
    did3 = _seed_draft(cid3, kind="pitch", status="approved", recipient="cto@capcheck.ai")
    monkeypatch.setattr(mailer, "DAILY_SEND_CAP", 2)
    with pytest.raises(mailer.SendBlocked, match="cap"):
        mailer.send_draft(did3, attach_cv=False)
    assert len(sent_msgs) == 1


def test_send_draft_smtp_failure_sets_send_failed_from_sending(tmp_db, monkeypatch):
    cid = _seed_company("FailSmtpCo", "https://failsmtp.ai")
    did = _seed_draft(cid, kind="pitch", status="approved", recipient="cto@failsmtp.ai")

    class BoomSMTP:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg):
            raise smtplib.SMTPException("smtp down")

    monkeypatch.setattr(mailer, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(mailer, "SMTP_PASSWORD", "app-pass")
    monkeypatch.setattr(smtplib, "SMTP", BoomSMTP)

    with pytest.raises(smtplib.SMTPException):
        mailer.send_draft(did, attach_cv=False)
    with db.connect() as c:
        row = c.execute("SELECT status, send_error FROM drafts WHERE id=?", (did,)).fetchone()
    assert row["status"] == "send_failed"
    assert "smtp down" in (row["send_error"] or "")


def test_sweep_stale_sending_recovers_and_unblocks_can_email(tmp_db, monkeypatch):
    from datetime import datetime, timedelta, timezone

    cid_stale = _seed_company("StaleSendCo", "https://stalesend.ai")
    cid_fresh = _seed_company("FreshSendCo", "https://freshsend.ai")

    stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat(timespec="seconds")
    fresh_ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")

    did_stale = _seed_draft(cid_stale, kind="pitch", status="sending", recipient="cto@stalesend.ai")
    did_fresh = _seed_draft(cid_fresh, kind="pitch", status="sending", recipient="cto@freshsend.ai")
    with db.connect() as c:
        c.execute("UPDATE drafts SET updated_at=? WHERE id=?", (stale_ts, did_stale))
        c.execute("UPDATE drafts SET updated_at=? WHERE id=?", (fresh_ts, did_fresh))

    with db.connect() as c:
        swept = mailer.sweep_stale_sending(c, older_than_minutes=15)
        assert swept == 1
        r_stale = c.execute("SELECT status, send_error FROM drafts WHERE id=?", (did_stale,)).fetchone()
        r_fresh = c.execute("SELECT status, send_error FROM drafts WHERE id=?", (did_fresh,)).fetchone()
        cols = {r["name"] for r in c.execute("PRAGMA table_info(drafts)")}

    assert "sending_at" in cols
    assert r_stale["status"] == "send_failed"
    assert r_stale["send_error"] == "send state unknown: check Sent folder"
    assert r_fresh["status"] == "sending"

    ok, reason = followups.can_email(cid_stale, "pitch")
    assert ok is True, reason

    # Also test that stale 'sending' is swept automatically inside can_email and send_draft
    cid_auto = _seed_company("AutoSweepCo", "https://autosweep.ai")
    did_stuck = _seed_draft(cid_auto, kind="pitch", status="sending", recipient="hi@autosweep.ai")
    with db.connect() as c:
        c.execute("UPDATE drafts SET sending_at=?, updated_at=? WHERE id=?", (stale_ts, stale_ts, did_stuck))
    ok_auto, reason_auto = followups.can_email(cid_auto, "pitch")
    assert ok_auto is True, reason_auto

    # send_draft sweeps stale 'sending' at start of send
    did_stuck2 = _seed_draft(cid_auto, kind="pitch", status="sending", recipient="hi@autosweep.ai")
    with db.connect() as c:
        c.execute("UPDATE drafts SET sending_at=?, updated_at=? WHERE id=?", (stale_ts, stale_ts, did_stuck2))
    did_approved = _seed_draft(cid_auto, kind="pitch", status="approved", recipient="hi@autosweep.ai")

    sent_msgs = []

    class FakeSMTP:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg):
            sent_msgs.append(msg)

    monkeypatch.setattr(mailer, "SMTP_USER", "sender@example.com")
    monkeypatch.setattr(mailer, "SMTP_PASSWORD", "app-pass")
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    assert mailer.send_draft(did_approved, attach_cv=False) == "hi@autosweep.ai"
    assert len(sent_msgs) == 1
    with db.connect() as c:
        r_stuck2 = c.execute("SELECT status, send_error FROM drafts WHERE id=?", (did_stuck2,)).fetchone()
    assert r_stuck2["status"] == "send_failed"
    assert r_stuck2["send_error"] == "send state unknown: check Sent folder"

