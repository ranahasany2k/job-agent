"""Per-job hub: every job gets apply-yourself / email-HR / connections options."""
import json

import pytest


def _job(**kw):
    from outreach import hunter_db
    lead = {"source": "linkedin_search", "url": "https://www.linkedin.com/jobs/view/123/", "company": "Acme AI",
            "title": "ML Engineer", "location": "Dubai", "description": "Send your CV to careers@acme.ai or ping security@acme.ai",
            "apply_type": "external", "website": "https://acme.ai"}
    lead.update(kw)
    jid, _ = hunter_db.upsert_job(lead)
    return jid


def _add_conn(name, company, role_tag="peer", email=None):
    from outreach import connections, db
    with db.connect() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(connections)")}
        data = {"full_name": name, "company": company, "company_norm": connections.norm_company(company),
                "position": "Recruiter" if role_tag == "hr" else "Engineer", "role_tag": role_tag, "seniority": 1,
                "email": email, "profile_url": f"https://www.linkedin.com/in/{name.lower().replace(' ', '')}"}
        data = {k: v for k, v in data.items() if k in cols}
        c.execute(f"INSERT INTO connections ({','.join(data)}) VALUES ({','.join('?' * len(data))})", tuple(data.values()))


def test_email_rank_blocks_wrong_mailboxes():
    from outreach.job_hub import email_rank
    assert email_rank("careers@acme.ai") == 0
    assert email_rank("hr@acme.ai") == 0
    assert email_rank("jane.doe@acme.ai") == 1
    assert email_rank("info@acme.ai") == 2
    for bad in ("security@acme.ai", "support@acme.ai", "noreply@acme.ai", "not-an-email", "x@example.com"):
        assert email_rank(bad) is None


def test_hr_emails_from_job_text_and_contacts(tmp_db):
    from outreach import hunter_db, job_hub
    jid = _job()
    _add_conn("Rita Recruiter", "Acme AI", role_tag="hr", email="rita@acme.ai")
    emails = job_hub.hr_emails(hunter_db.get_job(jid))
    addrs = [e["email"] for e in emails]
    assert addrs[0] == "careers@acme.ai"          # HR inbox ranks first
    assert "rita@acme.ai" in addrs
    assert "security@acme.ai" not in addrs        # never mail security@


def test_website_saved_on_job(tmp_db):
    from outreach import hunter_db
    jid = _job()
    assert hunter_db.get_job(jid)["website"] == "https://acme.ai"


def test_connection_counts(tmp_db):
    from outreach import job_hub
    _add_conn("A One", "Acme AI")
    _add_conn("B Two", "Acme AI", role_tag="hr")
    _add_conn("C Three", "Other Co")
    cc = job_hub.connection_counts(["Acme AI", "Nobody Inc"])
    assert cc["Acme AI"] == {"n": 2, "hr": 1}
    assert cc["Nobody Inc"]["n"] == 0


def test_hub_page_shows_all_options(tmp_db, tmp_profile):
    from outreach import dashboard
    jid = _job()
    _add_conn("A One", "Acme AI")
    html = dashboard.app.test_client().get(f"/job/{jid}").get_data(as_text=True)
    for text in ("Apply yourself", "Auto-apply", "Email HR directly", "Ask a connection", "careers@acme.ai", "A One",
                 "Draft cold email with CV"):
        assert text in html
    assert "security@acme.ai" not in html


def test_queue_and_linkedin_pages_show_job_actions(tmp_db, tmp_profile, tmp_path, monkeypatch):
    from outreach import dashboard, linkedin_top
    jid = _job()
    out = tmp_path / "top.json"
    out.write_text(json.dumps([{"rank": 1, "score": 9, "tz": "gulf/pk", "title": "ML Engineer", "company": "Acme AI",
                                "location": "Dubai", "url": "https://www.linkedin.com/jobs/view/123/",
                                "apply_type": "external", "reasons": []}]), encoding="utf-8")
    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", out)
    client = dashboard.app.test_client()
    page = client.get("/linkedin/jobs").get_data(as_text=True)
    assert f"/job/{jid}/auto-email" in page and "Apply yourself" in page and "Find HR emails" in page
    assert "linkedin.com/search/results/people" in page
    today = client.get("/today").get_data(as_text=True)
    assert f"/job/{jid}/auto-email" in today and "Connections" in today


def test_email_draft_route_rejects_bad_recipient(tmp_db, tmp_profile):
    from outreach import dashboard
    jid = _job()
    r = dashboard.app.test_client().post(f"/job/{jid}/email-draft",
                                         data={"csrf": dashboard.CSRF, "custom_email": "security@acme.ai"},
                                         follow_redirects=True)
    assert "General inboxes" in r.get_data(as_text=True)


