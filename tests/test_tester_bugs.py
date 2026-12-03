"""Regression tests for the QA findings TEST-1/2/3/4/8/12/13 (docs/review/test.md)."""
from __future__ import annotations

from outreach import db, jobs, post_apply, settings
from outreach.apply import agent_apply
from outreach.discovery import jobspy_source
from tests.test_post_apply import _FakeResp

_POST_WITH_COMMENTS = """<!doctype html><html><head><title>Recruiter on LinkedIn: hiring ML engineers</title>
<script type="application/ld+json">{"@type": "SocialMediaPosting",
 "articleBody": "We are hiring ML engineers. Send your CV to jobs@realco.ai",
 "comment": [{"@type": "Comment", "text": "Interested Email: applicant1@mail.example.org"}]}</script></head>
<body><article data-test-id="main-feed-activity-card">
 <div data-test-id="main-feed-activity-card__commentary"><span class="attributed-text-segment-list__content">
 We are hiring ML engineers. Send your CV to jobs@realco.ai</span></div></article>
<section class="comments-section"><div class="comment">
 <span class="attributed-text-segment-list__content">Interested commenter2@mail.example.org</span></div></section>
</body></html>"""


def test_post_text_excludes_comment_emails(monkeypatch):
    url = "https://www.linkedin.com/posts/recruiter_hiring-activity-1"
    monkeypatch.setattr(post_apply.requests, "get", lambda u, **kw: _FakeResp(_POST_WITH_COMMENTS, 200, u))
    res = post_apply.fetch_public_post(url)
    assert res["error"] is None
    assert "jobs@realco.ai" in res["text"]
    assert "applicant1@mail.example.org" not in res["text"]
    assert "commenter2@mail.example.org" not in res["text"]


def _draft_with(pitch_subject: str):
    def fake_pitch(job, res, prev, critique):
        return {"subject": pitch_subject, "body": "Body", "linkedin_note": "n", "matched_requirements": [], "gaps": []}
    return fake_pitch


def test_job_post_draft_never_deletes_other_drafts(tmp_db, monkeypatch):
    monkeypatch.setattr(jobs, "_critic", lambda job, res, draft: {"score": 9, "unsupported_claims": []})
    j1 = jobs.create_job("https://www.linkedin.com/posts/a", "SameCo", "ML Engineer", "jd", "", "a@sameco.ai")
    monkeypatch.setattr(jobs, "_pitch", _draft_with("first"))
    jobs.process_job(j1, rounds=1)
    j2 = jobs.create_job("https://www.linkedin.com/posts/b", "SameCo", "Data Scientist", "jd", "", "b@sameco.ai")
    monkeypatch.setattr(jobs, "_pitch", _draft_with("second"))
    jobs.process_job(j2, rounds=1)
    with db.connect() as c:
        subjects = sorted(r[0] for r in c.execute("SELECT subject FROM drafts WHERE status='draft'"))
    assert subjects == ["first", "second"]
    # re-drafting the same post replaces only its own draft
    monkeypatch.setattr(jobs, "_pitch", _draft_with("first v2"))
    jobs.process_job(j1, rounds=1)
    with db.connect() as c:
        subjects = sorted(r[0] for r in c.execute("SELECT subject FROM drafts WHERE status='draft'"))
    assert subjects == ["first v2", "second"]


def test_unknown_company_is_unique_per_post(tmp_db, monkeypatch):
    monkeypatch.setattr(post_apply, "extract", lambda text, images=(): {
        "company": "", "job_title": "AI Engineer", "location": "", "remote": None, "apply_emails": [],
        "apply_url": None, "subject_hint": None, "requirements": [], "summary": "", "warnings": []})
    monkeypatch.setattr(jobs, "process_job", lambda job_id, rounds=None: None)
    r1 = post_apply.apply_from_post(text="Post one: hiring AI engineer")
    r2 = post_apply.apply_from_post(text="Post two: hiring AI engineer, different")
    with db.connect() as c:
        names = [c.execute("SELECT company_name FROM job_posts WHERE id=?", (r["job_id"],)).fetchone()[0] for r in (r1, r2)]
    assert names[0] != names[1]
    assert all(n.startswith("Unknown company (post ") for n in names)


def test_heuristic_draft_greeting_and_subject():
    d = jobs._heuristic({"company_name": "Unknown company (post ab12cd)", "job_title": "AI/ML Engineer", "url": ""})
    assert d["body"].startswith("Hi hiring team,")
    assert d["subject"] == "Application: AI/ML Engineer"
    d2 = jobs._heuristic({"company_name": "Careem", "job_title": "Data Scientist", "url": ""})
    assert d2["body"].startswith("Hi Careem hiring team,")
    assert d2["subject"] == "Application: Data Scientist - Careem"


def test_agy_fallback_model_is_valid():
    assert settings.AGY_FALLBACK_MODEL.startswith("gemini-4-hydrogen")


def test_linkedin_guest_rows_easy_apply_only_when_flagged():
    base = {"site": "linkedin", "job_url": "https://www.linkedin.com/jobs/view/1", "company": "TII",
            "title": "ML Engineer", "location": "Abu Dhabi", "description": ""}
    assert jobspy_source.row_to_lead({**base, "job_url_direct": None, "is_easy_apply": None})["apply_type"] == "external"
    assert jobspy_source.row_to_lead({**base, "job_url_direct": None, "is_easy_apply": True})["apply_type"] == "easy_apply"


class _Page:
    def __init__(self, html):
        self._html = html

    def content(self):
        return self._html


def test_cloudflare_interstitial_detected():
    assert agent_apply._cloudflare_seen(_Page("<h1>Additional Verification Required</h1>"))
    assert agent_apply._cloudflare_seen(_Page('<iframe src="https://challenges.cloudflare.com/x">'))
    assert not agent_apply._cloudflare_seen(_Page("<h1>Senior ML Engineer</h1><form></form>"))


def test_infra_error_regex():
    for msg in ("503 UNAVAILABLE model overloaded", "connect ECONNREFUSED 127.0.0.1:9222", "worker exited rc=1",
                "TimeoutError: timed out after 600s"):
        assert agent_apply._INFRA_ERR_RE.search(msg), msg
    assert not agent_apply._INFRA_ERR_RE.search("model returned invalid JSON")
