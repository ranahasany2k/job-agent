"""Offline tests for jobspy_source country mapping, site selection, and Glassdoor 403 skip."""
import sys
import types

from outreach.discovery import jobspy_source


def test_uae_country_name(monkeypatch):
    captured = []
    mod = types.ModuleType("jobspy")

    def fake_scrape(**kw):
        captured.append(kw)
        return None

    mod.scrape_jobs = fake_scrape
    monkeypatch.setitem(sys.modules, "jobspy", mod)

    jobspy_source.fetch(["ML Engineer"], ["United Arab Emirates"])
    assert len(captured) == 1
    assert captured[0]["country_indeed"] == "united arab emirates"

    captured.clear()
    jobspy_source.fetch(["ML Engineer"], ["UAE"])
    assert captured[0]["country_indeed"] == "united arab emirates"


def test_no_glassdoor_for_gulf():
    assert "glassdoor" not in jobspy_source.sites_for("Saudi Arabia")
    assert "glassdoor" not in jobspy_source.sites_for("United Arab Emirates")
    assert "glassdoor" not in jobspy_source.sites_for("UAE")
    assert "glassdoor" not in jobspy_source.sites_for("Pakistan")
    assert "glassdoor" in jobspy_source.sites_for("Remote")


def test_glassdoor_403_skipped_not_in_errors(monkeypatch, caplog):
    mod = types.ModuleType("jobspy")

    def fake_scrape(**kw):
        raise RuntimeError("Glassdoor returned HTTP 403")

    mod.scrape_jobs = fake_scrape
    monkeypatch.setitem(sys.modules, "jobspy", mod)

    with caplog.at_level("WARNING"):
        out = jobspy_source.fetch(["ML Engineer"], ["Remote"])
    assert out == []
    assert out.error is None
    assert "403" in caplog.text