def test_draft_for_job_links_draft_to_job(tmp_db, monkeypatch):
    from outreach import db, job_hub, jobs
    jid = _job()
    monkeypatch.setattr(jobs, "process_job", lambda jp, rounds=None: _fake_draft(jp))

    def _fake_draft(jp):
        with db.connect() as c:
            row = c.execute("SELECT company_id, recipient FROM job_posts WHERE id=?", (jp,)).fetchone()
            c.execute("INSERT INTO drafts (company_id, recipient, subject, body, status, created_at, updated_at, job_post_id)"
                      " VALUES (?,?,?,?,?,?,?,?)", (row["company_id"], row["recipient"], "s", "b", "draft", db.now(), db.now(), jp))

    did = job_hub.draft_for_job(jid, "careers@acme.ai")
    with db.connect() as c:
        d = c.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
    assert d["job_id"] == jid and d["kind"] == "job" and d["recipient"] == "careers@acme.ai" and d["status"] == "draft"
    with pytest.raises(ValueError):
        job_hub.draft_for_job(jid, "support@acme.ai")


def test_mark_applied(tmp_db, tmp_profile):
    from outreach import dashboard, hunter_db
    jid = _job()
    dashboard.app.test_client().post(f"/job/{jid}/applied", data={"csrf": dashboard.CSRF})
    assert hunter_db.get_job(jid)["status"] == "applied"


def test_all_jobs_page_lists_every_source_with_actions(tmp_db, tmp_profile):
    from outreach import dashboard
    a = _job()
    b = _job(source="jobspy:indeed", url="https://indeed.com/viewjob?jk=9", company="Beta Labs", title="Data Scientist")
    client = dashboard.app.test_client()
    html = client.get("/jobs/all").get_data(as_text=True)
    assert "Acme AI" in html and "Beta Labs" in html
    assert f"/job/{a}/auto-email" in html and f"/job/{b}/auto-email" in html
    only = client.get("/jobs/all?source=jobspy:indeed").get_data(as_text=True)
    assert "Beta Labs" in only and "Acme AI" not in only


def test_discover_uses_web_search_and_confirms_on_page(tmp_db, monkeypatch):
    from outreach import hunter_db, job_hub
    jid = _job(description="no emails here", website=None, url="https://www.linkedin.com/jobs/view/777/", company="Zeta Robotics")
    monkeypatch.setattr(job_hub, "lookup_website", lambda name: "")
    monkeypatch.setattr(job_hub, "_web_search_company", lambda job: {
        "website": "https://zeta.ai",
        "emails": [{"email": "talent@zeta.ai", "source_url": "https://zeta.ai/careers"},
                   {"email": "fake@zeta.ai", "source_url": "https://zeta.ai/x"}]})
    monkeypatch.setattr(job_hub, "site_emails", lambda w: [])
    monkeypatch.setattr(job_hub, "_confirmed_on_page", lambda e, u: e == "talent@zeta.ai")
    out = job_hub.discover(hunter_db.get_job(jid))
    assert out["website"] == "https://zeta.ai"
    assert [e["email"] for e in out["emails"]] == ["talent@zeta.ai"]   # unconfirmed address dropped
    assert hunter_db.get_job(jid)["website"] == "https://zeta.ai"     # saved for next time


def test_discover_falls_back_to_guess_flagged(tmp_db, monkeypatch):
    from outreach import hunter_db, job_hub
    jid = _job(description="", website="https://omega.io", url="https://www.linkedin.com/jobs/view/778/", company="Omega")
    monkeypatch.setattr(job_hub, "_web_search_company", lambda job: {})
    monkeypatch.setattr(job_hub, "site_emails", lambda w: [])
    out = job_hub.discover(hunter_db.get_job(jid))
    assert out["guessed"] and out["emails"][0]["email"] == "careers@omega.io"


def test_auto_email_one_click_flow(tmp_db, monkeypatch, tmp_path):
    from outreach import db, job_hub
    jid = _job()
    monkeypatch.setattr(job_hub, "site_emails", lambda w: [])
    monkeypatch.setattr(job_hub, "_web_search_company", lambda job: {})
    cv = tmp_path / "cv_acme.pdf"
    cv.write_bytes(b"%PDF")
    monkeypatch.setattr(job_hub, "ensure_tailored_cv", lambda job: str(cv))
    calls = {}

    def fake_draft(job_id, email, website=""):
        calls["email"] = email
        with db.connect() as c:
            return c.execute("INSERT INTO drafts (company_id, recipient, subject, body, status, created_at, updated_at, job_id, kind)"
                             " VALUES (NULL,?,?,?,?,?,?,?,?)", (email, "s", "b", "draft", db.now(), db.now(), job_id, "job")).lastrowid

    monkeypatch.setattr(job_hub, "draft_for_job", fake_draft)
    st = job_hub.auto_email(jid)
    assert st["status"] == "done" and calls["email"] == "careers@acme.ai" and st["cv"] == str(cv)


