"""Tests for Task C: queue origin metadata, 5-tab split, inline recipient, and send/unapprove routes."""
from __future__ import annotations

import pytest

from outreach import db, hunter_db, mailer, queue


def _seed_job(
    *,
    source: str = "linkedin_alerts",
    url: str = "https://www.linkedin.com/jobs/view/123/",
    company: str = "Acme AI",
    title: str = "ML Engineer",
    apply_type: str = "easy_apply",
    ats: str | None = None,
    score: float = 9.0,
    cover_letter: str = "Tailored letter",
    cv_pdf: str | None = "cv.pdf",
    status: str = "awaiting_approval",
) -> int:
    jid, _ = hunter_db.upsert_job({
        "source": source,
        "url": url,
        "company": company,
        "title": title,
        "location": "Remote",
        "description": "Build ML systems",
        "apply_type": apply_type,
        "ats": ats,
        "score": score,
        "reasons": ["Strong fit"],
    })
    hunter_db.set_job_status(jid, status)
    hunter_db.upsert_application(
        jid,
        cover_letter=cover_letter,
        cv_pdf=cv_pdf,
        status=status,
    )
    return jid


def _seed_company_draft(
    *,
    company_name: str = "YC Co",
    source: str = "yc",
    source_url: str = "https://www.ycombinator.com/companies/yc-co",
    website: str | None = "https://ycco.ai",
    recipient: str | None = "hi@ycco.ai",
    subject: str = "Hello",
    body: str = "Pitch body",
    kind: str | None = "pitch",
    job_id: int | None = None,
    critic_score: int = 8,
    grounding_flags: list[str] | None = None,
    status: str = "draft",
    send_error: str | None = None,
) -> tuple[int, int]:
    cid, _ = db.upsert_company({
        "name": company_name,
        "website": website,
        "source": source,
        "source_url": source_url,
    })
    ts = db.now()
    with db.connect() as c:
        cur = c.execute(
            """INSERT INTO drafts(company_id, recipient, subject, body, critic_score, grounding_flags,
                                  llm_backend, status, kind, job_id, send_error, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,
                recipient,
                subject,
                body,
                critic_score,
                db.jdump(grounding_flags or []),
                "none",
                status,
                kind,
                job_id,
                send_error,
                ts,
                ts,
            ),
        )
        did = int(cur.lastrowid)
    return cid, did


def test_origin_for_job_linkedin_alerts_and_indeed(tmp_db):
    _seed_job(
        source="linkedin_alerts",
        url="https://www.linkedin.com/jobs/view/111/",
        apply_type="easy_apply",
        company="AlertCo",
        title="AI Engineer",
    )
    _seed_job(
        source="jobspy:indeed",
        url="https://indeed.com/viewjob?jk=abc",
        apply_type="external",
        company="IndeedCo",
        title="ML Ops",
        cv_pdf=None,
        cover_letter="",
    )
    p = queue.pending()
    assert len(p["jobs"]) == 2
    by_co = {j["company"]: j for j in p["jobs"]}

    alert_o = by_co["AlertCo"]["origin"]
    assert alert_o["category"] == "job_apply"
    assert alert_o["source"] == "linkedin_alerts"
    assert alert_o["source_label"] == "LinkedIn alert email"
    assert "Easy Apply" in alert_o["on_approve"]
    assert alert_o["state"] == "ready"
    assert "Match score 9/10" in alert_o["done"]
    assert "Tailored CV ready" in alert_o["done"]
    assert "Cover letter written" in alert_o["done"]

    indeed_o = by_co["IndeedCo"]["origin"]
    assert indeed_o["category"] == "job_apply"
    assert indeed_o["source"] == "jobspy:indeed"
    assert indeed_o["source_label"] == "Indeed"
    assert "AI agent" in indeed_o["on_approve"]
    assert "JobSpy" in indeed_o["found"] and "Indeed" in indeed_o["found"]


def test_origin_for_job_ats_workday_wellfound():
    gh = queue.origin_for_job({
        "source": "ats:greenhouse",
        "url": "https://boards.greenhouse.io/x/jobs/1",
        "company": "GHCo",
        "apply_type": "ats",
        "ats": "greenhouse",
        "score": 8.5,
    })
    assert gh["source_label"] == "Company careers page (Greenhouse)"
    assert "Greenhouse" in gh["on_approve"]

    wd = queue.origin_for_job({
        "source": "manual",
        "url": "https://x.myworkdayjobs.com/en-US/jobs/1",
        "company": "WDCo",
        "apply_type": "ats",
        "ats": "workday",
    })
    assert wd["source_label"] == "Added by you"
    assert "Workday" in wd["on_approve"] and "Needs you" in wd["on_approve"]

    wf = queue.origin_for_job({
        "source": "wellfound",
        "url": "https://wellfound.com/jobs/1",
        "company": "WFCo",
        "apply_type": "wellfound",
    })
    assert wf["source_label"] == "Wellfound"
    assert "Wellfound" in wf["on_approve"]


def test_pitch_yc_missing_email_sorted_last(tmp_db):
    _seed_company_draft(
        company_name="MissingRcptYC",
        source="yc",
        website="https://missingrcpt.ai",
        source_url="https://www.ycombinator.com/companies/missingrcpt",
        recipient=None,
        critic_score=10,
        grounding_flags=["unverified metric"],
    )
    _seed_company_draft(
        company_name="ReadyYC",
        source="yc",
        website="https://readyyc.ai",
        source_url="https://www.ycombinator.com/companies/readyyc",
        recipient="founders@readyyc.ai",
        critic_score=7,
    )
    p = queue.pending()
    assert len(p["pitches"]) == 2
    # Missing recipient sorted last even though critic_score=10 > 7
    assert [x["company"] for x in p["pitches"]] == ["ReadyYC", "MissingRcptYC"]

    missing = p["pitches"][1]["origin"]
    assert missing["category"] == "pitch"
    assert missing["source_label"] == "Y Combinator directory"
    assert missing["state"] == "missing_email"
    assert missing["state_label"] == "Needs email address"
    assert "Y Combinator directory" in missing["found"]
    assert any("grounding warning" in d for d in missing["done"])
    assert "Company website researched" in missing["done"]


def test_job_post_company_categorized_as_job_email(tmp_db):
    cid, did = _seed_company_draft(
        company_name="PostHiringCo",
        source="linkedin_job",
        source_url="https://www.linkedin.com/posts/posthiring_ai-123",
        recipient="jobs@posthiring.ai",
        kind="pitch",  # legacy kind saved by jobs.py
    )
    with db.connect() as c:
        c.execute(
            """INSERT INTO job_posts(url, company_id, company_name, job_title, jd_text, recipient, status, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                "https://www.linkedin.com/posts/posthiring_ai-123",
                cid,
                "PostHiringCo",
                "AI Engineer",
                "JD",
                "jobs@posthiring.ai",
                "drafted",
                db.now(),
                db.now(),
            ),
        )
    p = queue.pending()
    assert len(p["pitches"]) == 0
    assert len(p["job_emails"]) == 1
    item = p["job_emails"][0]
    assert item["id"] == did
    assert item["origin"]["category"] == "job_email"
    assert item["origin"]["source_label"] == "LinkedIn post/link you gave"
    assert "Job post you gave" in item["origin"]["found"]


