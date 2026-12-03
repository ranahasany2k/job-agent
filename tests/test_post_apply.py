"""Tests for LinkedIn post apply: public fetch, Gemini vision extract, draft creation, dashboard & CLI."""
from __future__ import annotations

import io
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from outreach import db, jobs, settings

FIX = Path(__file__).resolve().parent / "fixtures"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24


class _FakeResp:
    def __init__(self, text: str = "", status_code: int = 200, url: str = "", content: bytes | None = None):
        self.text = text
        self.status_code = status_code
        self.url = url
        self._content = content if content is not None else text.encode("utf-8")

    def iter_content(self, chunk_size: int = 8192):
        for i in range(0, len(self._content), chunk_size):
            yield self._content[i : i + chunk_size]

    @property
    def content(self) -> bytes:
        return self._content


# ---------------------------------------------------------------------------
# 1. gemini.py
# ---------------------------------------------------------------------------
def test_gemini_raises_when_no_key(monkeypatch):
    from outreach import gemini

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    with pytest.raises(gemini.GeminiUnavailable):
        gemini.extract_json("hello", "{}")


def test_gemini_extract_json_mime_caps_and_call(monkeypatch):
    from outreach import gemini

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.setattr(settings, "GEMINI_VISION_MODEL", "gemini-2.5-flash")

    captured: dict = {}

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            captured["model"] = model
            captured["contents"] = contents
            captured["config"] = config
            return types.SimpleNamespace(text='{"company": "VectorForge", "job_title": "AI Engineer"}')

    class _FakeClient:
        def __init__(self, api_key: str):
            captured["api_key"] = api_key
            self.models = _FakeModels()

    class _FakePart:
        @staticmethod
        def from_bytes(*, data: bytes, mime_type: str):
            return {"data": data, "mime_type": mime_type}

    fake_genai = types.ModuleType("google.genai")
    fake_genai.Client = _FakeClient
    fake_types = types.ModuleType("google.genai.types")
    fake_types.Part = _FakePart
    fake_google = types.ModuleType("google")
    fake_google.genai = fake_genai

    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.genai", fake_genai)
    monkeypatch.setitem(sys.modules, "google.genai.types", fake_types)

    oversize = b"\x89PNG\r\n\x1a\n" + b"a" * (5 * 1024 * 1024 + 10)
    imgs = [PNG_BYTES, oversize, JPEG_BYTES, WEBP_BYTES, PNG_BYTES, JPEG_BYTES]
    out = gemini.extract_json("Extract job", '{"company": "str"}', images=imgs)

    assert out == {"company": "VectorForge", "job_title": "AI Engineer"}
    assert captured["api_key"] == "fake-gemini-key"
    assert captured["model"] == "gemini-2.5-flash"
    assert captured["config"] == {"response_mime_type": "application/json"}
    # Prompt + max 4 valid images (oversize skipped, 5th/6th capped)
    sent_parts = captured["contents"][1:]
    assert len(sent_parts) == 4
    assert [p["mime_type"] for p in sent_parts] == ["image/png", "image/jpeg", "image/webp", "image/png"]


# ---------------------------------------------------------------------------
# 2. fetch_public_post & download_images
# ---------------------------------------------------------------------------
def test_fetch_public_post_parses_text_and_feedshare_images_ignores_avatar(monkeypatch):
    from outreach import post_apply

    html = (FIX / "li_post_public.html").read_text(encoding="utf-8")
    url = "https://www.linkedin.com/posts/janedoe_hiring-ai-activity-123/"

    def fake_get(u, **kwargs):
        assert kwargs.get("cookies") is None
        return _FakeResp(text=html, status_code=200, url=u)

    monkeypatch.setattr(post_apply.requests, "get", fake_get)
    res = post_apply.fetch_public_post(url)
    assert res["error"] is None
    assert "VectorForge" in res["text"]
    assert "talent@vectorforge.ai" in res["text"]
    assert "https://media.licdn.com/dms/image/v2/feedshare-shrink_800/0/123456.jpg" in res["image_urls"]
    assert "https://media.licdn.com/dms/image/v2/article-cover_image-shrink_720/0/999999.png" in res["image_urls"]
    assert all("profile-displayphoto" not in img for img in res["image_urls"])