def test_send_attaches_tailored_cv(tmp_db, tmp_path):
    from outreach import db, hunter_db, mailer
    jid = _job()
    cv = tmp_path / "tailored.pdf"
    cv.write_bytes(b"%PDF")
    hunter_db.upsert_application(jid, cv_pdf=str(cv))
    with db.connect() as c:
        did = c.execute("INSERT INTO drafts (recipient, subject, body, status, created_at, updated_at, job_id)"
                        " VALUES ('a@b.co','s','b','approved',?,?,?)", (db.now(), db.now(), jid)).lastrowid
        d = c.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
    assert mailer.cv_for_draft(d) == cv


def test_auto_email_route_and_status(tmp_db, tmp_profile, monkeypatch):
    from outreach import dashboard, job_hub
    jid = _job()
    started = []
    monkeypatch.setattr(job_hub, "start_auto_email", lambda j: started.append(j) or True)
    client = dashboard.app.test_client()
    r = client.post(f"/job/{jid}/auto-email", data={"csrf": dashboard.CSRF})
    assert r.status_code == 302 and started == [jid]
    job_hub.auto_state[jid] = {"status": "running", "step": "Looking for HR / careers emails…"}
    html = client.get(f"/job/{jid}/auto-status").get_data(as_text=True)
    assert "Looking for HR" in html and "hx-trigger" in html
    job_hub.auto_state.pop(jid, None)


def test_lookup_website_prefers_clearbit_name_match(monkeypatch):
    import requests
    from outreach import job_hub

    class R:
        ok = True
        def __init__(self, data): self._d = data
        def json(self): return self._d

    monkeypatch.setattr(requests, "get", lambda url, **kw: R([{"name": "Other Corp", "domain": "other.com"},
                                                               {"name": "Technology Innovation Institute", "domain": "tii.ae"}]))
    assert job_hub.lookup_website("Technology Innovation Institute") == "https://tii.ae"


def test_general_inboxes_never_used_for_job_emails(tmp_db, monkeypatch):
    from outreach import hunter_db, job_hub
    assert not job_hub.is_recruiter_email("info@acme.ai")
    assert not job_hub.is_recruiter_email("hello@acme.ai")
    assert not job_hub.is_recruiter_email("contact@acme.ai")
    assert job_hub.is_recruiter_email("careers@acme.ai") and job_hub.is_recruiter_email("sara.khan@acme.ai")
    jid = _job(description="Questions? info@acme.ai", url="https://www.linkedin.com/jobs/view/901/")
    monkeypatch.setattr(job_hub, "site_emails", lambda w: ["info@acme.ai", "hello@acme.ai"])
    monkeypatch.setattr(job_hub, "_web_search_company", lambda job: {})
    out = job_hub.discover(hunter_db.get_job(jid))
    assert [e["email"] for e in out["emails"]] == ["careers@acme.ai"] and out["guessed"]
    with pytest.raises(ValueError):
        job_hub.draft_for_job(jid, "info@acme.ai")


def test_mailer_blocks_general_inbox_for_job_email(tmp_db, monkeypatch):
    from outreach import db, mailer
    monkeypatch.setattr(mailer, "SMTP_USER", "x@gmail.com")
    monkeypatch.setattr(mailer, "SMTP_PASSWORD", "pw")
    with db.connect() as c:
        did = c.execute("INSERT INTO drafts (recipient, subject, body, status, created_at, updated_at, kind)"
                        " VALUES ('info@acme.ai','s','b','approved',?,?,'job')", (db.now(), db.now())).lastrowid
    with pytest.raises(mailer.SendBlocked, match="general inbox"):
        mailer.send_draft(did)


def test_mailer_never_sends_to_support_or_security(tmp_db, monkeypatch):
    from outreach import db, mailer
    monkeypatch.setattr(mailer, "SMTP_USER", "x@gmail.com")
    monkeypatch.setattr(mailer, "SMTP_PASSWORD", "pw")
    with db.connect() as c:
        did = c.execute("INSERT INTO drafts (recipient, subject, body, status, created_at, updated_at, kind)"
                        " VALUES ('security@acme.ai','s','b','approved',?,?,'pitch')", (db.now(), db.now())).lastrowid
    with pytest.raises(mailer.SendBlocked, match="never emailed"):
        mailer.send_draft(did)
