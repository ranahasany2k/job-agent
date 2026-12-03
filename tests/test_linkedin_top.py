"""Tests for profile linkedin_search defaults, linkedin_top ranking/DB/JSON, CLI, and dashboard /linkedin/jobs."""
from __future__ import annotations

import json
import sys
import types

import pandas as pd
import pytest

from outreach import hunter, hunter_db, linkedin_top
from outreach.discovery import linkedin_jobs
from outreach.profile import LinkedInSearchConfig, Profile, load_profile
from tests.helpers import fake_profile


def test_profile_linkedin_search_defaults_on_old_yaml(tmp_profile):
    tmp_profile.write_text("name: Old Candidate\nskills: [Python]\n", encoding="utf-8")
    p = load_profile()
    assert isinstance(p.linkedin_search, LinkedInSearchConfig)
    assert "Machine Learning Engineer" in p.linkedin_search.roles
    assert "Remote" in p.linkedin_search.locations
    assert p.linkedin_search.remote_only is False
    assert p.linkedin_search.hours_old == 72
    assert p.linkedin_search.per_query == 25
    assert p.linkedin_search.top_n == 30
    assert isinstance(Profile().linkedin_search, LinkedInSearchConfig)


def test_profile_yaml_loads_linkedin_search_block(tmp_profile):
    p = load_profile()
    assert p.linkedin_search.roles
    assert p.linkedin_search.locations
    assert p.linkedin_search.hours_old == 72
    assert p.linkedin_search.top_n == 30


def test_rank_orders_gulf_above_us_only_and_sorts_by_posted_at():
    profile = fake_profile(
        target_roles=["Machine Learning Engineer"],
        skills=["Python", "PyTorch", "Docker"],
        linkedin_search=LinkedInSearchConfig(top_n=2),
    )
    leads = [
        {
            "source": "linkedin_search",
            "url": "https://www.linkedin.com/jobs/view/1/",
            "company": "US Corp",
            "title": "Machine Learning Engineer",
            "location": "Remote, US only",
            "description": "Python PyTorch Docker",
            "posted_at": "2026-12-02",
            "apply_type": "external",
            "ats": None,
        },
        {
            "source": "linkedin_search",
            "url": "https://www.linkedin.com/jobs/view/2/",
            "company": "Dubai Old",
            "title": "Machine Learning Engineer",
            "location": "Dubai, UAE",
            "description": "Python PyTorch Docker",
            "posted_at": "2026-11-30",
            "apply_type": "easy_apply",
            "ats": None,
        },
        {
            "source": "linkedin_search",
            "url": "https://www.linkedin.com/jobs/view/3/",
            "company": "Dubai New",
            "title": "Machine Learning Engineer",
            "location": "Dubai, UAE",
            "description": "Python PyTorch Docker",
            "posted_at": "2026-12-02",
            "apply_type": "easy_apply",
            "ats": None,
        },
    ]
    ranked = linkedin_top.rank(leads, profile, "")
    assert len(ranked) == 2
    assert [r["company"] for r in ranked] == ["Dubai New", "Dubai Old"]
    assert ranked[0]["tz"] == "gulf/pk"
    assert ranked[0]["score"] > 7


def test_run_top_writes_json_and_upserts_without_overwriting_existing_score(tmp_db, tmp_profile, tmp_path, monkeypatch):
    monkeypatch.setattr(linkedin_jobs, "QUERY_PAUSE", 0)
    out_json = tmp_path / "output" / "linkedin_top.json"
    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", out_json)
    monkeypatch.setattr(linkedin_top.matching, "cv_text", lambda: "Python PyTorch")

    # Seed an existing job that already has an LLM score of 9
    existing_id, _ = hunter_db.upsert_job({
        "source": "linkedin_search",
        "url": "https://www.linkedin.com/jobs/view/501/",
        "company": "Existing Co",
        "title": "AI Engineer",
        "location": "Remote (EMEA)",
        "description": "Python",
        "posted_at": "2026-12-01",
        "apply_type": "external",
        "ats": None,
    })
    hunter_db.set_job_score(existing_id, 9.0, ["LLM reason"])

    def fake_scrape(**kw):
        return pd.DataFrame([
            {
                "site": "linkedin",
                "job_url": "https://www.linkedin.com/jobs/view/501/",
                "job_url_direct": "",
                "title": "AI Engineer",
                "company": "Existing Co",
                "location": "Remote (EMEA)",
                "description": "Python",
                "date_posted": "2026-12-01",
                "is_easy_apply": False,
            },
            {
                "site": "linkedin",
                "job_url": "https://www.linkedin.com/jobs/view/502/",
                "job_url_direct": "",
                "title": "AI Systems Engineer",
                "company": "Gulf Co",
                "location": "Dubai, UAE",
                "description": "Python PyTorch",
                "date_posted": "2026-12-02",
                "is_easy_apply": True,
            },
        ])

    mod = types.ModuleType("jobspy")
    mod.scrape_jobs = fake_scrape
    monkeypatch.setitem(sys.modules, "jobspy", mod)

    results = linkedin_top.run_top(roles=["AI Engineer"], locations=["Remote"])
    assert len(results) == 2
    assert results[0]["rank"] == 1
    assert results[0]["company"] == "Gulf Co"
    assert results[0]["tz"] == "gulf/pk"
    assert set(results[0].keys()) == {
        "rank", "score", "tz", "title", "company", "location", "url", "posted_at", "apply_type", "reasons"
    }

    assert out_json.is_file()
    saved = json.loads(out_json.read_text(encoding="utf-8"))
    assert len(saved) == 2 and saved[0]["company"] == "Gulf Co"

    # Existing job keeps its prior score (9.0), new job gets heuristic score
    assert hunter_db.get_job(existing_id)["score"] == 9.0
    new_jobs = [j for j in hunter_db.jobs_by_status("new") if j["company"] == "Gulf Co"]
    assert len(new_jobs) == 1 and new_jobs[0]["score"] == results[0]["score"]


