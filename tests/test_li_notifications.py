"""Offline tests for LinkedIn reply detection (Gmail notification emails) and open/send endpoints."""
from __future__ import annotations

from pathlib import Path

from outreach import db, linkedin_msgs
from outreach.discovery import li_notifications

FIX = Path(__file__).parent / "fixtures"
URL = "https://www.linkedin.com/in/jane-doe-123"


def _sent(name="Jane Doe", url=URL, status="sent", body="hello there") -> int:
    with db.connect() as c:
        return c.execute(
            "INSERT INTO li_messages(person_name,profile_url,kind,body,status,created_at,sent_at)"
            " VALUES(?,?,?,?,?,?,?)", (name, url, "connect_note", body, status, db.now(), db.now())).lastrowid


def test_parse_message_notification():
    r = li_notifications.parse((FIX / "li_notif_message.eml").read_bytes())
    assert r["kind"] == "message"
    assert r["person_name"] == "Jane Doe"
    assert "happy to chat" in r["snippet"]
    assert r["received_at"].startswith("2026-11-29")


def test_parse_accepted():
    r = li_notifications.parse((FIX / "li_notif_accepted.eml").read_bytes())
    assert r["kind"] == "accepted"
    assert r["person_name"] == "Jane Doe"
    assert r["received_at"].startswith("2026-11-29")


def test_unique_name_matches(tmp_db):
    mid = _sent()
    res = linkedin_msgs.apply_notifications(
        [{"kind": "message", "person_name": "  jane   DOE ", "snippet": "hi!", "received_at": db.now()}])
    assert res == {"matched": 1, "unmatched": 0}
    with db.connect() as c:
        row = c.execute("SELECT * FROM li_messages WHERE id=?", (mid,)).fetchone()
        reply = c.execute("SELECT * FROM li_messages WHERE kind='reply'").fetchone()
    assert row["replied_at"] and row["reply_snippet"] == "hi!"
    assert reply["status"] == "draft" and reply["person_name"] == "Jane Doe" and reply["body"]


def test_ambiguous_name_is_unmatched(tmp_db):
    _sent(url=URL + "a")
    _sent(url=URL + "b")
    res = linkedin_msgs.apply_notifications(
        [{"kind": "message", "person_name": "Jane Doe", "snippet": "hi", "received_at": db.now()}])
    assert res == {"matched": 0, "unmatched": 1}
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM li_unmatched WHERE resolved=0").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM li_messages WHERE kind='reply'").fetchone()[0] == 0


def test_unknown_name_is_unmatched(tmp_db):
    res = linkedin_msgs.apply_notifications(
        [{"kind": "accepted", "person_name": "Nobody Here", "snippet": "", "received_at": db.now()}])
    assert res == {"matched": 0, "unmatched": 1}


def test_open_returns_url_and_body(tmp_db):
    from outreach import dashboard
    mid = _sent(status="approved", body="my body")
    r = dashboard.app.test_client().get(f"/li/{mid}/open")
    assert r.status_code == 200
    assert r.get_json() == {"url": URL, "body": "my body"}


def test_sent_route_requires_csrf(tmp_db):
    from outreach import dashboard
    mid = _sent(status="approved")
    client = dashboard.app.test_client()
    assert client.post(f"/li/{mid}/sent", data={}).status_code == 403
    with db.connect() as c:
        assert c.execute("SELECT status FROM li_messages WHERE id=?", (mid,)).fetchone()[0] == "approved"
    assert client.post(f"/li/{mid}/sent", data={"csrf": dashboard.CSRF}).status_code in (200, 302)
    with db.connect() as c:
        assert c.execute("SELECT status FROM li_messages WHERE id=?", (mid,)).fetchone()[0] == "sent"


# ---- review round 1 ----
def _raw(name, **swap):
    s = (FIX / name).read_text(encoding="utf-8")
    for a, b in swap.items():
        pass
    return s


def test_spoofed_sender_is_rejected():
    s = _raw("li_notif_message.eml").replace("<messages-noreply@linkedin.com>", "<evil@attacker.example>")
    assert li_notifications.parse(s.encode()) is None
    s2 = _raw("li_notif_message.eml").replace("Jane Doe via LinkedIn <messages-noreply@linkedin.com>",
                                               '"messages-noreply@linkedin.com" <evil@attacker.example>')
    assert li_notifications.parse(s2.encode()) is None


