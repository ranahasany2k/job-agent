"""Today page, nav order, LinkedIn Jobs 'Find people', readable Needs-you reasons."""
from __future__ import annotations

import json

from outreach import db, linkedin_top
from tests.test_queue_origin import _seed_company_draft, _seed_job


def _client():
    from outreach import dashboard
    return dashboard, dashboard.app.test_client()


def test_root_redirects_to_today_and_counts(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", tmp_path / "top.json")
    dashboard, client = _client()
    r = client.get("/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/today")
    _seed_job(title="CV Engineer")
    _seed_company_draft(company_name="PitchCo", website="https://pitchco.ai", recipient=None)
    html = client.get("/today").get_data(as_text=True)
    assert "Job applications to review" in html and "Cold pitches to review" in html
    assert "1 need an email address" in html
    assert "No LinkedIn search yet" in html
    assert 'id="stats-strip"' in html


def test_today_top_jobs_link_to_people(tmp_db, tmp_path, monkeypatch):
    p = tmp_path / "top.json"
    p.write_text(json.dumps([{"rank": 1, "score": 9, "tz": "gulf/pk", "title": "ML Engineer", "company": "ai71",
                              "location": "Abu Dhabi", "url": "https://www.linkedin.com/jobs/view/1"}]), encoding="utf-8")
    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", p)
    _, client = _client()
    html = client.get("/today").get_data(as_text=True)
    assert "linkedin.com/search/results/people" in html and "ai71" in html and "Apply yourself" in html


def test_nav_order_and_labels(tmp_db):
    dashboard, _ = _client()
    keys = [k for k, *_ in dashboard.NAV]
    assert keys[0] == "today" and keys[1] == "queue"
    labels = [lbl for _, _, lbl, _ in dashboard.NAV]
    assert "People" in labels and "LinkedIn messages" in labels and "Startups (pitch)" in labels


def test_needs_you_reason_is_readable(tmp_db):
    _, client = _client()
    jid = _seed_job(status="needs_you", title="Agent Job")
    with db.connect() as c:
        c.execute("INSERT INTO needs_you (job_id, reason, question, created_at) VALUES (?,?,?,?)",
                  (jid, "missing_answer", "Notice period?", db.now()))
    html = client.get("/needs_you").get_data(as_text=True)
    assert "A question needs your answer" in html
