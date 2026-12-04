"""Offline tests for LinkedIn message drafts and shared contact rules."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from outreach import agents, db, followups, hunter_db, linkedin_msgs

URL = "https://www.linkedin.com/in/jane-doe-123"
DESC_WITH_PERSON = f"Great role. Recruiter: Jane Doe {URL}\nApply now."


def _company(name="Acme AI", status="new") -> int:
    cid, _ = db.upsert_company({"source": "yc", "name": name, "website": f"https://{name[:4].lower()}.ai", "fit_score": 80})
    if status != "new":
        db.set_status(cid, status)
    return cid


def _job(cid: int, desc: str = DESC_WITH_PERSON, company="Acme AI") -> int:
    jid, _ = hunter_db.upsert_job({"source": "fake", "url": f"https://x.com/{cid}/{len(desc)}", "company": company,
                                   "title": "ML Engineer", "location": "Remote", "description": desc,
                                   "company_id": cid})
    return jid


@pytest.fixture(autouse=True)
def mock_llm(monkeypatch):
    monkeypatch.setattr(agents, "complete_json", lambda *a, **k: {"body": "Hi Jane, I admire Acme AI's work. Could we connect?"})
    return None


def _ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _li_row(cid, status="sent", kind="message", sent_at=None, replied_at=None, job_id=None) -> int:
    with db.connect() as c:
        return c.execute(
            "INSERT INTO li_messages(company_id,job_id,person_name,profile_url,kind,body,status,replied_at,created_at,sent_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (cid, job_id, "Jane Doe", URL, kind, "hello", status, replied_at, db.now(), sent_at),
        ).lastrowid


def test_no_person_no_draft(tmp_db):
    cid = _company()
    jid = _job(cid, desc="Just a job description, no contact.")
    assert linkedin_msgs.draft_for_job(jid) is None
    assert linkedin_msgs.draft_for_company(cid) is None


def test_connect_note_max_300(tmp_db, monkeypatch):
    monkeypatch.setattr(agents, "complete_json", lambda *a, **k: {"body": "x " * 400})
    cid = _company()
    mid = linkedin_msgs.draft_for_job(_job(cid))
    assert mid is not None
    with db.connect() as c:
        row = c.execute("SELECT * FROM li_messages WHERE id=?", (mid,)).fetchone()
    assert row["kind"] == "connect_note" and row["status"] == "draft"
    assert row["person_name"] == "Jane Doe" and row["profile_url"] == URL
    assert 0 < len(row["body"]) <= 300


def test_followup_after_7_days_once(tmp_db):
    cid = _company()
    _li_row(cid, sent_at=_ago(8))
    _li_row(_company("Fresh Co"), sent_at=_ago(3))
    assert linkedin_msgs.draft_followups() == 1
    assert linkedin_msgs.draft_followups() == 0
    with db.connect() as c:
        rows = c.execute("SELECT * FROM li_messages WHERE kind='followup'").fetchall()
    assert len(rows) == 1 and rows[0]["status"] == "draft" and rows[0]["company_id"] == cid


def test_mark_sent_requires_approved(tmp_db):
    cid = _company()
    mid = _li_row(cid, status="draft", kind="connect_note")
    with pytest.raises(ValueError):
        linkedin_msgs.mark_sent(mid)
    with db.connect() as c:
        c.execute("UPDATE li_messages SET status='approved' WHERE id=?", (mid,))
    linkedin_msgs.mark_sent(mid)
    with db.connect() as c:
        row = c.execute("SELECT * FROM li_messages WHERE id=?", (mid,)).fetchone()
    assert row["status"] == "sent" and row["sent_at"]


def test_do_not_contact_company_skipped(tmp_db):
    cid = _company(status="do_not_contact")
    assert linkedin_msgs.draft_for_job(_job(cid)) is None
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM li_messages").fetchone()[0] == 0


def test_email_pitch_blocks_li_pitch_within_30_days(tmp_db):
    cid = _company()
    ts = db.now()
    with db.connect() as c:
        c.execute(
            "INSERT INTO drafts(company_id,recipient,subject,body,status,kind,created_at,updated_at,sent_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (cid, "a@b.ai", "s", "b", "sent", "pitch", ts, ts, _ago(5)),
        )
    ok, _ = followups.can_contact(cid, "pitch", channel="li")
    assert not ok
    assert linkedin_msgs.draft_for_job(_job(cid)) is None


def test_li_sent_blocks_email_pitch(tmp_db):
    cid = _company()
    _li_row(cid, kind="connect_note", sent_at=_ago(2))
    ok, why = followups.can_email(cid, "pitch")
    assert not ok and "30 days" in why


# ---------------------------------------------------------------- review round 1
def _body(mid):
    with db.connect() as c:
        return c.execute("SELECT body FROM li_messages WHERE id=?", (mid,)).fetchone()["body"]


def test_followup_limit_caps_inserts(tmp_db):
    for i in range(8):
        _li_row(_company(f"{chr(97+i)*4} Labs"), sent_at=_ago(9))
    assert linkedin_msgs.draft_followups(limit=5) == 5
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM li_messages WHERE kind='followup'").fetchone()[0] == 5


def test_llm_note_with_stored_person_name_is_used(tmp_db):
    note = "Hi Jane, I admire Acme AI's work. Could we connect?"
    mid = linkedin_msgs.draft_for_job(_job(_company()))
    assert _body(mid) == note


@pytest.mark.parametrize("bad", [
    "Hi Jane, see https://evil.example/x for my work.",
    "Hi Jane, see www.evil.example for my work.",
    "Hi Jane, find me on linkedin.com/in/example-person-16 today.",
    "Hi Jane, Bob Smith suggested I reach out.",
])
def test_bad_llm_note_falls_back(tmp_db, monkeypatch, bad):
    monkeypatch.setattr(agents, "complete_json", lambda *a, **k: {"body": bad})
    mid = linkedin_msgs.draft_for_job(_job(_company()))
    assert "would value connecting" in _body(mid)


def test_long_llm_note_rejected_not_truncated(tmp_db, monkeypatch):
    long_note = "Hi Jane, " + "I admire the work. " * 30
    monkeypatch.setattr(agents, "complete_json", lambda *a, **k: {"body": long_note})
    mid = linkedin_msgs.draft_for_job(_job(_company()))
    assert "would value connecting" in _body(mid) and len(_body(mid)) <= 300


def test_fallback_trimmed_to_300(tmp_db, monkeypatch):
    monkeypatch.setattr(agents, "complete_json", lambda *a, **k: {"body": ""})
    cid = _company()
    jid = _job(cid)
    with db.connect() as c:
        c.execute("UPDATE jobs SET title=? WHERE id=?", ("Senior " * 80, jid))
    mid = linkedin_msgs.draft_for_job(jid)
    assert 0 < len(_body(mid)) <= 300


def test_name_parse_same_paragraph_and_newline_stops():
    n, u = linkedin_msgs._person_from_text(f"Recruiter: Jane Doe\n{URL}\nApply now")
    assert (n, u) == ("Jane Doe", URL)
    n, u = linkedin_msgs._person_from_text(f"Recruiter: Jane\nApply now {URL}")
    assert n == "Jane"  # \s+ must not swallow the newline into the name


def test_name_and_url_in_different_paragraphs_no_draft(tmp_db):
    desc = "Recruiter: Jane Doe\nline\nline\nline\nline\nOther text https://www.linkedin.com/in/example-person-17"
    assert linkedin_msgs.draft_for_job(_job(_company(), desc=desc)) is None


def test_far_url_with_name_in_slug_ok():
    desc = "Recruiter: Jane Doe\na\nb\nc\nd\nhttps://www.linkedin.com/in/jane-doe-123"
    assert linkedin_msgs._person_from_text(desc) == ("Jane Doe", "https://www.linkedin.com/in/jane-doe-123")


def test_no_company_row_no_draft(tmp_db):
    assert linkedin_msgs.draft_for_job(_job(None, company="Ghost Corp")) is None


def test_pending_li_pitch_blocks_email_pitch_and_reverse(tmp_db):
    cid = _company()
    _li_row(cid, status="draft", kind="connect_note")
    assert not followups.can_email(cid, "pitch")[0]
    assert not followups.can_email(cid, "job")[0]
    cid2 = _company("Other Co")
    ts = db.now()
    with db.connect() as c:
        c.execute("INSERT INTO drafts(company_id,recipient,subject,body,status,kind,created_at,updated_at)"
                  " VALUES(?,?,?,?,?,?,?,?)", (cid2, "a@b.ai", "s", "b", "draft", "pitch", ts, ts))
    assert not followups.can_contact(cid2, "pitch", channel="li")[0]
    assert linkedin_msgs.draft_for_job(_job(cid2, company="Other Co")) is None


def test_sent_li_pitch_counts_for_14_day_job_rule(tmp_db):
    cid = _company()
    _li_row(cid, kind="connect_note", sent_at=_ago(5))
    ok, why = followups.can_email(cid, "job")
    assert not ok and "14 days" in why
    cid2 = _company("Old Co")
    _li_row(cid2, kind="connect_note", sent_at=_ago(20))
    assert followups.can_email(cid2, "job")[0]