def test_missing_or_failed_dkim_is_rejected():
    s = _raw("li_notif_message.eml")
    no_auth = "\n".join(l for l in s.splitlines() if not l.startswith("Authentication-Results"))
    assert li_notifications.parse(no_auth.encode()) is None
    failed = s.replace("dkim=pass", "dkim=fail").replace("dmarc=pass", "dmarc=fail")
    assert li_notifications.parse(failed.encode()) is None
    foreign = s.replace("@linkedin.com", "@attacker.example").replace("header.from=linkedin.com", "header.from=attacker.example")
    assert li_notifications.parse(foreign.encode()) is None


def test_only_outreach_kinds_match(tmp_db):
    with db.connect() as c:
        c.execute("INSERT INTO li_messages(person_name,profile_url,kind,body,status,created_at) "
                  "VALUES('Jane Doe',?, 'reply','x','sent',?)", (URL, db.now()))
    res = linkedin_msgs.apply_notifications(
        [{"kind": "message", "person_name": "Jane Doe", "snippet": "", "received_at": db.now()}])
    assert res == {"matched": 0, "unmatched": 1}


def test_slug_mismatch_is_unmatched(tmp_db):
    _sent()
    bad = {"kind": "message", "person_name": "Jane Doe", "snippet": "", "received_at": db.now(),
           "profile_slug": "someone-else-9"}
    assert linkedin_msgs.apply_notifications([bad]) == {"matched": 0, "unmatched": 1}
    good = {**bad, "profile_slug": "Jane-Doe-123", "received_at": "2026-12-01T00:00:00+00:00"}
    assert linkedin_msgs.apply_notifications([good]) == {"matched": 1, "unmatched": 0}


def test_accepted_is_not_a_reply(tmp_db):
    mid = _sent()
    linkedin_msgs.apply_notifications(
        [{"kind": "accepted", "person_name": "Jane Doe", "snippet": "", "received_at": "2026-11-29T10:00:00+00:00"}])
    with db.connect() as c:
        row = c.execute("SELECT * FROM li_messages WHERE id=?", (mid,)).fetchone()
        assert row["replied_at"] is None and row["accepted_at"] == "2026-11-29T10:00:00+00:00"
        assert c.execute("SELECT COUNT(*) FROM li_messages WHERE kind='reply'").fetchone()[0] == 0
    # a later real message still counts as a reply
    res = linkedin_msgs.apply_notifications(
        [{"kind": "message", "person_name": "Jane Doe", "snippet": "hey", "received_at": db.now()}])
    assert res["matched"] == 1


def test_accepted_unknown_goes_unmatched_with_kind(tmp_db):
    linkedin_msgs.apply_notifications(
        [{"kind": "accepted", "person_name": "Nobody Here", "snippet": "", "received_at": db.now()}])
    with db.connect() as c:
        assert c.execute("SELECT kind FROM li_unmatched").fetchone()[0] == "accepted"


def test_open_rejects_unsafe_url(tmp_db):
    from outreach import dashboard
    mid = _sent(url="javascript:alert(1)", status="approved")
    assert dashboard.app.test_client().get(f"/li/{mid}/open").status_code == 400
    mid2 = _sent(url="https://evil-linkedin.com/in/example-person-8", status="approved")
    assert dashboard.app.test_client().get(f"/li/{mid2}/open").status_code == 400


def test_open_requires_approved(tmp_db):
    from outreach import dashboard
    mid = _sent(status="draft")
    assert dashboard.app.test_client().get(f"/li/{mid}/open").status_code == 409


def test_back_redirect_same_host_only(tmp_db):
    from outreach import dashboard
    mid = _sent(status="draft")
    c = dashboard.app.test_client()
    r = c.post(f"/li/{mid}/reject", data={"csrf": dashboard.CSRF}, headers={"Referer": "https://evil.example/x"})
    assert "evil.example" not in r.headers["Location"]
    r = c.post(f"/li/{mid}/approve", data={"csrf": dashboard.CSRF}, headers={"Referer": "http://localhost/jobs"})
    assert r.headers["Location"].endswith("/jobs")


def test_snippet_fallback_keeps_lines_containing_name():
    s = _raw("li_notif_message.eml").replace('<p class="message-body">', '<p>')
    s = s.replace("Thanks for reaching out, happy", "Jane Doe's team says happy")
    r = li_notifications.parse(s.encode())
    assert "team says happy" in r["snippet"]
