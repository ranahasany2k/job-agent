"""Offline tests for job discovery. No network, no IMAP, no browser."""
import json
import sys
import types
from pathlib import Path

import pytest

from outreach import discovery
from outreach.discovery import ats_boards, jobspy_source, linkedin_alerts, wellfound
from outreach.profile import load_profile
from tests.helpers import fake_profile

FIX = Path(__file__).parent / "fixtures"
KEYS = {"source", "url", "company", "title", "location", "description", "posted_at", "apply_type", "ats"}


def _load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _check_keys(leads):
    assert leads
    for l in leads:
        assert set(l) == KEYS
        assert l["url"].startswith("http") and l["title"] and l["company"]


# ---- ATS parsers -----------------------------------------------------------
def test_parse_greenhouse():
    leads = ats_boards.parse_greenhouse(_load("greenhouse.json"), "acme")
    _check_keys(leads)
    assert all(l["apply_type"] == "ats" and l["ats"] == "greenhouse" for l in leads)
    assert all(l["source"] == "ats:greenhouse" for l in leads)


def test_parse_lever():
    leads = ats_boards.parse_lever(_load("lever.json"), "acme")
    _check_keys(leads)
    assert all(l["apply_type"] == "ats" and l["ats"] == "lever" for l in leads)


def test_parse_ashby():
    leads = ats_boards.parse_ashby(_load("ashby.json"), "acme")
    _check_keys(leads)
    assert all(l["apply_type"] == "ats" and l["ats"] == "ashby" for l in leads)


def test_title_filter_keywords():
    roles = ["Machine Learning Engineer", "Data Scientist"]
    assert ats_boards.title_matches("Senior Machine Learning Engineer", roles)
    assert ats_boards.title_matches("Data Scientist, Growth", roles)
    assert not ats_boards.title_matches("Account Executive", roles)


def test_ats_fetch_uses_fetch_and_reports_errors(monkeypatch):
    from outreach import fetch

    calls = []

    def fake_get_json(url, **kw):
        calls.append(url)
        if "bad" in url:
            raise fetch.FetchError("blocked by robots.txt: " + url)
        if "greenhouse" in url:
            return _load("greenhouse.json")
        return {"jobs": []} if "ashby" in url else []

    monkeypatch.setattr(fetch, "get_json", fake_get_json)
    p = fake_profile(target_roles=["engineer", "scientist", "research", "ml", "machine", "manager"],
                     ats_companies={"greenhouse": ["acme", "bad"], "lever": [], "ashby": []})
    out = ats_boards.fetch(p)
    assert any("boards-api.greenhouse.io/v1/boards/acme/jobs?content=true" in c for c in calls)
    assert out.error and "robots" in out.error
    assert isinstance(out, list) and len(out) >= 1


# ---- LinkedIn alerts -------------------------------------------------------
def test_linkedin_parse_fixture():
    leads = linkedin_alerts.parse((FIX / "linkedin_alert.eml").read_bytes())
    _check_keys(leads)
    assert [l["url"] for l in leads] == [
        "https://www.linkedin.com/jobs/view/4012345678/",
        "https://www.linkedin.com/jobs/view/4023456789/",
        "https://www.linkedin.com/jobs/view/4034567890/",
    ]
    by = {l["title"]: l for l in leads}
    assert by["Machine Learning Engineer"]["company"] == "Acme AI"
    assert by["Machine Learning Engineer"]["location"] == "Dubai, United Arab Emirates (Hybrid)"
    assert by["Senior Data Scientist"]["company"] == "Globex Corporation"
    assert by["Senior Data Scientist"]["location"] == "Riyadh, Saudi Arabia (Remote)"
    assert by["Computer Vision Engineer"]["location"] == "Lahore, Pakistan"
    assert by["Machine Learning Engineer"]["apply_type"] == "easy_apply"
    assert by["Senior Data Scientist"]["apply_type"] == "external"
    assert all(l["source"] == "linkedin_alerts" and l["ats"] is None for l in leads)


