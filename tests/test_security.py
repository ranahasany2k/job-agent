"""Security guards: SSRF, DNS rebinding / cross-origin, open redirect, email header injection."""
import pytest


@pytest.mark.parametrize("url", ["http://127.0.0.1:5057/", "http://localhost/", "http://10.0.0.5/", "http://192.168.1.1/",
                                 "http://169.254.169.254/latest/meta-data", "file:///etc/passwd", "ftp://example.com/"])
def test_fetch_refuses_internal_urls(url):
    from outreach import fetch
    with pytest.raises(fetch.FetchError):
        fetch.assert_public_url(url)


def test_fetch_rechecks_redirect_targets(monkeypatch):
    from outreach import fetch

    class Resp:
        is_redirect = True
        headers = {"Location": "http://127.0.0.1:5057/queue"}
        status_code = 302
        def close(self): pass

    monkeypatch.setattr(fetch, "allowed_by_robots", lambda u: True)
    monkeypatch.setattr(fetch, "assert_public_url",
                        lambda u: (_ for _ in ()).throw(fetch.FetchError("internal")) if "127.0.0.1" in u else None)
    monkeypatch.setattr(fetch._session, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(fetch, "_wait_for_host", lambda h: None)
    monkeypatch.setattr(fetch.time, "sleep", lambda s: None)
    with pytest.raises(fetch.FetchError):
        fetch.get("https://evil.example/", retries=0)


def test_dashboard_rejects_foreign_host_and_origin(tmp_db):
    from outreach import dashboard
    c = dashboard.app.test_client()
    assert c.get("/today", headers={"Host": "attacker.example"}).status_code == 403
    r = c.post("/connections/add", data={"csrf": dashboard.CSRF}, headers={"Origin": "https://attacker.example"})
    assert r.status_code == 403


def test_mark_applied_ignores_external_next(tmp_db, tmp_profile):
    from outreach import dashboard, hunter_db
    jid, _ = hunter_db.upsert_job({"source": "manual", "url": "https://x.example/j/1", "company": "X", "title": "T"})
    r = dashboard.app.test_client().post(f"/job/{jid}/applied", data={"csrf": dashboard.CSRF, "next": "//evil.example"})
    assert r.status_code == 302 and "evil.example" not in r.headers["Location"]


def test_mail_headers_strip_newlines():
    from outreach import mailer
    assert mailer._header("Hi\r\nBcc: x@evil.com") == "Hi Bcc: x@evil.com"
    assert not mailer._EMAIL.fullmatch("a@b.co\n")