def test_kind_job_uses_linked_job_source(tmp_db):
    jid = _seed_job(source="ats:lever", url="https://jobs.lever.co/acme/1", title="Founding AI Engineer", status="applied")
    _seed_company_draft(
        company_name="Acme AI",
        source="yc",
        recipient="hiring@acme.ai",
        kind="job",
        job_id=jid,
    )
    p = queue.pending()
    assert len(p["job_emails"]) == 1
    o = p["job_emails"][0]["origin"]
    assert o["category"] == "job_email"
    assert o["source_label"] == "Company careers page (Lever) (hiring contact)"
    assert "Founding AI Engineer" in o["found"]


def test_followup_in_followups_list_and_attach_cv_default(tmp_db):
    _seed_company_draft(
        company_name="FollowCo",
        source="hn_launch",
        recipient="founder@followco.ai",
        kind="followup",
    )
    p = queue.pending()
    assert len(p["followups"]) == 1
    assert p["followups"][0]["origin"]["category"] == "followup"
    assert p["followups"][0]["origin"]["source_label"] == "Launch HN"

    did = p["followups"][0]["id"]
    queue.approve("email", did)
    p2 = queue.pending()
    assert len(p2["followups"]) == 0
    assert len(p2["approved_emails"]) == 1
    assert p2["approved_emails"][0]["category"] == "followup"
    assert p2["approved_emails"][0]["attach_cv"] is False