def test_linkedin_fetch_missing_creds(monkeypatch):
    import imaplib

    monkeypatch.setattr(linkedin_alerts, "SMTP_USER", "")
    monkeypatch.setattr(linkedin_alerts, "SMTP_PASSWORD", "")
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *a, **k: pytest.fail("must not connect"))
    assert linkedin_alerts.fetch() == []


def test_linkedin_fetch_readonly(monkeypatch):
    import imaplib

    raw = (FIX / "linkedin_alert.eml").read_bytes()
    log = []

    class FakeIMAP:
        def __init__(self, host, port):
            log.append(("connect", host, port))

        def login(self, u, p):
            log.append(("login",))

        def select(self, box, readonly=False):
            log.append(("select", box, readonly))
            return "OK", [b"1"]

        def search(self, charset, *crit):
            log.append(("search",) + crit)
            return "OK", [b"1"]

        def fetch(self, num, what):
            log.append(("fetch", what))
            return "OK", [(b"1 (RFC822 {1})", raw), b")"]

        def logout(self):
            log.append(("logout",))

        def __getattr__(self, name):  # store/copy/expunge etc. must never be used
            pytest.fail("write operation used: " + name)

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(linkedin_alerts, "SMTP_USER", "u@example.com")
    monkeypatch.setattr(linkedin_alerts, "SMTP_PASSWORD", "x")
    leads = linkedin_alerts.fetch(days=2)
    assert len(leads) == 3
    assert ("connect", "imap.gmail.com", 993) in log
    assert ("select", "INBOX", True) in log
    assert all("PEEK" in str(e[1]) for e in log if e[0] == "fetch")


def test_linkedin_parse_plain_layout():
    raw = (b"From: a@linkedin.com\r\nSubject: x\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
           b"<html><div><a href='https://www.linkedin.com/comm/jobs/view/77/?x=1'>Role X</a>"
           b"<p>Co Y</p><p>Karachi, Pakistan</p></div></html>")
    (lead,) = linkedin_alerts.parse(raw)
    assert (lead["title"], lead["company"], lead["location"]) == ("Role X", "Co Y", "Karachi, Pakistan")
    assert lead["url"] == "https://www.linkedin.com/jobs/view/77/"


def test_linkedin_summary_badges_stripped():
    html = ("<html><a href='https://www.linkedin.com/comm/jobs/view/5/'>Dev Newcastle Ltd · Lahore Actively recruiting"
            " Easy Apply</a><a href='https://www.linkedin.com/comm/jobs/view/5/?z'>Dev</a></html>")
    raw = ("From: a@linkedin.com\r\nSubject: x\r\nContent-Type: text/html; charset=utf-8\r\n\r\n" + html).encode()
    (lead,) = linkedin_alerts.parse(raw)
    assert (lead["company"], lead["location"], lead["apply_type"]) == ("Newcastle Ltd", "Lahore", "easy_apply")


# ---- Wellfound parsing -----------------------------------------------------
WF_HTML = """<html><body>
<h1 class="jobTitle_x">Founding ML Engineer</h1>
<a href="/company/acme-ai">Acme AI</a>
<span data-test="location">Remote</span>
<div data-test="job-description">Build models. Python, PyTorch.</div>
<a href="https://jobs.lever.co/acme/123">Apply on lever</a>
</body></html>"""


def test_wellfound_parse_job_html():
    lead = wellfound.parse_job_html(WF_HTML, "https://wellfound.com/jobs/123-founding-ml-engineer")
    assert set(lead) == KEYS
    assert lead["title"] == "Founding ML Engineer" and lead["company"] == "Acme AI"
    assert lead["location"] == "Remote" and "PyTorch" in lead["description"]
    assert lead["apply_type"] == "external" and lead["ats"] == "lever"
    assert lead["source"] == "wellfound"


def test_wellfound_parse_job_html_native():
    html = "<html><h1>Data Scientist</h1><a href='/company/x'>X Co</a><button>Apply</button></html>"
    lead = wellfound.parse_job_html(html, "https://wellfound.com/jobs/9")
    assert lead["apply_type"] == "wellfound" and lead["ats"] is None