def test_hunter_cli_linkedin_top(monkeypatch, capsys):
    captured = {}

    def fake_run_top(**kw):
        captured.update(kw)
        return [{
            "rank": 1,
            "score": 9,
            "tz": "gulf/pk",
            "title": "ML Engineer",
            "company": "Gulf AI",
            "location": "Dubai",
            "url": "https://www.linkedin.com/jobs/view/99/",
            "posted_at": "2026-12-02",
            "apply_type": "easy_apply",
            "reasons": ["gulf/pk"],
        }]

    monkeypatch.setattr(linkedin_top, "run_top", fake_run_top)
    rc = hunter.main([
        "linkedin-top", "--remote", "--roles", "AI Engineer, ML Engineer",
        "--locations", "Remote, Qatar", "--hours", "24", "--top", "10",
    ])
    assert rc == 0
    assert captured["remote_only"] is True
    assert captured["roles"] == ["AI Engineer", "ML Engineer"]
    assert captured["locations"] == ["Remote", "Qatar"]
    assert captured["hours_old"] == 24
    assert captured["top_n"] == 10
    out = capsys.readouterr().out
    assert "ML Engineer" in out and "Gulf AI" in out and "gulf/pk" in out


def test_dashboard_linkedin_jobs_page_without_and_with_json(tmp_db, tmp_profile, tmp_path, monkeypatch):
    from outreach import dashboard

    out_json = tmp_path / "output" / "linkedin_top.json"
    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", out_json)
    client = dashboard.app.test_client()

    # Without JSON file
    r1 = client.get("/linkedin/jobs")
    assert r1.status_code == 200
    html1 = r1.get_data(as_text=True)
    assert "LinkedIn Jobs" in html1
    assert 'href="/linkedin/jobs"' in html1

    # With JSON file (including HTML chars to verify escaping)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps([
        {
            "rank": 1,
            "score": 9,
            "tz": "gulf/pk",
            "title": "AI <script>xss</script> Engineer",
            "company": "Acme & Co",
            "location": "Dubai, UAE",
            "url": "https://www.linkedin.com/jobs/view/777/",
            "posted_at": "2026-12-02",
            "apply_type": "easy_apply",
            "reasons": ["title matches 'AI Engineer'", "gulf/pk"],
        }
    ]), encoding="utf-8")

    r2 = client.get("/linkedin/jobs")
    assert r2.status_code == 200
    html2 = r2.get_data(as_text=True)
    assert "<script>xss</script>" not in html2
    assert "&lt;script&gt;xss&lt;/script&gt;" in html2
    assert "Acme &amp; Co" in html2
    assert "https://www.linkedin.com/jobs/view/777/" in html2
    assert "gulf/pk" in html2


def test_dashboard_linkedin_jobs_fetch_concurrency_guard(tmp_db, tmp_profile, monkeypatch):
    import threading
    from outreach import dashboard

    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow_run_top(**kw):
        calls.append(kw)
        started.set()
        release.wait(timeout=2.0)
        return []

    monkeypatch.setattr(linkedin_top, "run_top", slow_run_top)
    client = dashboard.app.test_client()

    r1 = client.post("/linkedin/jobs/fetch", data={
        "csrf": dashboard.CSRF,
        "roles": ["AI Engineer"],
        "locations": ["Remote"],
        "remote_only": "on",
        "hours_old": "24",
    }, follow_redirects=True)
    assert r1.status_code == 200
    assert "Fetching" in r1.get_data(as_text=True)
    assert started.wait(timeout=1.0)

    # Concurrent second request must be rejected while first is still running
    r2 = client.post("/linkedin/jobs/fetch", data={"csrf": dashboard.CSRF}, follow_redirects=True)
    assert r2.status_code == 200
    assert "already" in r2.get_data(as_text=True).lower()
    assert len(calls) == 1

    release.set()


def test_rank_breaks_score_ties_by_timezone_then_skills():
    from outreach import linkedin_top
    from tests.helpers import fake_profile

    profile = fake_profile()
    skills = " ".join(profile.skills)
    leads = [
        {"title": "Machine Learning Engineer", "company": "EU", "location": "Paris, France",
         "description": skills, "url": "u1", "posted_at": "2026-12-02"},
        {"title": "Machine Learning Engineer", "company": "Gulf", "location": "Dubai, United Arab Emirates",
         "description": skills, "url": "u2", "posted_at": "2026-12-01"},
    ]
    ranked = linkedin_top.rank(leads, profile, "", top_n=10)
    assert ranked[0]["_tz_bonus"] > ranked[1]["_tz_bonus"]
    assert [r["company"] for r in ranked] == ["Gulf", "EU"]


def test_fetch_accepts_short_hours_window(tmp_db, tmp_profile, monkeypatch):
    import threading
    from outreach import dashboard, linkedin_top
    got = {}
    done = threading.Event()

    def fake_run_top(**kw):
        got.update(kw)
        done.set()
        return []

    monkeypatch.setattr(linkedin_top, "run_top", fake_run_top)
    monkeypatch.setattr(dashboard, "_li_fetch_active", False)
    client = dashboard.app.test_client()
    client.post("/linkedin/jobs/fetch", data={"csrf": dashboard.CSRF, "hours_old": "5"})
    assert done.wait(timeout=2.0)
    assert got["hours_old"] == 5
    page = client.get("/linkedin/jobs").get_data(as_text=True)
    assert 'value="5"' in page and 'value="1"' in page
