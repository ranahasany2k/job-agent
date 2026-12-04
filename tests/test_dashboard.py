"""Dashboard redesign (Task 9): pages, sidebar, HTMX partials, CSRF, setup secrecy, guide."""
from __future__ import annotations

import pytest

from outreach import db, hunter_db

FAKE_SECRET = "zz-fake-secret-value-9f3a1c"


@pytest.fixture
def client(tmp_db, tmp_path, monkeypatch):
    """Test client with the .env check and schtasks query pointed at harmless fakes."""
    from outreach import dashboard, settings

    env_file = tmp_path / ".env"
    env_file.write_text(f"GMAIL_SENDER=me@example.com\nGMAIL_APP_PASSWORD={FAKE_SECRET}\n", encoding="utf-8")
    monkeypatch.setattr(settings, "ENV_PATH", env_file, raising=False)
    monkeypatch.setattr(settings, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", FAKE_SECRET)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_SECRET + "-gem")
    monkeypatch.setattr(dashboard, "_schedule_info", lambda name="JobHunterNightly": {"registered": False})
    return dashboard.app.test_client()


def _seed_job() -> int:
    jid, _ = hunter_db.upsert_job({
        "source": "fake", "url": "https://acme.example/jobs/1", "company": "Acme AI",
        "title": "ML Engineer", "location": "Remote", "description": "x", "score": 9.0,
        "reasons": ["Python match"],
    })
    hunter_db.set_job_status(jid, "awaiting_approval")
    hunter_db.upsert_application(jid, cover_letter="Dear team", status="awaiting_approval")
    return jid


PAGES = ("/", "/queue", "/needs_you", "/jobs", "/companies", "/linkedin", "/stats", "/setup", "/guide", "/runs")


def test_every_page_200(client):
    for path in PAGES:
        r = client.get(path, follow_redirects=True)
        assert r.status_code == 200, path
        assert "<html" in r.get_data(as_text=True), path


def test_sidebar_has_all_links(client):
    html = client.get("/queue").get_data(as_text=True)
    for href in ("/today", "/queue", "/needs_you", "/jobs", "/companies", "/linkedin", "/stats", "/setup", "/guide"):
        assert f'href="{href}"' in html, href
    for label in ("Today", "Review queue", "Needs you", "LinkedIn Jobs", "People", "Startups (pitch)", "Stats", "Setup", "Guide"):
        assert label in html, label
    assert 'hx-get="/partials/counts"' in html
    assert 'hx-trigger="every 15s"' in html
    assert "X-CSRF-Token" in html
    assert "/static/htmx.min.js" in html and "/static/app.css" in html


def test_partials_have_no_html_shell(client):
    for path in ("/partials/counts", "/partials/stats", "/partials/executor"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "<html" not in r.get_data(as_text=True), path


def test_htmx_approve_returns_partial(client):
    from outreach import dashboard

    jid = _seed_job()
    r = client.post(f"/queue/job/{jid}/approve", data={"csrf": dashboard.CSRF},
                    headers={"HX-Request": "true"})
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "<html" not in html
    with db.connect() as c:
        assert c.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()["status"] == "approved"


def test_htmx_csrf_header_accepted(client):
    from outreach import dashboard

    jid = _seed_job()
    r = client.post(f"/queue/job/{jid}/reject", headers={"HX-Request": "true", "X-CSRF-Token": dashboard.CSRF})
    assert r.status_code == 200
    assert "<html" not in r.get_data(as_text=True)


def test_htmx_post_without_csrf_rejected(client):
    jid = _seed_job()
    r = client.post(f"/queue/job/{jid}/approve", headers={"HX-Request": "true"})
    assert r.status_code == 400
    r2 = client.post(f"/queue/job/{jid}/approve", headers={"HX-Request": "true", "X-CSRF-Token": "wrong"})
    assert r2.status_code == 400
    with db.connect() as c:
        assert c.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()["status"] == "awaiting_approval"


def test_non_js_approve_still_redirects(client):
    from outreach import dashboard

    jid = _seed_job()
    r = client.post(f"/queue/job/{jid}/approve", data={"csrf": dashboard.CSRF})
    assert r.status_code == 302


def test_setup_never_shows_secret_values(client):
    html = client.get("/setup").get_data(as_text=True)
    assert FAKE_SECRET not in html
    assert "GMAIL_APP_PASSWORD" in html
    assert "JobHunterNightly" in html


def test_guide_renders(client):
    r = client.get("/guide")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "Job Hunter" in html
    assert "<h1" in html or "<pre" in html


def test_linkedin_page_lists_messages_escaped(client):
    with db.connect() as c:
        c.execute("INSERT INTO li_messages(person_name,profile_url,kind,body,status,created_at) VALUES(?,?,?,?,?,?)",
                  ("Ada <b>L</b>", "https://www.linkedin.com/in/example-person-15", "connect_note", "Hi <script>x</script>",
                   "approved", db.now()))
        c.execute("INSERT INTO li_unmatched(person_name,snippet,kind,received_at,resolved) VALUES(?,?,?,?,0)",
                  ("Bob", "hello there", "message", db.now()))
    html = client.get("/linkedin").get_data(as_text=True)
    assert "Open &amp; Send" in html or "Open & Send" in html
    assert "<script>x</script>" not in html
    assert "Ada &lt;b&gt;L&lt;/b&gt;" in html
    assert "hello there" in html


def test_stats_page_has_30_rows(client):
    html = client.get("/stats").get_data(as_text=True)
    assert html.count('class="day-row"') == 30