def test_fetch_public_post_rejects_non_linkedin_and_jobs_view(monkeypatch):
    from outreach import post_apply

    called = False

    def fail_get(*a, **kw):
        nonlocal called
        called = True
        raise AssertionError("network must not be called for disallowed URLs")

    monkeypatch.setattr(post_apply.requests, "get", fail_get)

    for bad in (
        "https://evil.example.com/posts/abc",
        "http://www.linkedin.com/posts/abc",
        "https://www.linkedin.com/jobs/view/123456/",
        "https://www.linkedin.com/in/janedoe/",
    ):
        res = post_apply.fetch_public_post(bad)
        assert res["error"]
        assert res["text"] == ""
    assert not called


def test_fetch_public_post_authwall_and_redirect_checks(monkeypatch):
    from outreach import post_apply

    auth_html = (FIX / "li_authwall.html").read_text(encoding="utf-8")

    # 1. HTTP 999 -> login wall error
    monkeypatch.setattr(post_apply.requests, "get", lambda u, **kw: _FakeResp("", 999, u))
    r1 = post_apply.fetch_public_post("https://www.linkedin.com/posts/abc")
    assert r1["error"] and "login wall" in r1["error"].lower()

    # 2. Redirect to authwall URL
    monkeypatch.setattr(
        post_apply.requests,
        "get",
        lambda u, **kw: _FakeResp(auth_html, 200, "https://www.linkedin.com/authwall?trk=gf"),
    )
    r2 = post_apply.fetch_public_post("https://www.linkedin.com/feed/update/urn:li:activity:1")
    assert r2["error"] and "login wall" in r2["error"].lower()

    # 3. Authwall HTML body even at 200
    monkeypatch.setattr(post_apply.requests, "get", lambda u, **kw: _FakeResp(auth_html, 200, u))
    r3 = post_apply.fetch_public_post("https://www.linkedin.com/pulse/hiring-post")
    assert r3["error"] and "login wall" in r3["error"].lower()

    # 4. lnkd.in redirect outside linkedin.com -> rejected
    monkeypatch.setattr(
        post_apply.requests,
        "get",
        lambda u, **kw: _FakeResp("<html><body>hello</body></html>", 200, "https://not-linkedin.example/post"),
    )
    r4 = post_apply.fetch_public_post("https://lnkd.in/abc123")
    assert r4["error"]

    # 5. lnkd.in redirect to linkedin.com post -> accepted
    pub_html = (FIX / "li_post_public.html").read_text(encoding="utf-8")
    monkeypatch.setattr(
        post_apply.requests,
        "get",
        lambda u, **kw: _FakeResp(pub_html, 200, "https://www.linkedin.com/posts/janedoe_123"),
    )
    r5 = post_apply.fetch_public_post("https://lnkd.in/abc123")
    assert r5["error"] is None
    assert "VectorForge" in r5["text"]


def test_download_images_filters_host_caps_count_and_size(monkeypatch):
    from outreach import post_apply

    big = b"\x89PNG\r\n\x1a\n" + b"x" * (5 * 1024 * 1024 + 5)

    def fake_get(u, **kw):
        if "big.jpg" in u:
            return _FakeResp(status_code=200, url=u, content=big)
        return _FakeResp(status_code=200, url=u, content=PNG_BYTES)

    monkeypatch.setattr(post_apply.requests, "get", fake_get)
    urls = [
        "https://evil.example.com/a.png",
        "http://media.licdn.com/insecure.png",
        "https://media.licdn.com/big.jpg",
        "https://media.licdn.com/1.png",
        "https://media.licdn.com/2.png",
        "https://media.licdn.com/3.png",
        "https://media.licdn.com/4.png",
        "https://media.licdn.com/5.png",
    ]
    out = post_apply.download_images(urls)
    assert len(out) == 4
    assert all(b == PNG_BYTES for b in out)


