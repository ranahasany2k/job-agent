import sqlite3

import pytest

from outreach import hunter_db
from outreach.hunter_db import canonical_url, dedupe_key, get_job, init, jobs_by_status, set_job_status, upsert_job


def test_canonical_url_strips_tracking():
    a = canonical_url("https://www.linkedin.com/jobs/view/4012345678/?refId=abc&trackingId=x")
    assert a == canonical_url("https://linkedin.com/jobs/view/4012345678")


def test_canonical_url_indeed_keeps_jk():
    a = canonical_url("https://www.indeed.com/viewjob?jk=abc123&from=serp&vjs=3")
    assert a == "https://indeed.com/viewjob?jk=abc123"


def test_dedupe_key():
    assert dedupe_key("ACME ", "ML  Engineer", "Riyadh, Saudi Arabia") == "acme|ml-engineer|riyadh"


def test_same_job_two_sources_one_row(tmp_db):
    j1, new1 = upsert_job({"source": "jobspy", "url": "https://www.linkedin.com/jobs/view/1/?refId=a", "company": "Acme", "title": "ML Engineer", "location": "Riyadh"})
    j2, new2 = upsert_job({"source": "linkedin_guest", "url": "https://linkedin.com/jobs/view/1", "company": "ACME ", "title": "ML Engineer", "location": "Riyadh"})
    j3, new3 = upsert_job({"source": "greenhouse", "url": "https://boards.greenhouse.io/acme/jobs/9", "company": "Acme", "title": "ML  engineer", "location": "Riyadh, Saudi Arabia"})
    assert new1 and not new2 and j1 == j2
    assert j3 == j1


def test_merge_keeps_longest_description(tmp_db):
    j, _ = upsert_job({"source": "a", "url": "https://x.com/j/1", "company": "C", "title": "T", "location": "L", "description": "short"})
    upsert_job({"source": "b", "url": "https://x.com/j/1", "company": "C", "title": "T", "location": "L", "description": "a much longer description"})
    upsert_job({"source": "c", "url": "https://x.com/j/1", "company": "C", "title": "T", "location": "L", "description": "tiny"})
    assert get_job(j)["description"] == "a much longer description"


def test_status_helpers(tmp_db):
    a, _ = upsert_job({"source": "s", "url": "https://x.com/1", "company": "A", "title": "T1", "location": "L"})
    b, _ = upsert_job({"source": "s", "url": "https://x.com/2", "company": "B", "title": "T2", "location": "L"})
    assert get_job(a)["status"] == "new"
    set_job_status(a, "matched", "good fit")
    got = get_job(a)
    assert got["status"] == "matched" and got["status_note"] == "good fit"
    assert [j["id"] for j in jobs_by_status("matched")] == [a]
    assert {j["id"] for j in jobs_by_status("new", "matched")} == {a, b}
    assert get_job(9999) is None
    with pytest.raises(ValueError):
        set_job_status(a, "bogus")


def test_old_outreach_data_survives(tmp_db):
    from outreach import db
    cid, _ = db.upsert_company({"name": "X", "website": "x.ai", "source": "yc"})
    init()
    assert db.get_company(cid)["name"] == "X"


def test_init_idempotent_and_alters_drafts(tmp_db):
    init()
    init()
    with hunter_db.db.connect() as c:
        cols = [r["name"] for r in c.execute("PRAGMA table_info(drafts)")]
        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert cols.count("kind") == 1 and cols.count("job_id") == 1
    assert {"jobs", "applications", "approvals", "needs_you", "job_posts"} <= tables


def test_migrate_legacy_db(tmp_path):
    from outreach.settings import _migrate_legacy_db
    src, dst = tmp_path / "old.db", tmp_path / "new" / "hunter.db"
    conn = sqlite3.connect(src)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t(x)")
    conn.execute("INSERT INTO t VALUES (7)")
    conn.commit()  # data sits in WAL while conn open
    assert _migrate_legacy_db(src, dst) is True
    conn.close()
    assert sqlite3.connect(dst).execute("SELECT x FROM t").fetchone() == (7,)
    assert src.exists()
    # no overwrite, missing src
    assert _migrate_legacy_db(src, dst) is False
    assert _migrate_legacy_db(tmp_path / "none.db", tmp_path / "z.db") is False


def test_query_id_distinguishes_jobs(tmp_db):
    a, _ = upsert_job({"source": "s", "url": "https://careers.x.com/job?id=1", "company": "X", "title": "A", "location": "L"})
    b, nb = upsert_job({"source": "s", "url": "https://careers.x.com/job?id=2", "company": "Y", "title": "B", "location": "L"})
    assert a != b and nb


def test_same_id_different_tracking_one_row(tmp_db):
    a, _ = upsert_job({"source": "s", "url": "https://careers.x.com/job?id=1&utm_source=a", "company": "X", "title": "A", "location": "L"})
    b, nb = upsert_job({"source": "s", "url": "https://careers.x.com/job?utm_medium=z&ID=1&refId=q", "company": "X2", "title": "A2", "location": "L"})
    assert a == b and not nb
    assert canonical_url("https://a.com/j?jobId=5&id=2") == canonical_url("https://a.com/j?ID=2&jobid=5")


def test_migrate_corrupt_source_is_safe(tmp_path, caplog):
    from outreach.settings import _migrate_legacy_db
    src, dst = tmp_path / "bad.db", tmp_path / "hunter.db"
    src.write_bytes(b"this is not a sqlite database" * 100)
    with caplog.at_level("WARNING"):
        assert _migrate_legacy_db(src, dst) is False
    assert "migration skipped" in caplog.text
    assert not dst.exists() and not (tmp_path / "hunter.db.tmp").exists()
    assert src.exists()


def test_init_does_not_migrate_under_tests(tmp_db):
    import os
    assert os.environ["HUNTER_SKIP_MIGRATE"] == "1"


def test_init_adds_applications_created_at_idempotent(tmp_path, monkeypatch):
    import outreach.db
    import outreach.settings

    db_path = tmp_path / "legacy_apps.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE applications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER UNIQUE,
            cv_pdf TEXT,
            cv_docx TEXT,
            cover_letter TEXT,
            answers TEXT,
            status TEXT,
            error TEXT,
            screenshot TEXT,
            attempts INTEGER DEFAULT 0,
            submitted_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(outreach.settings, "DB_PATH", db_path)
    monkeypatch.setattr(outreach.db, "DB_PATH", db_path)

    init()
    init()
    with hunter_db.db.connect() as c:
        cols = [r["name"] for r in c.execute("PRAGMA table_info(applications)")]
    assert cols.count("created_at") == 1


def test_upsert_application_created_at_insert_only(tmp_db):
    jid, _ = upsert_job({"source": "s", "url": "https://x.com/app/1", "company": "C", "title": "T", "location": "L"})
    hunter_db.upsert_application(jid, cv_docx="a.docx", status="awaiting_approval")
    app1 = hunter_db.get_application_by_job(jid)
    assert app1 is not None and app1["created_at"]

    sentinel = "2026-01-01T00:00:00+00:00"
    with hunter_db.db.connect() as c:
        c.execute("UPDATE applications SET created_at=? WHERE job_id=?", (sentinel, jid))

    hunter_db.upsert_application(jid, status="approved")
    app2 = hunter_db.get_application_by_job(jid)
    assert app2["created_at"] == sentinel
    assert app2["status"] == "approved"
    assert app2["updated_at"] != sentinel
