"""Playwright fixture tests for the deterministic ATS engine + executor routing."""
from __future__ import annotations

from pathlib import Path

import pytest

from outreach import executor, settings
from outreach.apply import agent_apply, ats_apply, browser
from tests.helpers import fake_profile

FIX = Path(__file__).resolve().parent / "fixtures"


def _chromium_installed() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


needs_chromium = pytest.mark.skipif(not _chromium_installed(), reason="playwright chromium browser not installed")


def _run(name, tmp_path, monkeypatch, dry_run, ats):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF-1.4 test")
    profile = fake_profile(email="test@example.com", phone="+923001234567")
    url = (FIX / name).as_uri()
    job = {"id": 7, "url": url, "company": "Acme", "title": "AI Engineer", "apply_type": "ats", "ats": ats}
    app = {"cv_pdf": str(cv), "cover_letter": "Hello."}
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        ctx = b.new_context(viewport={"width": 1280, "height": 900})
        page = ctx.new_page()
        try:
            out = ats_apply.apply(page, job, app, profile, dry_run=dry_run)
            submitted = page.locator("#submitted").count() > 0
        finally:
            ctx.close()
            b.close()
    return out, submitted


@needs_chromium
def test_greenhouse_dry_run_stops_before_submit(tmp_path, monkeypatch):
    out, submitted = _run("ats_greenhouse.html", tmp_path, monkeypatch, True, "greenhouse")
    assert (out["status"], out["reason"], submitted) == ("applied", "dry_run", False)


@needs_chromium
def test_lever_dry_run_stops_before_submit(tmp_path, monkeypatch):
    out, submitted = _run("ats_lever.html", tmp_path, monkeypatch, True, "lever")
    assert (out["status"], out["reason"], submitted) == ("applied", "dry_run", False)


@needs_chromium
def test_ashby_dry_run_stops_before_submit(tmp_path, monkeypatch):
    out, submitted = _run("ats_ashby.html", tmp_path, monkeypatch, True, "ashby")
    assert (out["status"], out["reason"], submitted) == ("applied", "dry_run", False)


@needs_chromium
def test_greenhouse_real_submit_confirms(tmp_path, monkeypatch):
    out, submitted = _run("ats_greenhouse.html", tmp_path, monkeypatch, False, "greenhouse")
    assert out["status"] == "applied"
    assert out["reason"] == "submitted"
    assert submitted


