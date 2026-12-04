"""Tests for approval queue, needs_you, files serving, executor stub, and dashboard routes."""
from __future__ import annotations

import pytest

from outreach import db, hunter_db, mailer, profile


def _seed_job(
    status: str = "awaiting_approval",
    company: str = "Acme AI",
    title: str = "ML Engineer",
    url: str = "https://acme.example/jobs/1",
    score: float = 9.0,
    reasons: list[str] | None = None,
    cover_letter: str = "OLD LETTER",
    cv_pdf: str | None = None,
    cv_docx: str | None = None,
) -> tuple[int, int]:
    jid, _ = hunter_db.upsert_job({
        "source": "fake",
        "url": url,
        "company": company,
        "title": title,
        "location": "Remote",
        "description": "Build ML systems",
        "score": score,
        "reasons": reasons if reasons is not None else ["Python match", "Remote fit"],
    })
    hunter_db.set_job_status(jid, status)
    app_id = hunter_db.upsert_application(
        jid,
        cover_letter=cover_letter,
        cv_pdf=cv_pdf,
        cv_docx=cv_docx,
        status=status,
    )
    return jid, app_id


def _seed_email(
    status: str = "draft",
    company_name: str = "Beta Labs",
    recipient: str | None = "founder@betalabs.ai",
    subject: str = "Quick note on Beta Labs",
    body: str = "Hi Beta Labs team,\nWe should chat.",
    kind: str = "pitch",
    critic_score: int = 8,
) -> tuple[int, int]:
    cid, _ = db.upsert_company({
        "name": company_name,
        "website": f"https://{company_name.lower().replace(' ', '')}.ai",
        "source": "yc",
    })
    ts = db.now()
    with db.connect() as c:
        cur = c.execute(
            """INSERT INTO drafts(company_id, recipient, subject, body, critic_score, grounding_flags,
                                  llm_backend, status, kind, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (cid, recipient, subject, body, critic_score, "[]", "none", status, kind, ts, ts),
        )
        did = int(cur.lastrowid)
    return cid, did


def test_edit_then_approve_uses_edit(tmp_db):
    from outreach import dashboard, queue

    jid, _ = _seed_job(cover_letter="OLD LETTER")
    client = dashboard.app.test_client()
    resp = client.post(
        f"/queue/job/{jid}/approve",
        data={"csrf": dashboard.CSRF, "edited_text": "NEW LETTER", "original_text": "OLD LETTER"},
    )
    assert resp.status_code == 302

    app_row = hunter_db.get_application_by_job(jid)
    assert app_row["cover_letter"] == "NEW LETTER"
    assert app_row["status"] == "approved"
    assert hunter_db.get_job(jid)["status"] == "approved"

    with db.connect() as c:
        appr = c.execute("SELECT * FROM approvals WHERE item_type='job' AND item_id=?", (jid,)).fetchone()
    assert appr is not None
    assert appr["decision"] == "approved"
    assert appr["edited_text"] == "NEW LETTER"
    assert appr["decided_at"]
    assert queue.pending()["jobs"] == []


def test_unchanged_approve_records_no_edit(tmp_db):
    from outreach import dashboard

    jid, _ = _seed_job(cover_letter="Line 1\nLine 2")
    client = dashboard.app.test_client()
    resp = client.post(
        f"/queue/job/{jid}/approve",
        data={"csrf": dashboard.CSRF, "edited_text": "Line 1\r\nLine 2", "original_text": "Line 1\nLine 2"},
    )
    assert resp.status_code == 302
    assert hunter_db.get_application_by_job(jid)["cover_letter"] == "Line 1\nLine 2"
    with db.connect() as c:
        appr = c.execute("SELECT * FROM approvals WHERE item_type='job' AND item_id=?", (jid,)).fetchone()
    assert appr["edited_text"] is None


def test_email_approve_does_not_send(tmp_db, monkeypatch):
    from outreach import dashboard

    called = []
    monkeypatch.setattr(mailer, "send_draft", lambda *a, **kw: called.append((a, kw)))
    _, did = _seed_email(status="draft", body="Original body")

    client = dashboard.app.test_client()
    resp = client.post(f"/queue/email/{did}/approve", data={"csrf": dashboard.CSRF})
    assert resp.status_code == 302
    assert called == []

    with db.connect() as c:
        d = c.execute("SELECT status, approved_at FROM drafts WHERE id=?", (did,)).fetchone()
        appr = c.execute("SELECT * FROM approvals WHERE item_type='email' AND item_id=?", (did,)).fetchone()
    assert d["status"] == "approved"
    assert d["approved_at"]
    assert appr is not None and appr["decision"] == "approved"


def test_post_without_csrf_403(tmp_db):
    from outreach import dashboard

    client = dashboard.app.test_client()
    for path in (
        "/queue/job/1/approve",
        "/queue/email/1/reject",
        "/queue/approve_all",
        "/needs_you/1/answer",
        "/executor/start",
    ):
        resp = client.post(path, data={})
        assert resp.status_code == 403


def test_needs_you_answer_saved_and_requeued(tmp_db, tmp_profile):
    from outreach import dashboard

    jid, _ = _seed_job(status="needs_you")
    with db.connect() as c:
        cur = c.execute(
            "INSERT INTO needs_you(job_id, reason, question, field_type, options, created_at) VALUES(?,?,?,?,?,?)",
            (jid, "missing_answer", "Do you have a valid Saudi iqama?", "radio", db.jdump(["Yes", "No"]), db.now()),
        )
        nid = int(cur.lastrowid)

    client = dashboard.app.test_client()
    page = client.get("/needs_you")
    assert page.status_code == 200
    assert b"Do you have a valid Saudi iqama?" in page.data

    bad = client.post(f"/needs_you/{nid}/answer", data={"csrf": dashboard.CSRF, "answer": "   "})
    assert bad.status_code == 400

    ok = client.post(f"/needs_you/{nid}/answer", data={"csrf": dashboard.CSRF, "answer": "No"})
    assert ok.status_code == 302

    assert profile.find_answer("Do you have a valid Saudi iqama?") == "No"
    assert hunter_db.get_job(jid)["status"] == "approved"
    with db.connect() as c:
        ny = c.execute("SELECT resolved_at FROM needs_you WHERE id=?", (nid,)).fetchone()
    assert ny["resolved_at"] is not None


def test_files_route_rejects_unknown_path(tmp_db, tmp_path, monkeypatch):
    from outreach import dashboard

    monkeypatch.setattr(dashboard, "DATA_DIR", tmp_path)
    client = dashboard.app.test_client()
    assert client.get("/files/999/cv_pdf").status_code == 404

    pdf = tmp_path / "cv.pdf"
    pdf.write_bytes(b"%PDF-1.4\nhello")
    _, app_id = _seed_job(cv_pdf=str(pdf), cv_docx=str(tmp_path / "missing.docx"))

    ok = client.get(f"/files/{app_id}/cv_pdf")
    assert ok.status_code == 200
    assert ok.data.startswith(b"%PDF-1.4")
    ok.close()

    assert client.get(f"/files/{app_id}/cv_docx").status_code == 404
    assert client.get(f"/files/{app_id}/other").status_code == 404


def test_approve_non_pending_returns_400(tmp_db):
    from outreach import dashboard, queue

    jid, _ = _seed_job(status="new")
    _, did = _seed_email(status="sent")

    with pytest.raises(ValueError):
        queue.approve("job", jid)
    with pytest.raises(ValueError):
        queue.approve("job", 9999)
    with pytest.raises(ValueError):
        queue.approve("email", did)

    client = dashboard.app.test_client()
    r1 = client.post(f"/queue/job/{jid}/approve", data={"csrf": dashboard.CSRF})
    assert r1.status_code == 400
    r2 = client.post(f"/queue/email/{did}/approve", data={"csrf": dashboard.CSRF})
    assert r2.status_code == 400


def test_approve_all_with_malformed_and_valid(tmp_db):
    from outreach import dashboard

    jid, _ = _seed_job(status="awaiting_approval", url="https://acme.example/jobs/10")
    jid2, _ = _seed_job(status="new", url="https://acme.example/jobs/11", title="Other")

    client = dashboard.app.test_client()
    resp = client.post(
        "/queue/approve_all",
        data={
            "csrf": dashboard.CSRF,
            "items": ["not-valid", "job:abc", f"job:{jid2}", f"job:{jid}"],
        },
    )
    assert resp.status_code == 302
    assert hunter_db.get_job(jid)["status"] == "approved"
    assert hunter_db.get_job(jid2)["status"] == "new"


def test_queue_renders_seeded_job_and_email(tmp_db):
    from outreach import dashboard

    _seed_job(company="Seeded Corp", title="AI Systems Engineer", score=9.5, cover_letter="Tailored letter <script>x</script>")
    _seed_email(company_name="Pitch Startup", subject="Re: Pitch Startup", body="Hello founders")

    client = dashboard.app.test_client()
    resp = client.get("/queue")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Seeded Corp" in html
    assert "AI Systems Engineer" in html
    assert "Pitch Startup" in html
    assert "Re: Pitch Startup" in html
    assert "<script>x</script>" not in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html


def test_root_redirects_to_queue_and_companies_200(tmp_db):
    from outreach import dashboard

    client = dashboard.app.test_client()
    r_root = client.get("/")
    assert r_root.status_code == 302
    assert r_root.headers["Location"].endswith("/today")

    r_comp = client.get("/companies")
    assert r_comp.status_code == 200


def test_reject_and_executor_stub(tmp_db):
    from outreach import dashboard, executor

    jid, _ = _seed_job(status="awaiting_approval", url="https://acme.example/jobs/20")
    _, did = _seed_email(status="draft")

    client = dashboard.app.test_client()
    assert client.post(f"/queue/job/{jid}/reject", data={"csrf": dashboard.CSRF}).status_code == 302
    assert client.post(f"/queue/email/{did}/reject", data={"csrf": dashboard.CSRF}).status_code == 302
    assert hunter_db.get_job(jid)["status"] == "rejected"
    assert hunter_db.get_application_by_job(jid)["status"] == "rejected"
    with db.connect() as c:
        assert c.execute("SELECT status FROM drafts WHERE id=?", (did,)).fetchone()["status"] == "rejected"

    assert executor.state()["running"] is False
    assert client.post("/executor/start", data={"csrf": dashboard.CSRF}).status_code == 302
    assert executor.state()["running"] is True
    assert client.post("/executor/pause", data={"csrf": dashboard.CSRF}).status_code == 302
    assert executor.state()["paused"] is True
    assert client.post("/executor/stop", data={"csrf": dashboard.CSRF}).status_code == 302
    assert executor.state()["running"] is False


def test_pending_orders_jobs_by_score_desc(tmp_db):
    from outreach import queue

    low_id, _ = _seed_job(status="awaiting_approval", url="https://acme.example/jobs/low", score=7.0, title="Low")
    high_id, _ = _seed_job(status="awaiting_approval", url="https://acme.example/jobs/high", score=9.5, title="High")
    jobs = queue.pending()["jobs"]
    assert [j["id"] for j in jobs] == [high_id, low_id]


def test_needs_you_multiple_rows_and_no_question(tmp_db, tmp_profile):
    from outreach import dashboard

    jid, _ = _seed_job(status="needs_you", url="https://acme.example/jobs/multi")
    with db.connect() as c:
        n1 = int(c.execute(
            "INSERT INTO needs_you(job_id, reason, question, created_at) VALUES(?,?,?,?)",
            (jid, "captcha", None, db.now()),
        ).lastrowid)
        n2 = int(c.execute(
            "INSERT INTO needs_you(job_id, reason, question, created_at) VALUES(?,?,?,?)",
            (jid, "missing_answer", "Expected salary in USD?", db.now()),
        ).lastrowid)

    client = dashboard.app.test_client()
    assert client.post(f"/needs_you/{n1}/answer", data={"csrf": dashboard.CSRF, "answer": "done"}).status_code == 302
    assert hunter_db.get_job(jid)["status"] == "needs_you"

    assert client.post(f"/needs_you/{n2}/answer", data={"csrf": dashboard.CSRF, "answer": "120000"}).status_code == 302
    assert hunter_db.get_job(jid)["status"] == "approved"
    assert profile.find_answer("Expected salary in USD?") == "120000"


def test_existing_pages_still_serve_200(tmp_db):
    from outreach import dashboard

    cid, _ = _seed_email(status="draft")
    client = dashboard.app.test_client()
    for path in ("/companies", f"/company/{cid}", "/jobs", "/runs", "/guide"):
        assert client.get(path).status_code == 200


def test_needs_you_terminal_reasons_never_requeue_and_idempotent(tmp_db, tmp_profile):
    from outreach import dashboard
    from outreach.apply import browser

    terminal_reasons = [
        browser.UNCONFIRMED_REASON,
        "already_applied",
        "interrupted: check manually if it was submitted",
        "APPLIED BUT DB WRITE FAILED job 99: disk full",
        "submission state unknown",
    ]
    client = dashboard.app.test_client()
    nids: list[tuple[int, int]] = []
    for idx, reason in enumerate(terminal_reasons):
        jid, _ = _seed_job(
            status="needs_you",
            title=f"ML Engineer {idx}",
            url=f"https://acme.example/jobs/term-{idx}",
        )
        with db.connect() as c:
            nid = int(c.execute(
                "INSERT INTO needs_you(job_id, reason, question, created_at) VALUES(?,?,?,?)",
                (jid, reason, None, db.now()),
            ).lastrowid)
        nids.append((jid, nid))

    page_html = client.get("/needs_you").get_data(as_text=True)
    assert "Mark applied" in page_html
    assert "Skip" in page_html

    # Answering a terminal row without mark_applied/skip must reject (400) and NEVER requeue
    for jid, nid in nids:
        resp = client.post(f"/needs_you/{nid}/answer", data={"csrf": dashboard.CSRF, "answer": "done"})
        assert resp.status_code == 400
        assert hunter_db.get_job(jid)["status"] == "needs_you"
        with db.connect() as c:
            assert c.execute("SELECT resolved_at FROM needs_you WHERE id=?", (nid,)).fetchone()["resolved_at"] is None

    # Mark applied on first terminal row
    jid0, nid0 = nids[0]
    r_app = client.post(f"/needs_you/{nid0}/answer", data={"csrf": dashboard.CSRF, "action": "mark_applied"})
    assert r_app.status_code == 302
    assert hunter_db.get_job(jid0)["status"] == "applied"
    app0 = hunter_db.get_application_by_job(jid0)
    assert app0["status"] == "applied" and app0["submitted_at"] is not None

    # Idempotent: second POST on already-resolved row returns 400 and changes nothing
    r_dup = client.post(f"/needs_you/{nid0}/answer", data={"csrf": dashboard.CSRF, "action": "skip"})
    assert r_dup.status_code == 400
    assert hunter_db.get_job(jid0)["status"] == "applied"

    # Skip on second terminal row
    jid1, nid1 = nids[1]
    r_skip = client.post(f"/needs_you/{nid1}/answer", data={"csrf": dashboard.CSRF, "action": "skip"})
    assert r_skip.status_code == 302
    assert hunter_db.get_job(jid1)["status"] == "skipped"
    assert hunter_db.get_application_by_job(jid1)["status"] == "skipped"

    # Idempotency on a retryable row too: second POST changes nothing and returns 400
    jid_ret, _ = _seed_job(status="needs_you", title="Retry Role", url="https://acme.example/jobs/ret-1")
    with db.connect() as c:
        nid_ret = int(c.execute(
            "INSERT INTO needs_you(job_id, reason, question, created_at) VALUES(?,?,?,?)",
            (jid_ret, "missing_answer", "Years of Go?", db.now()),
        ).lastrowid)
    assert client.post(f"/needs_you/{nid_ret}/answer", data={"csrf": dashboard.CSRF, "answer": "3"}).status_code == 302
    assert profile.find_answer("Years of Go?") == "3"
    assert client.post(f"/needs_you/{nid_ret}/answer", data={"csrf": dashboard.CSRF, "answer": "99"}).status_code == 400
    assert profile.find_answer("Years of Go?") == "3"


def test_queue_safe_url_blocks_javascript_links(tmp_db):
    from outreach import dashboard

    _seed_job(company="EvilJob", url="javascript:alert(1)")
    _seed_job(company="SafeJob", url="https://acme.example/jobs/safe")
    jid_ny, _ = _seed_job(status="needs_you", company="EvilNY", url="javascript:alert(2)")
    with db.connect() as c:
        c.execute(
            "INSERT INTO needs_you(job_id, reason, question, created_at) VALUES(?,?,?,?)",
            (jid_ny, "captcha", None, db.now()),
        )

    client = dashboard.app.test_client()
    q_html = client.get("/queue").get_data(as_text=True)
    assert "javascript:alert(1)" not in q_html
    assert "https://acme.example/jobs/safe" in q_html

    ny_html = client.get("/needs_you").get_data(as_text=True)
    assert "javascript:alert(2)" not in ny_html


def test_queue_rejects_blank_edit_and_missing_recipient(tmp_db):
    from outreach import dashboard

    jid, _ = _seed_job(status="awaiting_approval", cover_letter="Original cover letter.")
    _, did_no_rcpt = _seed_email(status="draft", recipient=None, body="Valid body")
    _, did_ok = _seed_email(status="draft", recipient="hi@co.ai", body="Valid body")

    client = dashboard.app.test_client()
    r1 = client.post(
        f"/queue/job/{jid}/approve",
        data={"csrf": dashboard.CSRF, "edited_text": "   \n  ", "original_text": "Original cover letter."},
    )
    assert r1.status_code == 400
    assert hunter_db.get_job(jid)["status"] == "awaiting_approval"

    r2 = client.post(f"/queue/email/{did_no_rcpt}/approve", data={"csrf": dashboard.CSRF})
    assert r2.status_code == 400
    with db.connect() as c:
        assert c.execute("SELECT status FROM drafts WHERE id=?", (did_no_rcpt,)).fetchone()["status"] == "draft"

    r3 = client.post(
        f"/queue/email/{did_ok}/approve",
        data={"csrf": dashboard.CSRF, "edited_text": "   ", "original_text": "Valid body"},
    )
    assert r3.status_code == 400
    with db.connect() as c:
        assert c.execute("SELECT status FROM drafts WHERE id=?", (did_ok,)).fetchone()["status"] == "draft"


def test_queue_pending_marks_possible_duplicate(tmp_db):
    from outreach import dashboard, queue

    orig_id, _ = hunter_db.upsert_job({
        "source": "linkedin_alerts",
        "url": "https://linkedin.com/jobs/view/1",
        "company": "Acme AI",
        "title": "ML Engineer",
        "location": "Dubai, UAE",
    })
    hunter_db.set_job_status(orig_id, "applied")
    dup_id, _ = _seed_job(
        status="awaiting_approval",
        company="ACME  AI",
        title="ML  Engineer",
        url="https://boards.greenhouse.io/acme/jobs/2",
    )
    with db.connect() as c:
        c.execute("UPDATE jobs SET location=? WHERE id=?", ("Dubai, UAE", dup_id))

    pending_jobs = queue.pending()["jobs"]
    assert len(pending_jobs) == 1
    assert pending_jobs[0]["id"] == dup_id
    assert pending_jobs[0]["possible_duplicate"] is True
    assert pending_jobs[0]["duplicate_of"] == orig_id

    client = dashboard.app.test_client()
    html = client.get("/queue").get_data(as_text=True)
    assert "possible duplicate" in html.lower()


def test_dashboard_drafts_sweeps_stale_sending_and_shows_send_failed(tmp_db):
    from datetime import datetime, timedelta, timezone
    from outreach import dashboard

    cid, did_stale = _seed_email(status="sending", company_name="CrashMailCo")
    stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat(timespec="seconds")
    with db.connect() as c:
        c.execute("UPDATE drafts SET updated_at=? WHERE id=?", (stale_ts, did_stale))

    client = dashboard.app.test_client()
    q_resp = client.get("/queue?tab=emails")
    assert q_resp.status_code == 200
    q_html = q_resp.get_data(as_text=True)
    assert "CrashMailCo" in q_html
    assert "send_failed" in q_html
    assert "send state unknown: check Sent folder" in q_html

    with db.connect() as c:
        row = c.execute("SELECT status, send_error FROM drafts WHERE id=?", (did_stale,)).fetchone()
    assert row["status"] == "send_failed"
    assert row["send_error"] == "send state unknown: check Sent folder"

    comp_resp = client.get(f"/company/{cid}")
    assert comp_resp.status_code == 200
    comp_html = comp_resp.get_data(as_text=True)
    assert "send state unknown: check Sent folder" in comp_html



def test_swept_unknown_send_cannot_be_reapproved(tmp_db):
    from outreach import queue
    _cid, did = _seed_email(status="send_failed", company_name="UnknownSendCo")
    with db.connect() as c:
        c.execute("UPDATE drafts SET send_error=? WHERE id=?", (mailer.STALE_SENDING_NOTE, did))
    with pytest.raises(ValueError):
        queue.approve("email", did)
    with db.connect() as c:
        assert c.execute("SELECT status FROM drafts WHERE id=?", (did,)).fetchone()["status"] == "send_failed"
