"""Offline tests for LinkedIn guest job search (outreach.discovery.linkedin_jobs)."""
from __future__ import annotations

import sys
import types

import pandas as pd

from outreach import discovery
from outreach.discovery import linkedin_jobs
from outreach.profile import LinkedInSearchConfig
from tests.helpers import fake_profile


def _df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def test_fetch_queries_linkedin_guest_no_credentials(monkeypatch):
    monkeypatch.setattr(linkedin_jobs, "QUERY_PAUSE", 0)
    calls = []

    def fake_scrape(**kw):
        calls.append(kw)
        if kw.get("is_remote") and kw.get("location") == "Worldwide":
            return _df([
                {
                    "site": "linkedin",
                    "job_url": "https://www.linkedin.com/jobs/view/1001/",
                    "job_url_direct": "",
                    "title": "AI Engineer",
                    "company": "Acme Remote",
                    "location": "Remote",
                    "description": "Python PyTorch",
                    "date_posted": "2026-12-01",
                    "is_easy_apply": True,
                },
                {
                    "site": "linkedin",
                    "job_url": "https://www.linkedin.com/jobs/view/1002/",
                    "job_url_direct": "https://boards.greenhouse.io/acme/jobs/2",
                    "title": "ML Engineer",
                    "company": "Acme ATS",
                    "location": "Remote (EMEA)",
                    "description": "PyTorch",
                    "date_posted": "2026-12-01",
                    "is_easy_apply": False,
                },
            ])
        return _df([
            # Duplicate of 1001 to verify URL dedupe
            {
                "site": "linkedin",
                "job_url": "https://www.linkedin.com/jobs/view/1001/",
                "job_url_direct": "",
                "title": "AI Engineer",
                "company": "Acme Remote",
                "location": "Remote",
                "description": "Python PyTorch",
                "date_posted": "2026-12-01",
                "is_easy_apply": True,
            },
            {
                "site": "linkedin",
                "job_url": "https://www.linkedin.com/jobs/view/1003/",
                "job_url_direct": "https://acme.ae/careers/3",
                "title": "Data Scientist",
                "company": "Gulf AI",
                "location": "Dubai, UAE",
                "description": "SQL Python",
                "date_posted": "2026-11-30",
                "is_easy_apply": False,
            },
        ])

    mod = types.ModuleType("jobspy")
    mod.scrape_jobs = fake_scrape
    monkeypatch.setitem(sys.modules, "jobspy", mod)

    cfg = LinkedInSearchConfig(
        roles=["AI Engineer"],
        locations=["Remote", "United Arab Emirates"],
        remote_only=False,
        hours_old=72,
        per_query=25,
        top_n=30,
    )
    leads = linkedin_jobs.fetch(cfg)
    assert leads.error is None
    assert len(calls) == 2

    forbidden = {"username", "password", "email", "cookies", "cookie", "session", "li_at", "credentials"}
    for c in calls:
        assert c["site_name"] == ["linkedin"]
        assert c["linkedin_fetch_description"] is True
        assert c["description_format"] == "markdown"
        assert c["verbose"] == 0
        assert not (forbidden & set(c.keys()))

    assert calls[0]["is_remote"] is True and calls[0]["location"] == "Worldwide"
    assert calls[1]["location"] == "United Arab Emirates" and "is_remote" not in calls[1]

    assert [l["url"] for l in leads] == [
        "https://www.linkedin.com/jobs/view/1001/",
        "https://www.linkedin.com/jobs/view/1002/",
        "https://www.linkedin.com/jobs/view/1003/",
    ]
    assert all(l["source"] == "linkedin_search" for l in leads)
    assert leads[0]["apply_type"] == "easy_apply"
    assert leads[1]["apply_type"] == "ats" and leads[1]["ats"] == "greenhouse"
    assert leads[2]["apply_type"] == "external"


