"""Job Hunter works for any field: role-specific text comes from profile.yaml, not from the code."""
from __future__ import annotations

import yaml

from outreach import profile as prof_mod
from outreach import sources
from outreach.matching import heuristic_score


def _write(path, **changes):
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw.update(changes)
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")


def test_headline_and_roles_from_profile(tmp_profile):
    _write(tmp_profile, headline="electrical engineer",
           target_roles=["Electrical Design Engineer", "Power Systems Engineer"], linkedin_search={})
    p = prof_mod.load_profile()
    assert prof_mod.headline(p) == "electrical engineer"
    assert p.linkedin_search.roles == ["Electrical Design Engineer", "Power Systems Engineer"]


def test_headline_defaults_to_first_target_role(tmp_profile):
    _write(tmp_profile, headline=None, target_roles=["Staff Accountant"])
    assert prof_mod.headline() == "Staff Accountant"


def test_utc_label_follows_home_offset(tmp_profile):
    _write(tmp_profile, home_utc_offset=-5)
    assert prof_mod.utc_label() == "UTC-5"
    _write(tmp_profile, home_utc_offset=5.5)
    assert prof_mod.utc_label() == "UTC+5.5"


def test_company_keywords_replace_ai_terms(tmp_profile):
    solar = "We build utility-scale solar farms and substations."
    ai = "We build LLM agents for machine learning teams."
    base_solar, base_ai = sources.fit_score(solar), sources.fit_score(ai)
    _write(tmp_profile, company_keywords=["solar", "substations?", "renewable"])
    assert sources.fit_score(solar) > base_solar
    assert sources.fit_score(ai) < base_ai


def test_skill_terms_flag_missing_field_skills(tmp_profile):
    _write(tmp_profile, skill_terms=["ETAP", "AutoCAD"], skills=["MATLAB"])
    p = prof_mod.load_profile()
    job = {"job_title": "Electrical Engineer", "description": "Must know ETAP and AutoCAD.", "location": ""}
    out = heuristic_score(job, p, cv="MATLAB")
    assert "ETAP" in out["missing"] and "AutoCAD" in out["missing"]


def test_outreach_text_has_no_hardcoded_ai_role():
    import inspect
    from outreach import agents, connections, jobs
    for mod in (connections, jobs, agents):
        src = inspect.getsource(mod)
        assert "AI/ML engineer" not in src and "UTC+5, remote" not in src
        assert "I'm an AI engineer" not in src and "job-seeking AI engineer" not in src