def test_approve_email_with_recipient_validation_and_approved_tab(tmp_db):
    _, did = _seed_company_draft(company_name="NoRcptCo", source="producthunt", recipient=None)

    with pytest.raises(ValueError, match="invalid email address"):
        queue.approve("email", did, recipient="not-an-email")

    with pytest.raises(ValueError, match="invalid email address"):
        queue.approve("email", did, recipient="   ")

    queue.approve("email", did, recipient="  team@norcpt.ai ")
    with db.connect() as c:
        row = c.execute("SELECT recipient, status FROM drafts WHERE id=?", (did,)).fetchone()
    assert row["recipient"] == "team@norcpt.ai"
    assert row["status"] == "approved"

    p = queue.pending()
    assert len(p["approved_emails"]) == 1
    ae = p["approved_emails"][0]
    assert ae["id"] == did
    assert ae["recipient"] == "team@norcpt.ai"
    assert ae["category"] == "pitch"
    assert ae["attach_cv"] is False  # cold pitches: CV off by default


def test_queue_email_send_and_unapprove_routes(tmp_db, monkeypatch):
    from outreach import dashboard

    _, did_approved = _seed_company_draft(company_name="SendReadyCo", recipient="ceo@sendready.ai", status="approved")
    _, did_draft = _seed_company_draft(company_name="StillDraftCo", recipient="ceo@draft.ai", status="draft")

    calls: list[tuple[int, bool]] = []

    def _fake_send(draft_id: int, attach_cv: bool = True) -> str:
        calls.append((draft_id, attach_cv))
        return "ceo@sendready.ai"

    monkeypatch.setattr(mailer, "send_draft", _fake_send)
    client = dashboard.app.test_client()

    # Non-approved draft refused
    r_refuse = client.post(
        f"/queue/email/{did_draft}/send",
        data={"csrf": dashboard.CSRF, "attach_cv": "1"},
        headers={"HX-Request": "true"},
    )
    assert r_refuse.status_code == 200
    assert "not approved" in r_refuse.get_data(as_text=True).lower()
    assert calls == []

    # Approved draft sends with attach_cv=True when "1"
    r_ok = client.post(
        f"/queue/email/{did_approved}/send",
        data={"csrf": dashboard.CSRF, "attach_cv": "1"},
        headers={"HX-Request": "true"},
    )
    assert r_ok.status_code == 200
    assert calls == [(did_approved, True)]
    assert "Sent to ceo@sendready.ai" in r_ok.get_data(as_text=True)

    # SendBlocked -> error notice, no crash
    def _blocked(draft_id: int, attach_cv: bool = True) -> str:
        raise mailer.SendBlocked("daily send cap reached (10)")

    monkeypatch.setattr(mailer, "send_draft", _blocked)
    r_blk = client.post(
        f"/queue/email/{did_approved}/send",
        data={"csrf": dashboard.CSRF},
        headers={"HX-Request": "true"},
    )
    assert r_blk.status_code == 200
    assert "daily send cap reached" in r_blk.get_data(as_text=True)

    # Unapprove moves approved draft back to draft
    r_un = client.post(
        f"/queue/email/{did_approved}/unapprove",
        data={"csrf": dashboard.CSRF},
        headers={"HX-Request": "true"},
    )
    assert r_un.status_code == 200
    with db.connect() as c:
        assert c.execute("SELECT status FROM drafts WHERE id=?", (did_approved,)).fetchone()["status"] == "draft"


def test_queue_page_renders_five_tabs_and_source_chip(tmp_db):
    from outreach import dashboard

    _seed_job(source="jobspy:indeed", company="IndeedJobCo")
    _seed_company_draft(company_name="PitchCo", source="yc", recipient="hi@pitch.ai")
    _seed_company_draft(company_name="ApprovedCo", source="techcrunch", recipient="hi@ap.ai", status="approved")

    client = dashboard.app.test_client()
    html = client.get("/queue").get_data(as_text=True)
    for label in (
        "Job applications",
        "Job emails",
        "Startup pitches",
        "Follow-ups",
        "Approved – ready to send",
    ):
        assert label in html, label
    assert 'data-filter-source="Indeed"' in html
    assert 'data-filter-source="Y Combinator directory"' in html
    assert "Add email &amp; approve" not in html  # PitchCo has recipient
