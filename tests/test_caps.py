"""Tests for outreach.apply.caps."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from outreach import hunter_db
from outreach.apply import caps


def _seed_applied(n: int, url_prefix: str, submitted_at: str, status: str = "applied") -> None:
    for i in range(n):
        job_id, _ = hunter_db.upsert_job({
            "source": "test",
            "url": f"{url_prefix}/{i}",
            "company": f"Co {url_prefix} {i}",
            "title": f"Role {i}",
            "location": "Remote",
        })
        hunter_db.upsert_application(job_id, status=status, submitted_at=submitted_at)


def test_kind_for():
    assert caps.kind_for({"url": "linkedin.com"}) == "linkedin"
    assert caps.kind_for({"url": "www.linkedin.com/jobs/view/1"}) == "linkedin"
    assert caps.kind_for({"url": "https://www.linkedin.com/jobs/view/1"}) == "linkedin"
    assert caps.kind_for({"url": "https://boards.greenhouse.io/acme/jobs/123"}) == "other"
    assert caps.kind_for({"url": ""}) == "other"
    assert caps.kind_for({}) == "other"


def test_linkedin_cap_at_15_does_not_block_other(tmp_db):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _seed_applied(15, "https://www.linkedin.com/jobs/view", today)
    assert caps.applies_today("linkedin") == 15
    assert caps.allowed("linkedin") is False
    assert caps.applies_today("other") == 0
    assert caps.allowed("other") is True


def test_other_cap_at_15_and_25(tmp_db):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _seed_applied(15, "https://boards.greenhouse.io/acme/jobs", today)
    assert caps.applies_today("other") == 15
    assert caps.allowed("other") is True

    _seed_applied(10, "https://jobs.lever.co/beta", today)
    assert caps.applies_today("other") == 25
    assert caps.allowed("other") is False


def test_yesterday_application_does_not_count(tmp_db):
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _seed_applied(15, "https://www.linkedin.com/jobs/view", yesterday)
    assert caps.applies_today("linkedin") == 0
    assert caps.allowed("linkedin") is True


def test_human_delay_calls_sleep_and_returns_seconds():
    recorded = []
    seconds = caps.human_delay(min_s=10, max_s=20, sleep=recorded.append)
    assert len(recorded) == 1
    assert 10 <= recorded[0] <= 20
    assert seconds == recorded[0]


def test_caps_read_from_settings_at_call_time(tmp_db, monkeypatch):
    import outreach.settings as settings

    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _seed_applied(1, "https://www.linkedin.com/jobs/view", today)
    assert caps.allowed("linkedin") is True

    monkeypatch.setattr(settings, "HUNTER_CAP_LINKEDIN", 1)
    assert caps.allowed("linkedin") is False


def test_caps_counts_submit_clicked_needs_you(tmp_db):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    j1, _ = hunter_db.upsert_job({
        "source": "test",
        "url": "https://www.linkedin.com/jobs/view/7001",
        "company": "UncCo",
        "title": "AI Eng",
        "location": "Remote",
    })
    hunter_db.upsert_application(j1, status="needs_you", submit_clicked_at=today)

    j2, _ = hunter_db.upsert_job({
        "source": "test",
        "url": "https://www.linkedin.com/jobs/view/7002",
        "company": "PreSubmitCo",
        "title": "AI Eng",
        "location": "Remote",
    })
    hunter_db.upsert_application(j2, status="needs_you")  # no submit_clicked_at (e.g. missing_answer)

    assert caps.applies_today("linkedin") == 1