def test_fetch_remote_only_passes_is_remote_for_all_locations(monkeypatch):
    monkeypatch.setattr(linkedin_jobs, "QUERY_PAUSE", 0)
    calls = []

    def fake_scrape(**kw):
        calls.append(kw)
        return _df([])

    mod = types.ModuleType("jobspy")
    mod.scrape_jobs = fake_scrape
    monkeypatch.setitem(sys.modules, "jobspy", mod)

    cfg = LinkedInSearchConfig(roles=["AI Engineer"], locations=["Pakistan"], remote_only=False)
    linkedin_jobs.fetch(cfg, remote_only=True)
    assert calls[0]["location"] == "Pakistan"
    assert calls[0]["is_remote"] is True


def test_fetch_429_stops_remaining_queries(monkeypatch):
    monkeypatch.setattr(linkedin_jobs, "QUERY_PAUSE", 0)
    calls = []

    def fake_scrape(**kw):
        calls.append((kw["search_term"], kw["location"]))
        if len(calls) == 2:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return _df([
            {
                "site": "linkedin",
                "job_url": "https://www.linkedin.com/jobs/view/1/",
                "title": "ML Engineer",
                "company": "Co",
                "location": "Dubai",
            }
        ])

    mod = types.ModuleType("jobspy")
    mod.scrape_jobs = fake_scrape
    monkeypatch.setitem(sys.modules, "jobspy", mod)

    cfg = LinkedInSearchConfig(roles=["ML Engineer", "Data Scientist"], locations=["Remote", "Pakistan"])
    leads = linkedin_jobs.fetch(cfg)
    assert len(calls) == 2  # stopped after 429 on 2nd query (4 total planned)
    assert len(leads) == 1
    assert leads.error and "429" in leads.error


def test_fetch_non_429_exception_does_not_stop_other_queries(monkeypatch):
    monkeypatch.setattr(linkedin_jobs, "QUERY_PAUSE", 0)
    calls = []

    def fake_scrape(**kw):
        calls.append(kw["search_term"])
        if kw["search_term"] == "BadRole":
            raise ValueError("temporary parse failure")
        return _df([
            {
                "site": "linkedin",
                "job_url": "https://www.linkedin.com/jobs/view/2/",
                "title": "AI Engineer",
                "company": "Co",
                "location": "Qatar",
            }
        ])

    mod = types.ModuleType("jobspy")
    mod.scrape_jobs = fake_scrape
    monkeypatch.setitem(sys.modules, "jobspy", mod)

    cfg = LinkedInSearchConfig(roles=["BadRole", "GoodRole"], locations=["Qatar"])
    leads = linkedin_jobs.fetch(cfg)
    assert calls == ["BadRole", "GoodRole"]
    assert len(leads) == 1
    assert leads.error and "temporary parse failure" in leads.error


def test_discovery_registers_linkedin_search_and_gulf_cities(monkeypatch):
    assert "linkedin_search" in discovery.SOURCES
    assert discovery.region_match("Doha, Qatar", ["Qatar"]) is True
    assert discovery.region_match("Kuwait City", ["Kuwait"]) is True
    assert discovery.region_match("Manama", ["Bahrain"]) is True
    assert discovery.region_match("Muscat", ["Oman"]) is True

    monkeypatch.setattr(linkedin_jobs, "QUERY_PAUSE", 0)

    def fake_scrape(**kw):
        return _df([
            {
                "site": "linkedin",
                "job_url": "https://www.linkedin.com/jobs/view/10/",
                "title": "ML Engineer",
                "company": "Doha AI",
                "location": "Doha",
            },
            {
                "site": "linkedin",
                "job_url": "https://www.linkedin.com/jobs/view/11/",
                "title": "ML Engineer",
                "company": "Berlin AI",
                "location": "Berlin, Germany",
            },
        ])

    mod = types.ModuleType("jobspy")
    mod.scrape_jobs = fake_scrape
    monkeypatch.setitem(sys.modules, "jobspy", mod)

    # profile.regions does NOT include Qatar, but profile.linkedin_search.locations DOES.
    profile = fake_profile(
        regions=["Pakistan"],
        linkedin_search=LinkedInSearchConfig(roles=["ML Engineer"], locations=["Qatar"]),
    )
    leads, stats = discovery.collect(profile, ["linkedin_search"])
    assert [l["url"] for l in leads] == ["https://www.linkedin.com/jobs/view/10/"]
    assert stats["linkedin_search"] == 1