# ---------------------------------------------------------------------------
# 3. extract()
# ---------------------------------------------------------------------------
def test_extract_drops_hallucinated_email_keeps_regex_and_subject_hint(monkeypatch):
    from outreach import gemini, post_apply

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "fake-key")

    def fake_gemini(prompt, schema_hint, images=()):
        return {
            "company": "Acme Robotics",
            "job_title": "ML Engineer",
            "location": "Dubai",
            "remote": False,
            "apply_emails": ["Hallucinated@fake.ai", "HR@Acme.io"],
            "apply_url": None,
            "subject_hint": "ML Engineer - Khan",
            "requirements": ["PyTorch", "Docker"],
            "summary": "Building warehouse robots.",
        }

    monkeypatch.setattr(gemini, "extract_json", fake_gemini)
    text = "Hiring ML Engineer at Acme Robotics in Dubai! Send resume to Jobs@acme.io and hr@acme.io. Use subject: ML Engineer - Khan."
    res = post_apply.extract(text, images=[])
    # regex hits first, hallucinated email not in text dropped (no images), lowercase + dedupe
    assert res["apply_emails"] == ["jobs@acme.io", "hr@acme.io"]
    assert res["subject_hint"] == "ML Engineer - Khan"
    assert res["company"] == "Acme Robotics"


def test_extract_keeps_image_email(monkeypatch):
    from outreach import gemini, post_apply

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "fake-key")
    monkeypatch.setattr(
        gemini,
        "extract_json",
        lambda p, s, images=(): {
            "company": "VisionCo",
            "job_title": "CV Engineer",
            "location": "Remote",
            "remote": True,
            "apply_emails": ["apply@visionco.ai"],
            "apply_url": None,
            "subject_hint": None,
            "requirements": [],
            "summary": "Computer vision role.",
        },
    )
    res_img = post_apply.extract("See flyer attached", images=[PNG_BYTES])
    assert res_img["apply_emails"] == ["apply@visionco.ai"]


def test_extract_warns_and_falls_back_when_no_gemini_key(monkeypatch):
    from outreach import llm, post_apply

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(
        llm,
        "complete_json",
        lambda p, s: {
            "company": "FallbackCo",
            "job_title": "Backend Engineer",
            "location": "",
            "remote": None,
            "apply_emails": ["invented@nope.ai"],
            "apply_url": None,
            "subject_hint": None,
            "requirements": [],
            "summary": "Fallback text extract.",
        },
    )
    res_fb = post_apply.extract("Hiring Backend Engineer, email careers@fallback.io", images=[PNG_BYTES])
    assert any("image skipped: add GEMINI_API_KEY" in w for w in res_fb["warnings"])
    assert res_fb["apply_emails"] == ["careers@fallback.io"]


# ---------------------------------------------------------------------------
# 4. apply_from_post() & process_job(rounds=1)
# ---------------------------------------------------------------------------
def test_apply_from_post_creates_job_with_recipient_and_subject_hint(tmp_db, monkeypatch):
    from outreach import post_apply

    monkeypatch.setattr(
        post_apply,
        "extract",
        lambda text, images: {
            "company": "NeuralPulse",
            "job_title": "AI Systems Engineer",
            "location": "Remote",
            "remote": True,
            "apply_emails": ["hiring@neuralpulse.ai"],
            "apply_url": None,
            "subject_hint": "AI Systems - Candidate",
            "requirements": ["Python", "LLMs"],
            "summary": "Build agent workflows.",
            "warnings": [],
        },
    )

    recorded: dict = {}

    def fake_process_job(jid: int, rounds: int | None = None):
        recorded["jid"] = jid
        recorded["rounds"] = rounds
        with db.connect() as c:
            row = c.execute("SELECT company_id, recipient FROM job_posts WHERE id=?", (jid,)).fetchone()
            cid = row["company_id"]
            c.execute(
                "INSERT INTO drafts (company_id, recipient, subject, body, critic_score, grounding_flags, llm_backend, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (cid, row["recipient"], "Default subject", "Hello team", 8, "[]", "llm", "draft", db.now(), db.now()),
            )
        db.set_status(cid, "drafted")

    monkeypatch.setattr(jobs, "process_job", fake_process_job)
    res = post_apply.apply_from_post(text="NeuralPulse is hiring AI Systems Engineer. Email hiring@neuralpulse.ai.")

    assert recorded["rounds"] == 1
    assert res["job_id"] == recorded["jid"]
    assert res["recipient"] == "hiring@neuralpulse.ai"
    assert res["draft_status"] == "drafted"
    with db.connect() as c:
        draft = c.execute("SELECT recipient, subject, status FROM drafts ORDER BY id DESC LIMIT 1").fetchone()
    assert draft["recipient"] == "hiring@neuralpulse.ai"
    assert draft["subject"] == "AI Systems - Candidate"
    assert draft["status"] == "draft"


