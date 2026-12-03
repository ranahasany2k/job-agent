"""Offline tests for SmartRecruiters, Recruitee, Teamtailor, and RemoteOK discovery."""
import json
from pathlib import Path

from outreach import discovery
from outreach.discovery import ats_boards, remoteok
from tests.helpers import fake_profile

FIX = Path(__file__).parent / "fixtures" / "boards"
KEYS = {"source", "url", "company", "title", "location", "description", "posted_at", "apply_type", "ats"}


def _load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def test_parse_smartrecruiters():
    leads = ats_boards.parse_smartrecruiters(_load("smartrecruiters.json"), "acme")
    assert len(leads) == 2
    first = leads[0]
    assert set(first) == KEYS
    assert first["title"] == "Senior ML Engineer"
    assert first["company"] == "Acme AI"
    assert first["url"] == "https://jobs.smartrecruiters.com/AcmeAI/744000101"
    assert first["location"] == "Riyadh, SA"
    assert first["source"] == "ats:smartrecruiters"
    assert first["apply_type"] == "ats"
    assert first["ats"] == "smartrecruiters"


def test_parse_recruitee():
    leads = ats_boards.parse_recruitee(_load("recruitee.json"), "Acme")
    assert len(leads) == 2
    first = leads[0]
    assert set(first) == KEYS
    assert first["title"] == "Computer Vision Engineer"
    assert first["company"] == "Acme"
    assert first["url"] == "https://acme.recruitee.com/o/computer-vision-engineer"
    assert first["location"] == "Dubai, United Arab Emirates"
    assert first["source"] == "ats:recruitee"
    assert first["apply_type"] == "ats"
    assert first["ats"] == "recruitee"


def test_parse_teamtailor():
    leads = ats_boards.parse_teamtailor(_load("teamtailor.json"), "Acme")
    assert len(leads) == 2
    first = leads[0]
    assert set(first) == KEYS
    assert first["title"] == "Founding ML Engineer"
    assert first["company"] == "Acme Nordic"
    assert first["url"] == "https://acme.teamtailor.com/jobs/1234567-founding-ml-engineer"
    assert "Remote" in first["location"]
    assert first["source"] == "ats:teamtailor"
    assert first["apply_type"] == "ats"
    assert first["ats"] == "teamtailor"


def test_parse_remoteok():
    leads = remoteok.parse(_load("remoteok.json"))
    assert len(leads) == 3
    first = leads[0]
    assert set(first) == KEYS
    assert first["title"] == "Senior AI Systems Engineer"
    assert first["company"] == "Acme Remote"
    assert first["url"] == "https://remoteok.com/remote-jobs/remote-senior-ai-systems-engineer-acme"
    assert first["location"] == "Remote"
    assert first["source"] == "remoteok"


def test_remoteok_skips_legal_notice(monkeypatch):
    from outreach import fetch

    raw = _load("remoteok.json")
    assert "position" not in raw[0]
    monkeypatch.setattr(fetch, "get_json", lambda url, **kw: raw)
    p = fake_profile(target_roles=["AI Systems Engineer", "Computer Vision Engineer"], regions=["Remote"])
    leads = discovery.SOURCES["remoteok"](p)
    assert len(leads) == 2
    assert {l["title"] for l in leads} == {"Senior AI Systems Engineer", "Computer Vision Engineer"}
    assert all(l["location"] == "Remote" for l in leads)


def test_ats_from_url_new_hosts():
    assert discovery.ats_from_url("https://jobs.smartrecruiters.com/X/1") == "smartrecruiters"
    assert discovery.ats_from_url("https://acme.recruitee.com/o/role") == "recruitee"
    assert discovery.ats_from_url("https://acme.teamtailor.com/jobs/1-role") == "teamtailor"


def test_ats_fetch_new_boards(monkeypatch):
    from outreach import fetch

    calls = []

    def fake_get_json(url, **kw):
        calls.append(url)
        if "smartrecruiters.com" in url:
            return _load("smartrecruiters.json")
        if "recruitee.com" in url:
            return _load("recruitee.json")
        if "teamtailor.com" in url:
            return _load("teamtailor.json")
        return {}

    monkeypatch.setattr(fetch, "get_json", fake_get_json)
    p = fake_profile(
        target_roles=["ML Engineer", "Computer Vision Engineer"],
        ats_companies={
            "greenhouse": [], "lever": [], "ashby": [],
            "smartrecruiters": ["acme"], "recruitee": ["acme"], "teamtailor": ["acme"],
        },
    )
    leads = ats_boards.fetch(p)
    assert len(leads) == 3
    assert any("api.smartrecruiters.com/v1/companies/acme/postings?limit=100" in c for c in calls)
    assert any("acme.recruitee.com/api/offers/" in c for c in calls)
    assert any("acme.teamtailor.com/jobs.json" in c for c in calls)


def test_remoteok_ats_lead_uses_apply_url():
    from outreach.discovery import remoteok
    data = [{"legal": "notice"},
            {"position": "ML Engineer", "url": "https://remoteok.com/remote-jobs/1", "company": "Acme",
             "apply_url": "https://boards.greenhouse.io/acme/jobs/123"},
            {"position": "Data Scientist", "url": "https://remoteok.com/remote-jobs/2", "company": "B",
             "apply_url": 42}]
    leads = remoteok.parse(data)
    assert leads[0]["url"] == "https://boards.greenhouse.io/acme/jobs/123"
    assert leads[0]["ats"] == "greenhouse"
    assert leads[1]["url"] == "https://remoteok.com/remote-jobs/2"


def test_smartrecruiters_null_job_description():
    from outreach.discovery.ats_boards import parse_smartrecruiters
    data = {"content": [{"id": "1", "name": "ML Engineer", "postingUrl": "https://jobs.smartrecruiters.com/X/1",
                         "company": {"name": "X"}, "location": {"country": None},
                         "jobAd": {"sections": {"jobDescription": None}}}]}
    assert parse_smartrecruiters(data)[0]["title"] == "ML Engineer"