@needs_chromium
def test_unknown_page_is_unsupported_form(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        ctx = b.new_context()
        page = ctx.new_page()
        try:
            page.goto("about:blank")
            out = ats_apply.run_on_page(page, {"id": 1}, {}, fake_profile(), dry_run=False)
        finally:
            ctx.close()
            b.close()
    assert out["status"] == "failed"
    assert out["reason"] == "unsupported_form"


def test_no_fallback_after_submit_click():
    called = []

    def primary(job, app, profile, dry_run=False):
        return browser.outcome("needs_you", reason=browser.UNCONFIRMED_REASON)

    def fallback(job, app, profile, dry_run=False):
        called.append(1)
        return browser.outcome("applied")

    out = executor._with_fallback(primary, fallback)({}, {}, fake_profile(), False)
    assert out["reason"] == browser.UNCONFIRMED_REASON
    assert not called


def test_fallback_only_on_unsupported_form():
    called = []

    def fallback(job, app, profile, dry_run=False):
        called.append(1)
        return browser.outcome("needs_you", reason="from_fallback")

    unsupported = lambda *a, **k: browser.outcome("failed", reason="unsupported_form")
    other_fail = lambda *a, **k: browser.outcome("failed", reason="boom")
    assert executor._with_fallback(unsupported, fallback)({}, {}, None, False)["reason"] == "from_fallback"
    assert called == [1]
    assert executor._with_fallback(other_fail, fallback)({}, {}, None, False)["reason"] == "boom"
    assert called == [1]


def test_workday_needs_account(monkeypatch):
    import subprocess

    def fail(*a, **k):
        raise AssertionError("must not open browser/subprocess")

    monkeypatch.setattr(browser, "open_context", fail)
    monkeypatch.setattr(subprocess, "run", fail)
    job = {"id": 1, "url": "https://acme.wd1.myworkdayjobs.com/x", "apply_type": "ats", "ats": "workday"}
    out = executor.route(job)(job, {}, fake_profile(), False)
    assert out["status"] == "needs_you"
    assert out["reason"] == "account_required"


def test_route_known_ats_uses_ats_adapter():
    for ats in ("greenhouse", "lever", "ashby"):
        fn = executor.route({"apply_type": "ats", "ats": ats, "url": "https://x.example/job"})
        assert fn is not executor._AGENT_ADAPTER


@needs_chromium
@pytest.mark.parametrize("name,ats", [("ats_lever_reveal.html", "lever"), ("ats_ashby_reveal.html", "ashby")])
def test_apply_click_reveals_form_dry_run(name, ats, tmp_path, monkeypatch):
    out, submitted = _run(name, tmp_path, monkeypatch, True, ats)
    assert (out["status"], out["reason"], submitted) == ("applied", "dry_run", False)


@needs_chromium
def test_decoy_submit_button_never_clicked(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF-1.4 test")
    job = {"id": 8, "url": (FIX / "ats_greenhouse_decoy.html").as_uri(), "ats": "greenhouse"}
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        try:
            out = ats_apply.apply(page, job, {"cv_pdf": str(cv)}, fake_profile(email="t@example.com", phone="1"), dry_run=False)
            decoy = page.locator("#decoy_clicked").count()
            real = page.locator("#submitted").count()
        finally:
            b.close()
    assert decoy == 0
    assert real == 1 and out["status"] == "applied"


@needs_chromium
def test_unsupported_page_with_password_is_account_required(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        try:
            page.set_content("<form><input type='text' name='u'><input type='password' name='p'></form>")
            out = ats_apply.run_on_page(page, {"id": 2}, {}, fake_profile())
        finally:
            b.close()
    assert out["status"] == "needs_you" and out["reason"] == "account_required"


@needs_chromium
def test_unsupported_page_with_captcha_is_needs_you(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(browser, "detect_captcha", lambda page: True)
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        try:
            page.set_content("<p>hello</p>")
            out = ats_apply.run_on_page(page, {"id": 3}, {}, fake_profile())
        finally:
            b.close()
    assert out["status"] == "needs_you" and out["reason"] == "captcha"


def test_ats_adapter_never_falls_back_after_unconfirmed(monkeypatch):
    called = []
    monkeypatch.setattr(agent_apply, "apply", lambda *a, **k: called.append(1) or browser.outcome("applied"))
    monkeypatch.setattr(ats_apply, "apply", lambda page, *a, **k: browser.outcome("needs_you", reason=browser.UNCONFIRMED_REASON))

    from contextlib import contextmanager

    @contextmanager
    def fake_ctx(site, headless=False):
        yield None, object()

    monkeypatch.setattr(browser, "open_context", fake_ctx)
    job = {"id": 1, "url": "https://boards.greenhouse.io/a/jobs/1", "apply_type": "ats", "ats": "greenhouse"}
    out = executor.route(job)(job, {}, fake_profile(), False)
    assert out["reason"] == browser.UNCONFIRMED_REASON
    assert not called


@needs_chromium
def test_bare_type_submit_is_never_clicked_without_real_submit(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF-1.4 test")
    job = {"id": 9, "url": (FIX / "ats_greenhouse_nosubmit.html").as_uri(), "ats": "greenhouse"}
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        page = b.new_page()
        try:
            out = ats_apply.apply(page, job, {"cv_pdf": str(cv)}, fake_profile(email="t@example.com", phone="1"), dry_run=False)
            decoy = page.locator("#decoy_clicked").count()
        finally:
            b.close()
    assert decoy == 0
    assert out["status"] != "applied"