def test_apply_from_post_no_email_sets_needs_contact_and_warning(tmp_db, monkeypatch):
    from outreach import post_apply

    monkeypatch.setattr(
        post_apply,
        "extract",
        lambda text, images: {
            "company": "StealthAI",
            "job_title": "Founding Engineer",
            "location": "",
            "remote": True,
            "apply_emails": [],
            "apply_url": "https://stealth.ai/careers",
            "subject_hint": None,
            "requirements": ["FastAPI"],
            "summary": "Early team.",
            "warnings": [],
        },
    )

    def fake_process_job(jid: int, rounds: int | None = None):
        with db.connect() as c:
            cid = c.execute("SELECT company_id FROM job_posts WHERE id=?", (jid,)).fetchone()["company_id"]
            c.execute(
                "INSERT INTO drafts (company_id, recipient, subject, body, critic_score, grounding_flags, llm_backend, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (cid, None, "Founding Engineer", "Hello", 7, "[]", "llm", "draft", db.now(), db.now()),
            )
        db.set_status(cid, "needs_contact")

    monkeypatch.setattr(jobs, "process_job", fake_process_job)
    res = post_apply.apply_from_post(text="StealthAI hiring Founding Engineer via https://stealth.ai/careers")
    assert res["recipient"] is None
    assert res["draft_status"] == "needs_contact"
    assert any("no apply email found" in w and "https://stealth.ai/careers" in w for w in res["warnings"])


def test_process_job_rounds_one_calls_pitch_once(tmp_db, monkeypatch):
    jid = jobs.create_job(
        "https://www.linkedin.com/posts/abc",
        "OneRoundCo",
        "AI Engineer",
        "Python and LLM agents.",
        "",
        "jobs@oneround.ai",
    )
    pitch_calls = []
    critic_calls = []

    def fake_pitch(job, res, prev, critique):
        pitch_calls.append(len(pitch_calls) + 1)
        return {
            "subject": "AI Engineer application",
            "body": "Hi OneRoundCo hiring team, I build Python LLM agents.",
            "linkedin_note": "Hi! Applied for AI Engineer.",
            "matched_requirements": [],
            "gaps": [],
            "changes_made": [],
        }

    def fake_critic(job, res, draft):
        critic_calls.append(len(critic_calls) + 1)
        # Low score so DEBATE_ROUNDS > 1 would normally continue, verifying rounds=1 stops at 1
        return {"score": 4, "would_shortlist": False, "problems": ["too short"], "unsupported_claims": [], "must_fix": ["more"]}

    monkeypatch.setattr(jobs, "_pitch", fake_pitch)
    monkeypatch.setattr(jobs, "_critic", fake_critic)

    jobs.process_job(jid, rounds=1)
    assert len(pitch_calls) == 1
    assert len(critic_calls) == 1
    with db.connect() as c:
        row = c.execute("SELECT status FROM job_posts WHERE id=?", (jid,)).fetchone()
        draft = c.execute("SELECT recipient, status FROM drafts ORDER BY id DESC LIMIT 1").fetchone()
    assert row["status"] == "drafted"
    assert draft["recipient"] == "jobs@oneround.ai"
    assert draft["status"] == "draft"


