"""Shared fixtures. Helpers importable from tests.helpers."""
import os
import shutil
from pathlib import Path

import pytest

os.environ.setdefault("HUNTER_SKIP_MIGRATE", "1")  # tests must never copy the real legacy DB

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def tmp_db(monkeypatch, tmp_path):
    """Isolated sqlite db (full hunter schema). Patches DB_PATH everywhere it is bound."""
    import outreach.db
    import outreach.hunter_db
    import outreach.settings

    path = tmp_path / "t.db"
    monkeypatch.setattr(outreach.settings, "DB_PATH", path)
    monkeypatch.setattr(outreach.db, "DB_PATH", path)
    outreach.hunter_db.init()
    return path


@pytest.fixture
def tmp_profile(monkeypatch, tmp_path):
    """Copy profile.yaml to tmp_path and point PROFILE_PATH at the copy."""
    import outreach.profile
    import outreach.settings

    dst = tmp_path / "profile.yaml"
    src = ROOT / "profile.yaml"
    shutil.copy(src if src.is_file() else ROOT / "profile.example.yaml", dst)
    monkeypatch.setattr(outreach.settings, "PROFILE_PATH", dst)
    monkeypatch.setattr(outreach.profile, "PROFILE_PATH", dst)
    return dst


@pytest.fixture(autouse=True)
def _legacy_run_budget(monkeypatch):
    """Older tests were written for the pre-budget run sizes; budget tests override these."""
    import outreach.settings as s

    monkeypatch.setattr(s, "HUNTER_MAX_PREPARE", 30)
    monkeypatch.setattr(s, "HUNTER_OUTREACH_MAX_NEW", 8)
    monkeypatch.setattr(s, "HUNTER_PREFILTER_MIN", 1)
    monkeypatch.setattr(s, "HUNTER_LLM_SCORE_CAP", 10_000)


@pytest.fixture(autouse=True)
def _sample_candidate(monkeypatch):
    """Tests always use the sample candidate facts, never the owner's private config.py."""
    import config_example
    from outreach import agents, jobs, settings, tailor
    for mod in (settings, agents, jobs, tailor):
        monkeypatch.setattr(mod, "CANDIDATE_PROFILE", config_example.CANDIDATE_PROFILE, raising=False)
