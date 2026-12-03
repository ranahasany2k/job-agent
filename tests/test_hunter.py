"""Offline tests for nightly hunter pipeline, legacy migration, CLI, and DB helpers."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from outreach import db, discovery, hunter, hunter_db, migrate, settings, tailor as tailor_mod
from tests.helpers import fake_profile


def _setup_env(monkeypatch, tmp_path, leads=None):
    monkeypatch.setenv("OUTREACH_LLM", "none")
    import outreach.llm as llm_mod
    monkeypatch.setattr(llm_mod, "LLM_BACKEND", "none")

    prof = fake_profile(
        target_roles=["AI Engineer"],
        regions=["Remote"],
        skills=["Python", "PyTorch", "Docker", "LLM"],
    )
    monkeypatch.setattr(hunter, "load_profile", lambda: prof)
    monkeypatch.setattr(hunter.matching, "cv_text", lambda: "Python PyTorch Docker LLM")
    monkeypatch.setattr(hunter, "APPLICATIONS_DIR", tmp_path / "apps")
    monkeypatch.setattr(tailor_mod, "compile_latex", lambda tex, out: None)
    monkeypatch.setattr(hunter.pipeline, "run", lambda *a, **k: {"processed": {"drafted": 1}})
    if leads is not None:
        monkeypatch.setattr(hunter.discovery, "collect", lambda p, sources=None: (list(leads), {"fake": len(leads)}))
    return prof


def _lead(idx, title, company, desc, url=None):
    return {
        "source": "fake",
        "url": url or f"https://example.com/jobs/{idx}",
        "company": company,
        "title": title,
        "location": "Remote",
        "description": desc,
        "posted_at": None,
        "apply_type": "external",
        "ats": None,
    }


def test_run_puts_prepared_jobs_in_queue(tmp_db, tmp_path, monkeypatch):
    leads = [
        _lead(1, "AI Engineer", "Alpha", "Python PyTorch Docker"),   # heuristic score 9
        _lead(2, "AI Engineer", "Beta", "Python PyTorch"),           # heuristic score 8
        _lead(3, "Data Analyst", "Gamma", "Python PyTorch"),         # heuristic score 3
    ]
    _setup_env(monkeypatch, tmp_path, leads)

    stats = hunter.run_nightly()
    assert stats["fetched"] == 3
    assert stats["new"] == 3
    assert stats["matched"] == 2
    assert stats["prepared"] == 2
    assert stats["outreach_drafts"] == 1
    assert stats["followups"] == 0
    assert stats["errors"] == []

    queued = hunter_db.jobs_by_status("awaiting_approval")
    skipped = hunter_db.jobs_by_status("skipped")
    assert len(queued) == 2
    assert len(skipped) == 1
    assert skipped[0]["status_note"] == "score 3"

    for job in queued:
        app = hunter_db.get_application_by_job(job["id"])
        assert app is not None
        assert app["status"] == "awaiting_approval"
        assert app["cv_docx"] and Path(app["cv_docx"]).exists()
        assert app["cover_letter"] and len(app["cover_letter"].strip()) > 50

    with db.connect() as c:
        runs = c.execute("SELECT * FROM runs").fetchall()
    assert len(runs) == 1
    assert runs[0]["status"] == "ok"


def test_run_survives_source_and_llm_failure(tmp_db, tmp_path, monkeypatch):
    _setup_env(monkeypatch, tmp_path)
    # Force LLM calls to fail explicitly (not just backend='none')
    import outreach.llm as llm_mod
    monkeypatch.setattr(llm_mod, "LLM_BACKEND", "agy")
    monkeypatch.setattr(llm_mod, "available_backend", lambda: "agy")

    def boom(*a, **k):
        raise llm_mod.LLMError("llm down")

    monkeypatch.setattr(hunter.matching, "complete_json", boom)
    monkeypatch.setattr(tailor_mod, "complete_json", boom)

    good_leads = [
        _lead(10, "AI Engineer", "Delta", "Python PyTorch Docker"),
        _lead(11, "AI Engineer", "Epsilon", "Python PyTorch"),
    ]

    def ok_src(profile):
        return good_leads

    def bad_src(profile):
        raise RuntimeError("source timeout")

    monkeypatch.setattr(discovery, "SOURCES", {"jobspy": ok_src, "wellfound": bad_src})

    stats = hunter.run_nightly(sources=["jobspy", "wellfound"])
    assert stats["prepared"] == 2
    assert any("wellfound" in e for e in stats["errors"])

    queued = hunter_db.jobs_by_status("awaiting_approval")
    assert len(queued) == 2
    for job in queued:
        app = hunter_db.get_application_by_job(job["id"])
        assert Path(app["cv_docx"]).exists()
        assert len(app["cover_letter"].strip()) > 50

    with db.connect() as c:
        run_row = c.execute("SELECT status FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    assert run_row["status"] == "ok_with_errors"


def test_rerun_no_duplicates(tmp_db, tmp_path, monkeypatch):
    leads = [
        _lead(20, "AI Engineer", "Zeta", "Python PyTorch Docker"),
        _lead(21, "AI Engineer", "Eta", "Python PyTorch"),
    ]
    _setup_env(monkeypatch, tmp_path, leads)

    s1 = hunter.run_nightly()
    s2 = hunter.run_nightly()
    assert s1["prepared"] == 2
    assert s2["new"] == 0
    assert s2["prepared"] == 0

    with db.connect() as c:
        jobs_cnt = c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        apps_cnt = c.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
    assert jobs_cnt == 2
    assert apps_cnt == 2


def test_migrate_cap(tmp_db, tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(days=3)).isoformat()
    old_iso = (now - timedelta(days=45)).isoformat()

    ap_db = tmp_path / "applypilot.db"
    conn = sqlite3.connect(ap_db)
    conn.execute(
        "CREATE TABLE jobs (url TEXT, title TEXT, description TEXT, location TEXT, site TEXT, discovered_at TEXT)"
    )
    for i in range(25):
        conn.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?)",
            (f"https://example.com/ap/{i}", "AI Engineer", "Python PyTorch Docker", "Remote", "indeed", recent_iso),
        )
    for i in range(5):
        conn.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?)",
            (f"https://example.com/ap/old/{i}", "AI Engineer", "Python PyTorch Docker", "Remote", "indeed", old_iso),
        )
    conn.commit()
    conn.close()

    mj_path = tmp_path / "matched_jobs.json"
    mj_items = [
        {
            "title": "AI Engineer",
            "company": f"LegacyCo{i}",
            "location": "Remote",
            "description": "Python PyTorch Docker",
            "url": f"https://example.com/mj/{i}",
            "posted_at": recent_iso,
            "easy_apply": True,
        }
        for i in range(5)
    ]
    mj_path.write_text(json.dumps(mj_items), encoding="utf-8")

    monkeypatch.setattr(migrate, "APPLYPILOT_DB", ap_db)
    monkeypatch.setattr(migrate, "MATCHED_JOBS_PATH", mj_path)

    res = migrate.import_legacy(days=21, first_day_cap=20)
    assert res["new"] == 30
    assert res["skipped"] == 5

    _setup_env(monkeypatch, tmp_path, leads=[])
    hunter.run_nightly(max_prepare=30)

    assert len(hunter_db.jobs_by_status("awaiting_approval")) <= 20
    assert len(hunter_db.jobs_by_status("awaiting_approval")) == 20
    assert len(hunter_db.jobs_by_status("skipped")) == 5

    # Second run same day still respects the daily cap of 20
    hunter.run_nightly(max_prepare=30)
    assert len(hunter_db.jobs_by_status("awaiting_approval")) == 20


def test_hunter_db_helpers(tmp_db):
    jid, _ = hunter_db.upsert_job({
        "source": "fake",
        "url": "https://example.com/h/1",
        "company": "HelperCo",
        "title": "ML Engineer",
        "location": "Remote",
    })
    hunter_db.set_job_score(jid, 8, ["good title", "skills: Python"])
    job = hunter_db.get_job(jid)
    assert job["score"] == 8
    assert db.jload(job["reasons"]) == ["good title", "skills: Python"]

    aid1 = hunter_db.upsert_application(jid, cv_docx="a.docx", cover_letter="hello", status="awaiting_approval")
    aid2 = hunter_db.upsert_application(jid, cv_pdf="a.pdf", status="approved")
    assert aid1 == aid2
    app = hunter_db.get_application_by_job(jid)
    assert app["cv_docx"] == "a.docx"
    assert app["cv_pdf"] == "a.pdf"
    assert app["status"] == "approved"


def test_cli_status_and_executor(tmp_db, capsys):
    assert hunter.main(["executor", "--dry-run"]) == 0
    assert "attempted:" in capsys.readouterr().out
    assert hunter.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "needs_you" in out and "sends_today" in out and "applies_today" in out


def test_tailor_and_outreach_errors_isolated(tmp_db, tmp_path, monkeypatch):
    leads = [
        _lead(30, "AI Engineer", "FailTailor", "Python PyTorch Docker"),
        _lead(31, "AI Engineer", "OkTailor", "Python PyTorch"),
    ]
    _setup_env(monkeypatch, tmp_path, leads)
    real_tailor = tailor_mod.tailor

    def flaky_tailor(job, profile, cv, out_dir):
        if job["company"] == "FailTailor":
            raise RuntimeError("docx boom")
        return real_tailor(job, profile, cv, out_dir)

    monkeypatch.setattr(hunter.tailor, "tailor", flaky_tailor)
    monkeypatch.setattr(hunter.pipeline, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("outreach down")))

    stats = hunter.run_nightly()
    assert stats["prepared"] == 1
    assert len(stats["errors"]) == 2
    assert len(hunter_db.jobs_by_status("failed")) == 1
    assert len(hunter_db.jobs_by_status("awaiting_approval")) == 1
    with db.connect() as c:
        assert c.execute("SELECT status FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0] == "ok_with_errors"


def test_fatal_run_records_failed_and_returns_stats(tmp_db, monkeypatch):
    monkeypatch.setattr(hunter, "load_profile", lambda: (_ for _ in ()).throw(RuntimeError("missing profile")))
    stats = hunter.run_nightly()
    assert any("fatal:" in e for e in stats["errors"])
    with db.connect() as c:
        assert c.execute("SELECT status FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0] == "failed"


def test_migrate_missing_sources_skips(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(migrate, "APPLYPILOT_DB", tmp_path / "nope.db")
    monkeypatch.setattr(migrate, "MATCHED_JOBS_PATH", tmp_path / "nope.json")
    res = migrate.import_legacy()
    assert res["total"] == 0 and res["new"] == 0 and res["skipped"] == 0
    assert len(res["notes"]) == 2


def test_legacy_cap_survives_status_change_and_app_update(tmp_db, tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(days=2)).isoformat()

    ap_db = tmp_path / "applypilot.db"
    conn = sqlite3.connect(ap_db)
    conn.execute(
        "CREATE TABLE jobs (url TEXT, title TEXT, description TEXT, location TEXT, site TEXT, discovered_at TEXT)"
    )
    for i in range(25):
        conn.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?)",
            (f"https://example.com/ap_cap/{i}", "AI Engineer", "Python PyTorch Docker", "Remote", "indeed", recent_iso),
        )
    conn.commit()
    conn.close()

    monkeypatch.setattr(migrate, "APPLYPILOT_DB", ap_db)
    monkeypatch.setattr(migrate, "MATCHED_JOBS_PATH", tmp_path / "missing.json")
    res = migrate.import_legacy(days=21, first_day_cap=20)
    assert res["new"] == 25

    _setup_env(monkeypatch, tmp_path, leads=[])
    s1 = hunter.run_nightly(max_prepare=30)
    assert s1["prepared"] == 20

    approved_jobs = hunter_db.jobs_by_status("awaiting_approval")
    assert len(approved_jobs) == 20
    for j in approved_jobs:
        hunter_db.set_job_status(j["id"], "approved")
        hunter_db.upsert_application(j["id"], status="approved")

    s2 = hunter.run_nightly(max_prepare=30)
    assert s2["prepared"] == 0
    assert len(hunter_db.jobs_by_status("approved")) == 20
    assert len(hunter_db.jobs_by_status("matched")) == 5


def test_tailor_empty_cover_letter_or_missing_docx_marks_failed(tmp_db, tmp_path, monkeypatch):
    leads = [
        _lead(40, "AI Engineer", "BadCover", "Python PyTorch Docker"),
        _lead(41, "AI Engineer", "MissingDocx", "Python PyTorch Docker"),
        _lead(42, "AI Engineer", "GoodJob", "Python PyTorch Docker"),
    ]
    _setup_env(monkeypatch, tmp_path, leads)
    real_tailor = tailor_mod.tailor
    dummy_docx = tmp_path / "dummy.docx"
    dummy_docx.write_bytes(b"PK")

    def stub_tailor(job, profile, cv, out_dir):
        if job["company"] == "BadCover":
            return {"cv_pdf": None, "cv_docx": str(dummy_docx), "cover_letter": "   ", "flags": []}
        if job["company"] == "MissingDocx":
            return {"cv_pdf": None, "cv_docx": str(tmp_path / "missing.docx"), "cover_letter": "Valid cover letter.", "flags": []}
        return real_tailor(job, profile, cv, out_dir)

    monkeypatch.setattr(hunter.tailor, "tailor", stub_tailor)
    stats = hunter.run_nightly()

    assert stats["prepared"] == 1
    assert len(stats["errors"]) == 2
    assert [j["company"] for j in hunter_db.jobs_by_status("awaiting_approval")] == ["GoodJob"]
    failed = hunter_db.jobs_by_status("failed")
    assert {j["company"] for j in failed} == {"BadCover", "MissingDocx"}
    for j in failed:
        assert hunter_db.get_application_by_job(j["id"]) is None


def test_set_job_status_failure_in_except_continues_loop(tmp_db, tmp_path, monkeypatch):
    leads = [
        _lead(50, "AI Engineer", "ScoreStatusBoom", "Python PyTorch Docker"),
        _lead(51, "AI Engineer", "TailorStatusBoom", "Python PyTorch Docker"),
        _lead(52, "AI Engineer", "Survivor", "Python PyTorch Docker"),
    ]
    _setup_env(monkeypatch, tmp_path, leads)

    real_score_job = hunter.matching.score_job
    real_tailor = tailor_mod.tailor
    real_set_status = hunter_db.set_job_status

    def flaky_score(job, profile, cv):
        if job["company"] == "ScoreStatusBoom":
            raise RuntimeError("score boom")
        return real_score_job(job, profile, cv)

    def flaky_tailor(job, profile, cv, out_dir):
        if job["company"] == "TailorStatusBoom":
            raise RuntimeError("tailor boom")
        return real_tailor(job, profile, cv, out_dir)

    def flaky_set_status(job_id, status, note=None):
        j = hunter_db.get_job(job_id)
        if status == "failed" and j and j["company"] in {"ScoreStatusBoom", "TailorStatusBoom"}:
            raise RuntimeError("db locked")
        return real_set_status(job_id, status, note)

    monkeypatch.setattr(hunter.matching, "score_job", flaky_score)
    monkeypatch.setattr(hunter.tailor, "tailor", flaky_tailor)
    monkeypatch.setattr(hunter.hunter_db, "set_job_status", flaky_set_status)

    stats = hunter.run_nightly()
    assert stats["prepared"] == 1
    assert [j["company"] for j in hunter_db.jobs_by_status("awaiting_approval")] == ["Survivor"]
    assert len(stats["errors"]) >= 4
    with db.connect() as c:
        assert c.execute("SELECT status FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0] == "ok_with_errors"


def test_prefilter_and_llm_cap_limit_agy_calls(tmp_db, tmp_path, monkeypatch):
    from outreach import matching, settings

    leads = [_lead(i, "AI Engineer", f"Co{i}", "Python PyTorch Docker") for i in range(1, 6)]
    leads.append(_lead(9, "Data Analyst", "Low", "Excel"))  # heuristic far below prefilter
    _setup_env(monkeypatch, tmp_path, leads)
    monkeypatch.setattr(settings, "HUNTER_PREFILTER_MIN", 4)
    monkeypatch.setattr(settings, "HUNTER_LLM_SCORE_CAP", 2)
    calls = []
    real = matching.score_job
    monkeypatch.setattr(matching, "score_job", lambda j, p, c: calls.append(j["id"]) or real(j, p, c))

    hunter.run_nightly()
    assert len(calls) == 2
    with db.connect() as c:
        notes = [r[0] for r in c.execute("SELECT status_note FROM jobs WHERE status='skipped'")]
    assert sum(n.startswith("llm cap") for n in notes) == 3
    assert sum(n.startswith("prefilter") for n in notes) == 1


def test_llm_never_falls_back_to_claude(monkeypatch):
    from outreach import llm

    monkeypatch.setattr(llm, "LLM_BACKEND", "agy")
    monkeypatch.setattr(llm.shutil, "which", lambda n: "C:/x/claude.exe" if n == "claude" else None)
    assert llm.available_backend() == "none"


def test_email_share_with_employer_and_closed_phrase():
    from outreach.apply import answers
    from outreach.apply.browser import _JOB_CLOSED_PHRASES
    p = answers.Profile(email="me@example.com") if hasattr(answers.Profile, "__dataclass_fields__") else None
    if p is not None:
        assert answers._contact("Select an email to share with the employer", p) == "me@example.com"
        assert answers._contact("Employer email", p) is None
    assert "not currently accepting applications" in _JOB_CLOSED_PHRASES