# ---------------------------------------------------------------------------
# 5. Dashboard POST /jobs/from_post & GET /jobs
# ---------------------------------------------------------------------------
def test_dashboard_jobs_from_post_routes_and_validation(tmp_db, monkeypatch):
    from outreach import dashboard, post_apply

    client = dashboard.app.test_client()

    # Page contains the new card and escapes properly
    r_get = client.get("/jobs")
    assert r_get.status_code == 200
    html = r_get.get_data(as_text=True)
    assert "Apply from LinkedIn post" in html
    assert "/jobs/from_post" in html

    # Empty submission -> flash error + redirect
    r_empty = client.post(
        "/jobs/from_post",
        data={"csrf": dashboard.CSRF, "url": "", "text": ""},
        follow_redirects=True,
    )
    assert r_empty.status_code == 200
    assert "Provide a LinkedIn post URL, paste the post text, or upload an image" in r_empty.get_data(as_text=True)

    # Non-image upload rejected
    r_bad_img = client.post(
        "/jobs/from_post",
        data={
            "csrf": dashboard.CSRF,
            "images": (io.BytesIO(b"not-an-image-at-all"), "evil.txt"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert r_bad_img.status_code == 200
    assert "PNG, JPEG, or WebP" in r_bad_img.get_data(as_text=True)

    # Oversize upload (> 5 MB) rejected
    big_png = b"\x89PNG\r\n\x1a\n" + b"0" * (5 * 1024 * 1024 + 1)
    r_big = client.post(
        "/jobs/from_post",
        data={
            "csrf": dashboard.CSRF,
            "images": (io.BytesIO(big_png), "big.png"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert r_big.status_code == 200
    assert "5 MB" in r_big.get_data(as_text=True)

    # Valid text submission -> 302 and start_from_post called
    started: list[dict] = []
    monkeypatch.setattr(
        post_apply,
        "start_from_post",
        lambda job_id, url="", text="", images=(): started.append(
            {"job_id": job_id, "url": url, "text": text, "images": images}
        ),
    )
    r_ok = client.post(
        "/jobs/from_post",
        data={
            "csrf": dashboard.CSRF,
            "url": "https://www.linkedin.com/posts/test_123",
            "text": "Hiring ML Engineer at TestCo, email hr@testco.ai",
            "images": (io.BytesIO(PNG_BYTES), "post.png"),
        },
        content_type="multipart/form-data",
    )
    assert r_ok.status_code == 302
    assert len(started) == 1
    assert started[0]["url"] == "https://www.linkedin.com/posts/test_123"
    assert "hr@testco.ai" in started[0]["text"]
    assert started[0]["images"] == [PNG_BYTES]
    with db.connect() as c:
        row = c.execute("SELECT job_title, status FROM job_posts WHERE id=?", (started[0]["job_id"],)).fetchone()
    assert row["job_title"] == "Reading post…"
    assert row["status"] == "queued"


# ---------------------------------------------------------------------------
# 6. CLI python -m outreach.post_apply
# ---------------------------------------------------------------------------
def test_cli_prints_json(tmp_db, tmp_path, monkeypatch, capsys):
    from outreach import post_apply

    text_file = tmp_path / "post.txt"
    text_file.write_text("Hiring AI Engineer at CliCo. Email cli@clico.ai.", encoding="utf-8")
    img_file = tmp_path / "flyer.png"
    img_file.write_bytes(PNG_BYTES)

    called: dict = {}

    def fake_apply(url="", text="", images=()):
        called["url"] = url
        called["text"] = text
        called["images"] = images
        return {
            "job_id": 7,
            "draft_status": "drafted",
            "recipient": "cli@clico.ai",
            "warnings": [],
            "extracted": {"company": "CliCo"},
        }

    monkeypatch.setattr(post_apply, "apply_from_post", fake_apply)
    post_apply.main(["https://www.linkedin.com/posts/clico", "--text-file", str(text_file), "--image", str(img_file)])
    out = json.loads(capsys.readouterr().out)
    assert out["job_id"] == 7
    assert out["recipient"] == "cli@clico.ai"
    assert called["url"] == "https://www.linkedin.com/posts/clico"
    assert "CliCo" in called["text"]
    assert called["images"] == [PNG_BYTES]


def test_login_wall_surfaces_on_job_row_and_escapes_html(tmp_db, monkeypatch):
    from outreach import dashboard, post_apply

    monkeypatch.setattr(
        post_apply,
        "fetch_public_post",
        lambda url: {"text": "", "image_urls": [], "error": "login wall: <script>alert(1)</script> paste text"},
    )
    jid = jobs.create_job("https://www.linkedin.com/posts/blocked", "Reading post…", "Reading post…", "(reading post)", "", "")
    post_apply._run_from_post(jid, url="https://www.linkedin.com/posts/blocked")

    with db.connect() as c:
        row = c.execute("SELECT status, note FROM job_posts WHERE id=?", (jid,)).fetchone()
    assert row["status"] == "error"
    assert "login wall:" in row["note"]

    client = dashboard.app.test_client()
    html = client.get("/jobs").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