def test_wellfound_parse_search_links():
    html = ('<a href="/jobs/1-a">a</a><a href="/jobs/1-a">dup</a><a href="/role/l/x/y">no</a>'
            '<a href="https://wellfound.com/jobs/2-b">b</a><a href="/jobs">all</a>')
    assert wellfound.parse_search_links(html) == [
        "https://wellfound.com/jobs/1-a", "https://wellfound.com/jobs/2-b"]


def test_wellfound_missing_session(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(wellfound, "SESSIONS_DIR", tmp_path)
    with caplog.at_level("WARNING"):
        assert wellfound.fetch(["ML Engineer"]) == []
    assert "wellfound" in caplog.text.lower()


# ---- jobspy ---------------------------------------------------------------
def test_jobspy_never_linkedin():
    assert set(jobspy_source.SITES) == {"indeed", "glassdoor", "google"}


def test_jobspy_row_mapping():
    row = {"site": "indeed", "job_url": "https://indeed.com/viewjob?jk=1",
           "job_url_direct": "https://boards.greenhouse.io/acme/jobs/1",
           "title": "ML Engineer", "company": "Acme", "location": "Dubai, AE", "description": "d",
           "date_posted": "2026-11-28"}
    l = jobspy_source.row_to_lead(row)
    assert set(l) == KEYS and l["apply_type"] == "ats" and l["ats"] == "greenhouse"
    row2 = dict(row, job_url_direct=None, date_posted=None, description=None)
    l2 = jobspy_source.row_to_lead(row2)
    assert l2["apply_type"] == "external" and l2["posted_at"] is None and l2["description"] == ""
    l3 = jobspy_source.row_to_lead(dict(row2, site="linkedin", is_easy_apply=True))
    assert l3["apply_type"] == "easy_apply"


def test_jobspy_failure_is_error_string(monkeypatch):
    monkeypatch.setitem(sys.modules, "jobspy", None)  # simulates a missing package
    out = jobspy_source.fetch(["ML Engineer"], ["Remote"])
    assert out == [] and out.error


def test_jobspy_site_error_is_caught(monkeypatch):
    mod = types.ModuleType("jobspy")

    def boom(**kw):
        assert "linkedin" not in kw["site_name"]
        raise RuntimeError("403 blocked")

    mod.scrape_jobs = boom
    monkeypatch.setitem(sys.modules, "jobspy", mod)
    out = jobspy_source.fetch(["ML Engineer"], ["Remote"])
    assert out == [] and "403" in out.error


# ---- region filter ---------------------------------------------------------
@pytest.mark.parametrize("loc,regions,expected", [
    ("Dubai", ["United Arab Emirates"], True),
    ("Riyadh, KSA", ["Saudi Arabia"], True),
    ("Khobar", ["Saudi Arabia"], True),
    ("Abu Dhabi", ["Saudi Arabia", "United Arab Emirates"], True),
    ("Karachi, Sindh", ["Pakistan"], True),
    ("Pakistan", ["Pakistan"], True),
    ("Anywhere - Remote", ["Pakistan"], True),
    ("Berlin, Germany", ["Saudi Arabia", "United Arab Emirates", "Pakistan"], False),
    ("Dubai", ["Pakistan"], False),
    ("", ["Pakistan"], False),
    ("New York", ["Remote"], False),
    ("Remote", ["Remote"], True),
])
def test_region_match(loc, regions, expected):
    assert discovery.region_match(loc, regions) is expected


# ---- collect ---------------------------------------------------------------
def _lead(src, loc, url):
    return {"source": src, "url": url, "company": "C", "title": "T", "location": loc, "description": "",
            "posted_at": None, "apply_type": "external", "ats": None}


def test_collect_isolates_failures_and_filters(monkeypatch):
    def ok(p):
        return [_lead("ats", "Dubai", "https://a/1"), _lead("ats", "Berlin", "https://a/2")]

    def boom(p):
        raise RuntimeError("kaboom")

    def li(p):
        return [_lead("linkedin_alerts", "Berlin", "https://l/1")]

    monkeypatch.setattr(discovery, "SOURCES", {"ats": ok, "jobspy": boom, "linkedin_alerts": li})
    leads, stats = discovery.collect(fake_profile(regions=["United Arab Emirates"]))
    assert {l["url"] for l in leads} == {"https://a/1", "https://l/1"}  # Berlin ats dropped, alerts kept
    assert stats["ats"] == 1 and stats["linkedin_alerts"] == 1
    assert isinstance(stats["jobspy"], str) and "kaboom" in stats["jobspy"]


def test_collect_selected_sources_and_unknown(monkeypatch):
    monkeypatch.setattr(discovery, "SOURCES", {"ats": lambda p: [], "jobspy": lambda p: [1 / 0]})
    leads, stats = discovery.collect(fake_profile(), ["ats", "nope"])
    assert stats["ats"] == 0 and "unknown" in stats["nope"] and "jobspy" not in stats


def test_collect_surfaces_source_error_attr(monkeypatch):
    def src(p):
        r = discovery.Leads()
        r.error = "blocked by robots.txt"
        return r

    monkeypatch.setattr(discovery, "SOURCES", {"ats": src})
    _, stats = discovery.collect(fake_profile(), ["ats"])
    assert "robots" in stats["ats"]


# ---- profile ats_companies ------------------------------------------------
def test_profile_ats_companies_loaded(tmp_profile):
    p = load_profile()
    assert set(p.ats_companies) == {"greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "teamtailor"}
    assert all(isinstance(v, list) for v in p.ats_companies.values())
    assert sum(len(v) for v in p.ats_companies.values()) >= 6


def test_profile_ats_companies_default():
    from outreach.profile import Profile
    assert Profile().ats_companies == {
        "greenhouse": [], "lever": [], "ashby": [],
        "smartrecruiters": [], "recruitee": [], "teamtailor": [],
    }


def test_wellfound_external_uses_ats_url_and_keeps_wellfound_in_desc():
    wf_url = "https://wellfound.com/jobs/123-founding-ml-engineer"
    lead = wellfound.parse_job_html(WF_HTML, wf_url)
    assert lead["url"] == "https://jobs.lever.co/acme/123"
    assert wf_url in lead["description"]


def test_collect_ats_passes_blank_location_while_keeping_region_match_strict(monkeypatch):
    def ats_src(p):
        return [
            _lead("ats:lever", "", "https://jobs.lever.co/acme/1"),
            _lead("ats:lever", "Berlin", "https://jobs.lever.co/acme/2"),
        ]

    def jobspy_src(p):
        return [_lead("jobspy", "", "https://indeed.com/viewjob?jk=9")]

    monkeypatch.setattr(discovery, "SOURCES", {"ats": ats_src, "jobspy": jobspy_src})
    leads, stats = discovery.collect(fake_profile(regions=["United Arab Emirates"]), ["ats", "jobspy"])
    assert [l["url"] for l in leads] == ["https://jobs.lever.co/acme/1"]
    assert stats["ats"] == 1
    assert stats["jobspy"] == 0
    assert discovery.region_match("", ["United Arab Emirates"]) is False


def test_linkedin_alerts_malformed_email_does_not_drop_others(monkeypatch):
    import imaplib

    good_raw = (FIX / "linkedin_alert.eml").read_bytes()
    bad_raw = b"From: a@linkedin.com\r\nSubject: bad\r\n\r\nbad"
    calls = {"n": 0}

    class FakeIMAP:
        def __init__(self, host, port):
            pass

        def login(self, u, p):
            pass

        def select(self, box, readonly=False):
            return "OK", [b"2"]

        def search(self, charset, *crit):
            return "OK", [b"1 2"]

        def fetch(self, num, what):
            return "OK", [(b"1 (RFC822 {1})", bad_raw if num == b"1" else good_raw), b")"]

        def logout(self):
            pass

    real_parse = linkedin_alerts.parse

    def flaky_parse(raw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("corrupt MIME")
        return real_parse(raw)

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(linkedin_alerts, "SMTP_USER", "u@example.com")
    monkeypatch.setattr(linkedin_alerts, "SMTP_PASSWORD", "x")
    monkeypatch.setattr(linkedin_alerts, "parse", flaky_parse)

    leads = linkedin_alerts.fetch(days=2)
    assert len(leads) == 3
