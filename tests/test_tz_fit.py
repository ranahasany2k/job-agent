"""Tests for timezone-overlap ranking (tz_fit) and its integration into matching."""
from __future__ import annotations

import pytest

from outreach import matching
from outreach.tz_fit import tz_fit
from tests.helpers import fake_profile


@pytest.mark.parametrize("location,description,expected", [
    ("Dubai", "", (2, "gulf/pk")),
    ("Dubai, United Arab Emirates", "", (2, "gulf/pk")),
    ("Riyadh, Saudi Arabia", "", (2, "gulf/pk")),
    ("Doha, Qatar", "", (2, "gulf/pk")),
    ("Kuwait City", "", (2, "gulf/pk")),
    ("Manama, Bahrain", "", (2, "gulf/pk")),
    ("Muscat, Oman", "", (2, "gulf/pk")),
    ("Lahore, Pakistan", "", (2, "gulf/pk")),
    ("Remote", "Open across GCC and MENA.", (2, "gulf/pk")),
    ("Remote", "Middle East or Abu Dhabi.", (2, "gulf/pk")),
    ("Remote (EMEA)", "", (1, "emea/asia overlap")),
    ("Remote", "Europe / UK / GMT / CET / CEST / EET overlap.", (1, "emea/asia overlap")),
    ("Remote", "Must overlap with IST or Singapore (UTC+4).", (1, "emea/asia overlap")),
    ("Worldwide", "Work async from anywhere in any timezone.", (1, "emea/asia overlap")),
    ("Remote, US only", "", (-3, "us-hours")),
    ("Remote", "U.S. only. Must be located in the United States.", (-3, "us-hours")),
    ("Remote", "Must be located in Canada. PST or PT hours.", (-3, "us-hours")),
    ("Remote", "Candidates must be authorized to work in the US.", (-3, "us-hours")),
    ("Remote", "EST / ET hours only. North America only / LATAM.", (-3, "us-hours")),
    ("Remote", "Remote US only, also open in UAE", (0, "mixed")),
    ("", "", (0, "unknown")),
    ("Berlin, Germany", "Great team and interesting ML problems.", (1, "emea/asia overlap")),
    ("Paris, Île-de-France, France", "Le poste est basé à Paris.", (1, "emea/asia overlap")),
    ("New York, NY", "We hire worldwide.", (-3, "us-hours")),
    ("Atlanta, GA", "", (-3, "us-hours")),
    ("Dubai, United Arab Emirates", "Partners in the United States, EST hours sometimes.", (2, "gulf/pk")),
    ("", "Open across Europe and remote.", (1, "emea/asia overlap")),
])
def test_tz_fit_cases(location, description, expected):
    assert tz_fit(location, description) == expected


def test_tz_fit_word_boundaries():
    # "oman" inside "woman", "est" inside "best", "uae" inside "evaluate" must not trigger.
    assert tz_fit("", "The best woman to evaluate the platform.") == (0, "unknown")


def test_heuristic_score_applies_tz_bonus_and_clamps():
    p = fake_profile(target_roles=["Machine Learning Engineer"], skills=["PyTorch", "Python"])
    gulf_job = {
        "title": "Machine Learning Engineer",
        "location": "Dubai, UAE",
        "description": "PyTorch Python",
    }
    us_job = {
        "title": "Machine Learning Engineer",
        "location": "Remote, US only",
        "description": "PyTorch Python",
    }
    g = matching.heuristic_score(gulf_job, p, "")
    u = matching.heuristic_score(us_job, p, "")
    assert 1 <= g["score"] <= 10 and 1 <= u["score"] <= 10
    assert g["score"] > u["score"]
    assert any("gulf/pk" in r for r in g["reasons"])
    assert any("us-hours" in r for r in u["reasons"])

    # Clamp floor at 1 and ceiling at 10
    bad_us = {"title": "Accountant", "location": "Remote, US only", "description": "PST EST"}
    assert matching.heuristic_score(bad_us, p, "")["score"] == 1


def test_prompt_mentions_pakistan_timezone_preference():
    prompt = matching._prompt(
        {"title": "ML Engineer", "company": "Acme", "location": "Remote", "description": "PyTorch"},
        fake_profile(),
        "CV text",
    )
    low = prompt.lower()
    assert "utc+5" in low and "pakistan" in low
    assert "gulf" in low or "emea" in low


def test_generic_home_offsets():
    from outreach.tz_fit import location_offset, tz_fit
    assert tz_fit("Berlin, Germany", home_offset=1) == (2, "near")
    assert tz_fit("London, UK", home_offset=1) == (2, "near")
    assert tz_fit("Dubai, United Arab Emirates", home_offset=1) == (1, "overlap")
    assert tz_fit("San Francisco, CA", home_offset=1)[1] == "far"
    assert tz_fit("Remote", home_offset=-5) == (0, "unknown")
    assert location_offset("Bengaluru, Karnataka, India") == 5.5
    # Pakistan/Gulf homes keep the tuned rules and labels
    assert tz_fit("Dubai, UAE", home_offset=5)[1] == "gulf/pk"
