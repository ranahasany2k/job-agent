"""TDD tests for LinkedIn connections import, classification, company matching, message drafts, and dashboard."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from outreach import db, hunter_db, linkedin_top

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "connections_sample.csv"


def _fixture_bytes_with_bom() -> bytes:
    raw = FIXTURE.read_bytes()
    return b"\xef\xbb\xbf" + raw


def test_import_csv_counts_and_upsert(tmp_db):
    from outreach import connections

    res1 = connections.import_csv(_fixture_bytes_with_bom())
    assert res1["imported"] == 5
    assert res1["updated"] == 1
    assert res1["skipped"] == 0

    with db.connect() as c:
        rows = c.execute("SELECT * FROM connections ORDER BY id").fetchall()
    assert len(rows) == 5
    ayesha = [r for r in rows if r["profile_url"] == "https://www.linkedin.com/in/example-person-1"][0]
    assert ayesha["email"] == "ayesha.new@careem.example"
    assert ayesha["role_tag"] == "hr"
    assert ayesha["seniority"] == 2

    zain = [r for r in rows if r["profile_url"] == "https://www.linkedin.com/in/example-person-2"][0]
    assert zain["position"] == "Co-Founder & CEO, Careem Labs"
    assert zain["role_tag"] == "senior"
    assert zain["seniority"] == 3

    bilal = [r for r in rows if r["profile_url"] == "https://www.linkedin.com/in/example-person-3"][0]
    assert bilal["company"] == ""
    assert bilal["company_norm"] == ""
    assert bilal["role_tag"] == "other"

    # Re-importing same file updates all 5 (plus 1 intra-CSV duplicate)
    res2 = connections.import_csv(FIXTURE)
    assert res2["imported"] == 0
    assert res2["updated"] == 6


def test_import_csv_skips_missing_url(tmp_db):
    from outreach import connections

    csv_text = (
        "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
        "No,Url,,,Acme,Engineer,01 Jan 2024\n"
        "Has,Url,https://www.linkedin.com/in/example-person-4,,Acme,Engineer,01 Jan 2024\n"
    )
    res = connections.import_csv(csv_text.encode("utf-8"))
    assert res == {"imported": 1, "updated": 0, "skipped": 1}


@pytest.mark.parametrize(
    "position, expected",
    [
        ("Senior Talent Acquisition Partner", ("hr", 2)),
        ("Co-Founder & CEO", ("senior", 3)),
        ("ML Engineer", ("peer", 1)),
        ("Accountant", ("other", 1)),
        ("VP of Engineering", ("senior", 3)),
        ("People Operations Manager", ("hr", 2)),
        ("Data Scientist", ("peer", 1)),
        ("", ("other", 0)),
    ],
)
def test_classify_positions(position, expected):
    from outreach import connections

    assert connections.classify(position) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("NextGENi - A DotZero Company", "nextgeni"),
        ("Involved Solutions Ltd", "involved solutions"),
        ("Acme Corp.", "acme"),
        ("The Careem Group Holdings LLC", "careem"),
        ("Foo | Bar Baz", "foo"),
        ("AI", "ai"),
        ("AI Lab Inc", "ai lab"),
    ],
)
def test_norm_company(raw, expected):
    from outreach import connections

    assert connections.norm_company(raw) == expected


def test_company_match_rules(tmp_db, tmp_path, monkeypatch):
    from outreach import connections

    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", tmp_path / "missing.json")
    connections.import_csv(_fixture_bytes_with_bom())

    # Seed a job at "AI" (short 2-char name): must NOT match "AI Lab Inc"
    hunter_db.upsert_job({
        "source": "fake",
        "url": "https://example.com/jobs/ai",
        "company": "AI",
        "title": "AI Engineer",
        "location": "Remote",
        "score": 8.0,
    })
    # Seed a job at "Involved Solutions": must match connection at "Involved Solutions Ltd"
    hunter_db.upsert_job({
        "source": "fake",
        "url": "https://example.com/jobs/involved",
        "company": "Involved Solutions",
        "title": "ML Engineer",
        "location": "Remote",
        "score": 8.0,
    })

    matched = connections.matches()
    companies = {m["company"]: m for m in matched}
    assert "Involved Solutions" in companies
    assert [c["first_name"] for c in companies["Involved Solutions"]["contacts"]] == ["Sara"]
    assert "AI" not in companies


def test_matches_careem_hr_first_and_sources(tmp_db, tmp_path, monkeypatch):
    from outreach import connections

    top_json = tmp_path / "linkedin_top.json"
    top_json.write_text(
        json.dumps([
            {
                "rank": 1,
                "score": 9,
                "tz": "gulf/pk",
                "title": "Senior AI Engineer",
                "company": "Careem",
                "location": "Dubai, UAE",
                "url": "https://www.linkedin.com/jobs/view/123/",
            }
        ]),
        encoding="utf-8",
    )
    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", top_json)

    connections.import_csv(_fixture_bytes_with_bom())
    jid, _ = hunter_db.upsert_job({
        "source": "fake",
        "url": "https://careem.example/jobs/1",
        "company": "Careem",
        "title": "ML Engineer",
        "location": "Remote",
        "score": 9.0,
    })

    matched = connections.matches()
    assert len(matched) == 1
    careem = matched[0]
    assert careem["company"] == "Careem"
    # HR (Ayesha) comes before Senior (Zain)
    assert [c["first_name"] for c in careem["contacts"]] == ["Ayesha", "Zain"]
    assert len(careem["jobs"]) == 2
    assert any(j.get("id") == jid for j in careem["jobs"])


def test_well_placed_filter_and_search(tmp_db, tmp_path, monkeypatch):
    from outreach import connections

    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", tmp_path / "missing.json")
    connections.import_csv(_fixture_bytes_with_bom())

    wp = connections.well_placed()
    names = [c["first_name"] for c in wp]
    assert "Omar" in names  # Head of AI, seniority 3
    assert "Bilal" not in names  # Accountant, other, seniority 1
    assert "Ayesha" not in names  # Careem not tracked & title has no tech terms
    assert wp[0]["seniority"] >= wp[-1]["seniority"]

    # Adding a job at Careem puts Careem in the target matches set -> Ayesha now appears
    hunter_db.upsert_job({
        "source": "fake",
        "url": "https://careem.example/jobs/wp",
        "company": "Careem",
        "title": "ML Engineer",
        "location": "Dubai",
        "score": 8.0,
    })
    wp2 = connections.well_placed()
    assert "Ayesha" in [c["first_name"] for c in wp2]

    filtered = connections.well_placed(q="omar")
    assert [c["first_name"] for c in filtered] == ["Omar"]


def test_draft_message_creates_message_and_dedupes(tmp_db, tmp_profile):
    from outreach import connections

    connections.import_csv(_fixture_bytes_with_bom())
    jid, _ = hunter_db.upsert_job({
        "source": "fake",
        "url": "https://careem.example/jobs/ml",
        "company": "Careem",
        "title": "Founding ML Engineer",
        "location": "Dubai, UAE",
        "score": 9.0,
    })
    job = hunter_db.get_job(jid)
    with db.connect() as c:
        ayesha = dict(c.execute("SELECT * FROM connections WHERE first_name='Ayesha'").fetchone())
        zain = dict(c.execute("SELECT * FROM connections WHERE first_name='Zain'").fetchone())
        omar = dict(c.execute("SELECT * FROM connections WHERE first_name='Omar'").fetchone())

    mid1 = connections.draft_message(ayesha["id"], job=job)
    assert isinstance(mid1, int)
    with db.connect() as c:
        row = c.execute("SELECT * FROM li_messages WHERE id=?", (mid1,)).fetchone()
    assert row["kind"] == "message"
    assert row["status"] == "draft"
    assert "Ayesha" in row["body"]
    assert "Founding ML Engineer" in row["body"]
    assert "Happy to share my CV" in row["body"]
    assert len(row["body"]) <= 700

    # Second call skips and returns existing id
    mid2 = connections.draft_message(ayesha["id"], job=job)
    assert mid2 == mid1

    # Senior/peer with job asks for referral or hiring manager
    mid_zain = connections.draft_message(zain["id"], job=job)
    with db.connect() as c:
        row_zain = c.execute("SELECT * FROM li_messages WHERE id=?", (mid_zain,)).fetchone()
    assert "Zain" in row_zain["body"]
    assert "Founding ML Engineer" in row_zain["body"]
    assert "hiring manager" in row_zain["body"].lower()
    assert len(row_zain["body"]) <= 700

    # Without job (pitch)
    mid3 = connections.draft_message(omar["id"], job=None)
    with db.connect() as c:
        row3 = c.execute("SELECT * FROM li_messages WHERE id=?", (mid3,)).fetchone()
    assert row3["kind"] == "message"
    assert "Omar" in row3["body"]
    assert "Gulf" in row3["body"] or "EMEA" in row3["body"]
    assert len(row3["body"]) <= 700


def test_matches_includes_outreach_company_with_pending_draft(tmp_db, tmp_path, monkeypatch):
    from outreach import connections

    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", tmp_path / "missing.json")
    connections.import_csv(_fixture_bytes_with_bom())
    cid, _ = db.upsert_company({"name": "Involved Solutions Ltd", "source": "yc"})
    ts = db.now()
    with db.connect() as c:
        c.execute(
            "INSERT INTO drafts(company_id, recipient, subject, body, status, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (cid, "hi@involved.example", "subj", "body", "draft", ts, ts),
        )
    matched = connections.matches()
    assert any(m["company"] == "Involved Solutions Ltd" for m in matched)


def test_connections_cli(tmp_db, tmp_path, monkeypatch, capsys):
    from outreach import connections

    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", tmp_path / "missing.json")
    assert connections.main(["import", str(FIXTURE)]) == 0
    out_imp = capsys.readouterr().out
    assert "Imported: 5" in out_imp

    hunter_db.upsert_job({
        "source": "fake",
        "url": "https://careem.example/jobs/cli",
        "company": "Careem",
        "title": "ML Engineer",
        "location": "Dubai",
        "score": 8.0,
    })
    assert connections.main(["matches", "--top", "5"]) == 0
    out_mat = capsys.readouterr().out
    assert "Careem" in out_mat and "Ayesha Khan" in out_mat

    assert connections.main(["stats"]) == 0
    out_st = capsys.readouterr().out
    assert "Total: 5" in out_st


def test_dashboard_connections_page_import_and_draft(tmp_db, tmp_profile, tmp_path, monkeypatch):
    from outreach import dashboard

    monkeypatch.setattr(linkedin_top, "OUTPUT_PATH", tmp_path / "missing.json")
    client = dashboard.app.test_client()

    # Empty state
    r1 = client.get("/connections")
    assert r1.status_code == 200
    html1 = r1.get_data(as_text=True)
    assert "Connections.csv" in html1
    assert 'href="/connections"' in html1

    # Reject non-csv
    r_bad = client.post(
        "/connections/import",
        data={"csrf": dashboard.CSRF, "file": (io.BytesIO(b"hello"), "notes.txt")},
        content_type="multipart/form-data",
    )
    assert r_bad.status_code == 400

    # Reject CSV without First Name header
    r_bad_hdr = client.post(
        "/connections/import",
        data={"csrf": dashboard.CSRF, "file": (io.BytesIO(b"a,b,c\n1,2,3\n"), "bad.csv")},
        content_type="multipart/form-data",
    )
    assert r_bad_hdr.status_code == 400

    # Valid csv upload
    r_ok = client.post(
        "/connections/import",
        data={"csrf": dashboard.CSRF, "file": (io.BytesIO(_fixture_bytes_with_bom()), "Connections.csv")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert r_ok.status_code == 200
    assert "Imported" in r_ok.get_data(as_text=True)

    # Seed job & view matches
    jid, _ = hunter_db.upsert_job({
        "source": "fake",
        "url": "https://careem.example/jobs/2",
        "company": "Careem",
        "title": "AI Systems Engineer",
        "location": "Remote",
        "score": 9.0,
    })
    r2 = client.get("/connections")
    assert r2.status_code == 200
    html2 = r2.get_data(as_text=True)
    assert "Ayesha Khan" in html2
    assert "Careem" in html2

    # Well-placed search tab
    r_wp = client.get("/connections?tab=well_placed&q=omar")
    assert r_wp.status_code == 200
    assert "Omar Farooq" in r_wp.get_data(as_text=True)

    # Draft via POST
    with db.connect() as c:
        cid = c.execute("SELECT id FROM connections WHERE first_name='Ayesha'").fetchone()["id"]
    r_draft = client.post(
        f"/connections/{cid}/draft",
        data={"csrf": dashboard.CSRF, "job_id": str(jid)},
        follow_redirects=True,
    )
    assert r_draft.status_code == 200
    draft_html = r_draft.get_data(as_text=True)
    assert "Draft saved" in draft_html
    assert "/linkedin" in draft_html
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM li_messages WHERE kind='message'").fetchone()[0] == 1
