"""TDD tests for company-first LinkedIn search links, paste-a-contact, degree drafts, and schema migration."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from outreach import db, hunter_db, linkedin_msgs, linkedin_top


def test_search_links_format():
    from outreach import connections

    links = connections.search_links("Acme AI Labs")
    assert set(links.keys()) == {"connections", "second", "recruiters", "leaders"}
    assert "network=%5B%22S%22%5D" in links["second"]
    for key, url in links.items():
        assert url.startswith("https://www.linkedin.com/search/results/people/"), key
        assert "origin=FACETED_SEARCH" in url, key
        assert "Acme" in url and "Labs" in url, key

    assert "network=%5B%22F%22%5D" in links["connections"]
    assert "%22S%22" in links["recruiters"]
    assert "recruiter" in links["recruiters"].lower()
    assert "%22S%22" in links["leaders"]
    assert "founder" in links["leaders"].lower()


def test_target_companies_skips_unknown_filters_q_attaches_contacts(tmp_db, tmp_path, monkeypatch):
    from outreach import connections

    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", tmp_path / "missing.json")

    for bad in ("Unknown", "Confidential", "Unknown Startup", ""):
        hunter_db.upsert_job({
            "source": "fake",
            "url": f"https://example.com/jobs/{bad or 'empty'}",
            "company": bad,
            "title": "ML Engineer",
            "score": 9.5,
        })

    # Seed scored companies + 1 unscored draft company + >5 jobs at Careem
    for i in range(6):
        hunter_db.upsert_job({
            "source": "fake",
            "url": f"https://careem.example/jobs/{i}",
            "company": "Careem",
            "title": f"AI Role {i}",
            "score": 6.0 + i * 0.5,
        })
    hunter_db.upsert_job({
        "source": "fake",
        "url": "https://zeta.example/jobs/1",
        "company": "Zeta Labs",
        "title": "Computer Vision Lead",
        "score": 9.5,
    })
    cid, _ = db.upsert_company({"name": "Alpha Drafts", "source": "yc"})
    ts = db.now()
    with db.connect() as c:
        c.execute(
            "INSERT INTO drafts(company_id, recipient, subject, body, status, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (cid, "hi@alpha.example", "subj", "body", "draft", ts, ts),
        )

    # Add two contacts at Careem: senior first, then HR (expect HR sorted first)
    connections.add_contact(
        "https://www.linkedin.com/in/example-person-5",
        "Zain Malik",
        "CTO",
        "Careem",
        degree=1,
    )
    connections.add_contact(
        "https://www.linkedin.com/in/example-person-6",
        "Ayesha Khan",
        "Technical Recruiter",
        "Careem",
        degree=2,
    )

    items = connections.target_companies()
    names = [it["company"] for it in items]
    assert "Unknown" not in names
    assert "Confidential" not in names
    assert "Unknown Startup" not in names
    # Sorted: scored companies by best_score desc (Zeta 9.5, Careem 8.5), then unscored (Alpha Drafts)
    assert names == ["Zeta Labs", "Careem", "Alpha Drafts"]

    careem = items[1]
    assert len(careem["jobs"]) == 5
    assert careem["jobs"][0]["score"] >= careem["jobs"][-1]["score"]
    assert careem["links"] == connections.search_links("Careem")
    assert [c["full_name"] for c in careem["contacts"]] == ["Ayesha Khan", "Zain Malik"]

    # Filter by q on company or job title
    assert [it["company"] for it in connections.target_companies(q="vision")] == ["Zeta Labs"]
    assert [it["company"] for it in connections.target_companies(q="careem")] == ["Careem"]


def test_add_contact_validation_normalization_and_upsert(tmp_db):
    from outreach import connections

    cid = connections.add_contact(
        "https://pk.linkedin.com/in/Example-Person-7/?trk=x#frag",
        "Ayesha Khan",
        "ML Engineer",
        "Careem",
        degree=2,
    )
    with db.connect() as c:
        row = dict(c.execute("SELECT * FROM connections WHERE id = ?", (cid,)).fetchone())
    assert row["profile_url"] == "https://www.linkedin.com/in/example-person-7"
    assert row["first_name"] == "Ayesha"
    assert row["last_name"] == "Khan"
    assert row["role_tag"] == "peer"
    assert row["seniority"] == 1
    assert row["degree"] == 2
    assert row["source"] == "manual"
    assert row["added_at"]

    # Upsert updates existing row rather than duplicating
    cid2 = connections.add_contact(
        "https://www.linkedin.com/in/example-person-7/",
        "Ayesha Khan",
        "Senior Talent Acquisition Partner",
        "Careem",
        degree=1,
    )
    assert cid2 == cid
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM connections").fetchone()[0] == 1
        row2 = dict(c.execute("SELECT * FROM connections WHERE id = ?", (cid,)).fetchone())
    assert row2["position"] == "Senior Talent Acquisition Partner"
    assert row2["role_tag"] == "hr"
    assert row2["seniority"] == 2
    assert row2["degree"] == 1

    # Invalid inputs rejected with ValueError
    for bad_url in (
        "https://evil.com/in/x",
        "http://www.linkedin.com/in/example-person-8",
        "https://www.linkedin.com/company/x",
        "https://www.linkedin.com/in/",
        "not-a-url",
    ):
        with pytest.raises(ValueError):
            connections.add_contact(bad_url, "Test User", "Engineer", "Acme", degree=1)

    with pytest.raises(ValueError):
        connections.add_contact("https://www.linkedin.com/in/example-person-9", "", "Engineer", "Acme", degree=1)
    with pytest.raises(ValueError):
        connections.add_contact("https://www.linkedin.com/in/example-person-9", "A" * 121, "Engineer", "Acme", degree=1)
    with pytest.raises(ValueError):
        connections.add_contact("https://www.linkedin.com/in/example-person-9", "Valid Name", "P" * 201, "Acme", degree=1)
    with pytest.raises(ValueError):
        connections.add_contact("https://www.linkedin.com/in/example-person-9", "Valid Name", "Engineer", "", degree=1)
    with pytest.raises(ValueError):
        connections.add_contact("https://www.linkedin.com/in/example-person-9", "Valid Name", "Engineer", "Acme", degree=3)


def test_draft_message_degree_2_uses_connect_note_within_limit(tmp_db, tmp_profile):
    from outreach import connections

    jid, _ = hunter_db.upsert_job({
        "source": "fake",
        "url": "https://careem.example/jobs/ml",
        "company": "Careem",
        "title": "Senior AI & Machine Learning Systems Engineer",
        "score": 9.0,
    })
    cid2 = connections.add_contact(
        "https://www.linkedin.com/in/example-person-10",
        "Sara Ahmed",
        "Talent Acquisition",
        "Careem",
        degree=2,
    )
    mid2 = connections.draft_message(cid2, job=jid)
    with db.connect() as c:
        msg2 = dict(c.execute("SELECT * FROM li_messages WHERE id = ?", (mid2,)).fetchone())
    assert msg2["kind"] == "connect_note"
    assert len(msg2["body"]) <= linkedin_msgs.CONNECT_NOTE_MAX
    assert "Sara" in msg2["body"]
    assert "Careem" in msg2["body"]

    # Degree 2 without job also uses connect_note within limit
    cid2_nojob = connections.add_contact(
        "https://www.linkedin.com/in/example-person-11",
        "Ali Raza",
        "CTO",
        "Careem",
        degree=2,
    )
    mid2_nojob = connections.draft_message(cid2_nojob, job=None)
    with db.connect() as c:
        msg2_nojob = dict(c.execute("SELECT * FROM li_messages WHERE id = ?", (mid2_nojob,)).fetchone())
    assert msg2_nojob["kind"] == "connect_note"
    assert len(msg2_nojob["body"]) <= linkedin_msgs.CONNECT_NOTE_MAX
    assert "Ali" in msg2_nojob["body"]

    # Degree 1 uses standard 'message'
    cid1 = connections.add_contact(
        "https://www.linkedin.com/in/example-person-12",
        "Omar Farooq",
        "Engineering Manager",
        "Careem",
        degree=1,
    )
    mid1 = connections.draft_message(cid1, job=jid)
    with db.connect() as c:
        msg1 = dict(c.execute("SELECT * FROM li_messages WHERE id = ?", (mid1,)).fetchone())
    assert msg1["kind"] == "message"


def test_dashboard_company_cards_and_add_contact_route(tmp_db, tmp_profile, tmp_path, monkeypatch):
    from outreach import dashboard

    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", tmp_path / "missing.json")
    jid, _ = hunter_db.upsert_job({
        "source": "fake",
        "url": "https://careem.example/jobs/ai",
        "company": "Careem",
        "title": "AI Engineer",
        "score": 8.5,
    })

    client = dashboard.app.test_client()
    r = client.get("/connections")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "Careem" in html
    assert "My connections here" in html
    assert "Recruiters / HR" in html
    assert "Leaders" in html
    assert "network=%5B%22F%22%5D" in html
    # No CSV with company imported -> old Well-placed list hidden
    assert "Well-placed connections" not in html

    # Valid POST /connections/add creates contact + connect_note draft and keeps q
    r_add = client.post(
        "/connections/add",
        data={
            "csrf": dashboard.CSRF,
            "profile_url": "https://pk.linkedin.com/in/Example-Person-13/?trk=abc",
            "full_name": "Hina Tariq",
            "position": "Technical Recruiter",
            "company": "Careem",
            "degree": "2",
            "job_id": str(jid),
            "draft": "1",
            "q": "careem",
        },
        follow_redirects=True,
    )
    assert r_add.status_code == 200
    add_html = r_add.get_data(as_text=True)
    assert "Draft saved" in add_html
    assert "/linkedin" in add_html
    assert "Hina Tariq" in add_html

    with db.connect() as c:
        c_row = c.execute("SELECT * FROM connections WHERE full_name='Hina Tariq'").fetchone()
        m_row = c.execute("SELECT * FROM li_messages WHERE person_name='Hina Tariq'").fetchone()
    assert c_row is not None
    assert c_row["profile_url"] == "https://www.linkedin.com/in/example-person-13"
    assert m_row is not None
    assert m_row["kind"] == "connect_note"

    # Invalid URL -> error flash, no new row
    r_bad = client.post(
        "/connections/add",
        data={
            "csrf": dashboard.CSRF,
            "profile_url": "https://evil.com/in/bad",
            "full_name": "Bad Actor",
            "position": "Recruiter",
            "company": "Careem",
            "degree": "1",
            "draft": "1",
        },
        follow_redirects=True,
    )
    assert r_bad.status_code == 200
    bad_html = r_bad.get_data(as_text=True)
    assert "flash error" in bad_html
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM connections").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM li_messages").fetchone()[0] == 1

    # Save without drafting (draft omitted)
    r_nodraft = client.post(
        "/connections/add",
        data={
            "csrf": dashboard.CSRF,
            "profile_url": "https://www.linkedin.com/in/example-person-14",
            "full_name": "No Draft",
            "position": "Director of Engineering",
            "company": "Careem",
            "degree": "1",
        },
        follow_redirects=True,
    )
    assert r_nodraft.status_code == 200
    assert "Contact saved." in r_nodraft.get_data(as_text=True)
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM connections").fetchone()[0] == 2
        assert c.execute("SELECT COUNT(*) FROM li_messages").fetchone()[0] == 1


def test_schema_migration_adds_connections_columns(monkeypatch, tmp_path):
    import outreach.db
    import outreach.settings

    db_path = tmp_path / "legacy.db"
    monkeypatch.setattr(outreach.settings, "DB_PATH", db_path)
    monkeypatch.setattr(outreach.db, "DB_PATH", db_path)

    # Create a legacy connections table lacking degree, source, added_at
    with sqlite3.connect(db_path) as raw:
        raw.execute(
            """CREATE TABLE connections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                first_name TEXT,
                last_name TEXT,
                full_name TEXT,
                profile_url TEXT UNIQUE,
                email TEXT,
                company TEXT,
                company_norm TEXT,
                position TEXT,
                connected_on TEXT,
                role_tag TEXT CHECK(role_tag IN ('hr','senior','peer','other')),
                seniority INTEGER CHECK(seniority BETWEEN 0 AND 3),
                imported_at TEXT
            )"""
        )

    hunter_db.init()
    with db.connect() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(connections)")}
    assert {"degree", "source", "added_at"}.issubset(cols)


def test_target_companies_equal_score_gulf_before_europe(tmp_db, tmp_path, monkeypatch):
    from outreach import connections

    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", tmp_path / "missing.json")
    for company, loc in (("Aaa Berlin GmbH", "Berlin, Germany"), ("Zzz Dubai Tech", "Dubai, United Arab Emirates")):
        hunter_db.upsert_job({
            "source": "fake", "url": f"https://example.com/{company}", "company": company,
            "title": "ML Engineer", "location": loc, "score": 10.0,
        })
    names = [t["company"] for t in connections.target_companies()]
    assert names.index("Zzz Dubai Tech") < names.index("Aaa Berlin GmbH")
