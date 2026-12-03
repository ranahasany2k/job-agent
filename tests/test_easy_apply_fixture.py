"""Playwright fixture tests for LinkedIn Easy Apply modal step logic."""
from __future__ import annotations

from pathlib import Path

import pytest

from outreach import settings
from outreach.apply import easy_apply, wellfound_apply
from tests.helpers import fake_profile

FIXTURE_HTML = Path(__file__).resolve().parent / "fixtures" / "easy_apply_modal.html"


def _chromium_installed() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _chromium_installed(), reason="playwright chromium browser not installed")


def _new_page(playwright):
    browser = playwright.chromium.launch(headless=True)
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    return browser, context, page


def test_easy_apply_stops_on_unknown_rust_question(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    cv_pdf = tmp_path / "cv.pdf"
    cv_pdf.write_bytes(b"%PDF-1.4 test")

    profile = fake_profile(phone="+923001234567", years_experience={"python": 4})
    job = {"id": 101, "url": FIXTURE_HTML.as_uri(), "company": "Acme AI", "title": "AI Systems Engineer"}
    app = {"cv_pdf": str(cv_pdf), "cover_letter": "Excited to join Acme AI."}

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(FIXTURE_HTML.as_uri(), wait_until="domcontentloaded")
            out = easy_apply.run_on_page(page, job, app, profile, dry_run=False)
            assert out["status"] == "needs_you"
            questions = [q["question"] for q in out["questions"]]
            assert any("Rust" in q for q in questions)
            assert out["screenshot"] and Path(out["screenshot"]).is_file()
            assert not page.locator("#confirmation").is_visible()
        finally:
            context.close()
            browser.close()


def test_easy_apply_dry_run_stops_before_submit(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    cv_pdf = tmp_path / "cv.pdf"
    cv_pdf.write_bytes(b"%PDF-1.4 test")

    profile = fake_profile(phone="+923001234567", years_experience={"python": 4, "rust": 2})
    job = {"id": 102, "url": FIXTURE_HTML.as_uri(), "company": "Acme AI", "title": "AI Systems Engineer"}
    app = {"cv_pdf": str(cv_pdf), "cover_letter": "Excited to join Acme AI."}

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(FIXTURE_HTML.as_uri(), wait_until="domcontentloaded")
            out = easy_apply.run_on_page(page, job, app, profile, dry_run=True)
            assert out["status"] == "applied"
            assert out["reason"] == "dry_run"
            assert out["screenshot"] and Path(out["screenshot"]).is_file()
            assert not page.locator("#confirmation").is_visible()
        finally:
            context.close()
            browser.close()


def test_easy_apply_submits_and_sees_confirmation(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    cv_pdf = tmp_path / "cv.pdf"
    cv_pdf.write_bytes(b"%PDF-1.4 test")

    profile = fake_profile(phone="+923001234567", years_experience={"python": 4, "rust": 2})
    job = {"id": 103, "url": FIXTURE_HTML.as_uri(), "company": "Acme AI", "title": "AI Systems Engineer"}
    app = {"cv_pdf": str(cv_pdf), "cover_letter": "Excited to join Acme AI."}

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(FIXTURE_HTML.as_uri(), wait_until="domcontentloaded")
            out = easy_apply.run_on_page(page, job, app, profile, dry_run=False)
            assert out["status"] == "applied"
            assert page.locator("#confirmation").is_visible()
            assert "Application submitted" in page.locator("#confirmation").inner_text()
        finally:
            context.close()
            browser.close()


def test_easy_apply_detects_captcha_login_and_account_walls(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    profile = fake_profile(phone="+923001234567")

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.set_content('<iframe src="https://www.google.com/recaptcha/api2/anchor"></iframe>')
            out_cap = easy_apply.run_on_page(page, {"id": 201, "url": ""}, {}, profile)
            assert out_cap["status"] == "needs_you"
            assert out_cap["reason"] == "captcha"

            page.set_content('<form><label>Email</label><input type="email"><input type="password"><button>Sign in</button></form>')
            out_login = easy_apply.run_on_page(page, {"id": 202, "url": ""}, {}, profile)
            assert out_login["status"] == "login_required"

            page.set_content('<h2>Create your account</h2><form><input type="email"><input type="password"><button>Create account</button></form>')
            out_acct = easy_apply.run_on_page(page, {"id": 203, "url": ""}, {}, profile)
            assert out_acct["status"] == "needs_you"
            assert out_acct["reason"] == "account_required"
        finally:
            context.close()
            browser.close()


def test_wellfound_apply_modal_dry_run_and_submit(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    profile = fake_profile(phone="+923001234567")
    app = {"cover_letter": "I build production ML and RAG systems."}
    html = """
    <button data-test="apply-button" onclick="document.getElementById('wf-modal').style.display='block'">Apply</button>
    <div id="wf-modal" data-test="apply-modal" style="display:none">
      <label for="wf-phone">Phone</label><input id="wf-phone" name="phone">
      <label for="wf-why">Why do you want to work here?</label><textarea id="wf-why" name="motivation"></textarea>
      <button type="button" onclick="document.getElementById('wf-modal').style.display='none'; document.getElementById('wf-ok').style.display='block'">Submit application</button>
    </div>
    <div id="wf-ok" style="display:none">Application submitted</div>
    """

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.set_content(html)
            dry_out = wellfound_apply.run_on_page(page, {"id": 301, "url": ""}, app, profile, dry_run=True)
            assert dry_out["status"] == "applied"
            assert dry_out["reason"] == "dry_run"
            assert not page.locator("#wf-ok").is_visible()

            page.set_content(html)
            live_out = wellfound_apply.run_on_page(page, {"id": 302, "url": ""}, app, profile, dry_run=False)
            assert live_out["status"] == "applied"
            assert page.locator("#wf-ok").is_visible()
        finally:
            context.close()
            browser.close()


def test_cv_upload_targets_cv_only_and_checks_missing_or_required_other_files(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    fixture = Path(__file__).resolve().parent / "fixtures" / "file_uploads.html"
    profile = fake_profile(phone="+923001234567")

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            # 1) Missing CV file on disk -> failed "cv file missing" before filling anything
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            out_missing = easy_apply.run_on_page(
                page, {"id": 401, "url": ""}, {"cv_pdf": str(tmp_path / "missing.pdf")}, profile
            )
            assert out_missing["status"] == "failed"
            assert out_missing["reason"] == "cv file missing"
            assert page.locator("#phone-in").input_value() == ""

            # 2) Valid CV + required non-CV file input (Cover Letter *) -> needs_you with file question, no Submit
            cv_pdf = tmp_path / "cv.pdf"
            cv_pdf.write_bytes(b"%PDF-1.4 test")
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            out_req = easy_apply.run_on_page(page, {"id": 402, "url": ""}, {"cv_pdf": str(cv_pdf)}, profile)
            assert out_req["status"] == "needs_you"
            assert any(
                q["field_type"] == "file" and q["question"].startswith("File upload:") and "Cover Letter" in q["question"]
                for q in out_req["questions"]
            )
            assert not page.locator("#confirmation").is_visible()

            # 3) Without the required non-CV input -> CV uploaded ONLY to resume, optional portfolio left empty
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            page.evaluate("document.getElementById('cl-wrap').remove()")
            out_ok = easy_apply.run_on_page(page, {"id": 403, "url": ""}, {"cv_pdf": str(cv_pdf)}, profile)
            assert out_ok["status"] == "applied"
            assert page.locator("#resume-in").evaluate("e => e.files.length") == 1
            assert page.locator("#portfolio-in").evaluate("e => e.files.length") == 0
        finally:
            context.close()
            browser.close()


def test_rescan_before_advancing_and_modal_scoped_buttons(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    dyn_fixture = Path(__file__).resolve().parent / "fixtures" / "dynamic_rescan.html"
    inf_fixture = Path(__file__).resolve().parent / "fixtures" / "infinite_rescan.html"
    profile = fake_profile(phone="+923001234567", relocation=False)

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            # 1) Filling select reveals unknown Mars rock field -> caught on re-scan -> needs_you, no Next/bg-submit
            page.goto(dyn_fixture.as_uri(), wait_until="domcontentloaded")
            out_dyn = easy_apply.run_on_page(page, {"id": 411, "url": ""}, {}, profile)
            assert out_dyn["status"] == "needs_you"
            assert any("Mars rock" in q["question"] for q in out_dyn["questions"])
            assert not page.evaluate("Boolean(window.__nextClicked)")
            assert not page.locator("#confirmation").is_visible()

            # 2) Modal open with no Next/Submit inside modal -> must NOT click #bg-submit outside modal
            page.goto(dyn_fixture.as_uri(), wait_until="domcontentloaded")
            page.evaluate("document.getElementById('next-btn').remove()")
            profile_known = fake_profile(
                phone="+923001234567",
                relocation=False,
                answers={"what is your favorite mars rock": "Basalt"},
            )
            out_no_btn = easy_apply.run_on_page(page, {"id": 412, "url": ""}, {}, profile_known)
            assert out_no_btn["status"] == "failed"
            assert out_no_btn["reason"] == "no navigation or submit button found"
            assert not page.locator("#confirmation").is_visible()

            # 3) Form keeps spawning new fields on every fill (>3 passes) -> failed "form kept changing"
            page.goto(inf_fixture.as_uri(), wait_until="domcontentloaded")
            out_inf = easy_apply.run_on_page(page, {"id": 413, "url": ""}, {}, profile)
            assert out_inf["status"] == "failed"
            assert out_inf["reason"] == "form kept changing"
        finally:
            context.close()
            browser.close()


def test_already_applied_on_load_returns_needs_you_never_applied(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    fixture = Path(__file__).resolve().parent / "fixtures" / "already_applied.html"
    profile = fake_profile(phone="+923001234567")

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            out = easy_apply.run_on_page(page, {"id": 421, "url": ""}, {}, profile)
            assert out["status"] == "needs_you"
            assert out["reason"] == "already_applied"
            assert out["screenshot"] and Path(out["screenshot"]).is_file()
        finally:
            context.close()
            browser.close()


def test_signin_modal_without_password_returns_login_required_never_fills_email(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    fixture = Path(__file__).resolve().parent / "fixtures" / "signin_no_password.html"
    profile = fake_profile(email="jane@example.com")

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            out = easy_apply.run_on_page(page, {"id": 431, "url": ""}, {}, profile)
            assert out["status"] == "login_required"
            assert page.locator("#login-email").input_value() == ""
        finally:
            context.close()
            browser.close()


def test_radio_answer_not_in_options_returns_needs_you_before_filling(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    from outreach.apply import browser as browser_mod

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    fixture = Path(__file__).resolve().parent / "fixtures" / "radio_mismatch.html"
    profile = fake_profile(phone="+923001234567", answers={"preferred work mode": "Remote"})

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            out = easy_apply.run_on_page(page, {"id": 441, "url": ""}, {}, profile)
            assert out["status"] == "needs_you"
            assert any("Preferred work mode" in q["question"] for q in out["questions"])
            assert page.locator("#phone-in").input_value() == ""
            assert not page.locator("#confirmation").is_visible()

            # Even if answer_for returns an out-of-options string, browser.py must reject it before filling
            monkeypatch.setattr(
                browser_mod,
                "answer_for",
                lambda q, ft, opts, prof, cl: "+923001234567" if ft != "radio" else "Remote",
            )
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            out2 = easy_apply.run_on_page(page, {"id": 442, "url": ""}, {}, profile)
            assert out2["status"] == "needs_you"
            assert any("Preferred work mode" in q["question"] for q in out2["questions"])
            assert page.locator("#phone-in").input_value() == ""
            assert not page.locator("#confirmation").is_visible()
        finally:
            context.close()
            browser.close()


def test_easy_apply_ignores_bare_jobs_apply_button(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    profile = fake_profile(phone="+923001234567")

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.set_content(
                '<button class="jobs-apply-button" aria-label="Apply on company website">Apply</button>'
            )
            out = easy_apply.run_on_page(page, {"id": 451, "url": ""}, {}, profile)
            assert out["status"] == "failed"
            assert out["reason"] == "apply button not found"
        finally:
            context.close()
            browser.close()


def test_cover_letter_input_mentioning_resume_nearby_never_gets_cv(tmp_path, monkeypatch):
    """Container text says 'resume' but the input's own label is a cover letter -> CV must not go there."""
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    fixture = Path(__file__).resolve().parent / "fixtures" / "file_uploads.html"
    profile = fake_profile(phone="+923001234567")
    cv_pdf = tmp_path / "cv.pdf"
    cv_pdf.write_bytes(b"%PDF-1.4 test")

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            page.evaluate(
                "document.getElementById('cl-wrap').insertAdjacentHTML('beforeend',"
                " '<p>No resume? Upload a cover letter instead.</p>')"
            )
            out = easy_apply.run_on_page(page, {"id": 431, "url": ""}, {"cv_pdf": str(cv_pdf)}, profile)
            assert out["status"] == "needs_you"
            assert page.evaluate("document.getElementById('cl-in').files.length") == 0
            assert not page.locator("#confirmation").is_visible()
        finally:
            context.close()
            browser.close()


def test_curly_apostrophe_already_applied_detected(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    fixture = Path(__file__).resolve().parent / "fixtures" / "already_applied.html"
    profile = fake_profile(phone="+923001234567")

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            page.evaluate(
                "document.body.innerHTML = document.body.innerHTML.split(\"You've\").join('You’ve')"
            )
            assert "You’ve" in page.inner_text("body")
            out = easy_apply.run_on_page(page, {"id": 432, "url": ""}, {}, profile)
            assert out["status"] == "needs_you"
            assert out["reason"] == "already_applied"
        finally:
            context.close()
            browser.close()


def test_submit_without_confirmation_is_needs_you(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    from outreach.apply import browser as browser_mod

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setitem(browser_mod.run_apply_flow.__kwdefaults__, "confirm_timeout_s", 0.2)
    cv_pdf = tmp_path / "cv.pdf"
    cv_pdf.write_bytes(b"%PDF-1.4 test")

    profile = fake_profile(phone="+923001234567", years_experience={"python": 4, "rust": 2})
    job = {"id": 461, "url": FIXTURE_HTML.as_uri(), "company": "Acme AI", "title": "AI Systems Engineer"}
    app = {"cv_pdf": str(cv_pdf), "cover_letter": "Excited to join Acme AI."}

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(FIXTURE_HTML.as_uri(), wait_until="domcontentloaded")
            # Replace Submit handler so it hides the modal and shows NO confirmation
            page.evaluate(
                "() => {"
                "  const btn = document.getElementById('submit-btn');"
                "  const clone = btn.cloneNode(true);"
                "  btn.parentNode.replaceChild(clone, btn);"
                "  clone.addEventListener('click', () => {"
                "    document.getElementById('apply-modal').classList.remove('open');"
                "  });"
                "}"
            )
            out = easy_apply.run_on_page(page, job, app, profile, dry_run=False)
            assert out["status"] == "needs_you"
            assert out["reason"] == "submitted? check manually"
            assert out["reason"] == browser_mod.UNCONFIRMED_REASON
            assert out["screenshot"] and Path(out["screenshot"]).is_file()
            assert not page.locator("#confirmation").is_visible()
        finally:
            context.close()
            browser.close()


def test_post_click_submit_exception_is_needs_you_unknown(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    from outreach.apply import browser as browser_mod

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    cv_pdf = tmp_path / "cv.pdf"
    cv_pdf.write_bytes(b"%PDF-1.4 test")

    profile = fake_profile(phone="+923001234567", years_experience={"python": 4, "rust": 2})
    job = {"id": 462, "url": FIXTURE_HTML.as_uri(), "company": "Acme AI", "title": "AI Systems Engineer"}
    app = {"cv_pdf": str(cv_pdf), "cover_letter": "Excited to join Acme AI."}

    def boom_wait(*a, **kw):
        raise RuntimeError("navigation detached after click")

    monkeypatch.setattr(browser_mod, "_wait_confirmation", boom_wait)

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(FIXTURE_HTML.as_uri(), wait_until="domcontentloaded")
            out = easy_apply.run_on_page(page, job, app, profile, dry_run=False)
            assert out["status"] == "needs_you"
            assert "submission state unknown" in out["reason"].lower()
        finally:
            context.close()
            browser.close()


def test_required_non_cv_file_uses_terminal_manual_reason(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    fixture = Path(__file__).resolve().parent / "fixtures" / "file_uploads.html"
    profile = fake_profile(phone="+923001234567")
    cv_pdf = tmp_path / "cv.pdf"
    cv_pdf.write_bytes(b"%PDF-1.4 test")

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            out = easy_apply.run_on_page(page, {"id": 463, "url": ""}, {"cv_pdf": str(cv_pdf)}, profile)
            assert out["status"] == "needs_you"
            assert out["reason"] != "missing_answer"
            assert "manual" in out["reason"].lower()
        finally:
            context.close()
            browser.close()


def test_post_submit_captcha_is_terminal_and_pre_submit_stays_retryable(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    from outreach.apply import browser as browser_mod

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    cv_pdf = tmp_path / "cv.pdf"
    cv_pdf.write_bytes(b"%PDF-1.4 test")

    profile = fake_profile(phone="+923001234567", years_experience={"python": 4, "rust": 2})
    job = {"id": 464, "url": FIXTURE_HTML.as_uri(), "company": "Acme AI", "title": "AI Systems Engineer"}
    app = {"cv_pdf": str(cv_pdf), "cover_letter": "Excited to join Acme AI."}

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            # 1) Captcha BEFORE submit click stays retryable ("captcha")
            page.set_content('<div id="captcha-box">Verify you are human</div>')
            pre_out = easy_apply.run_on_page(page, job, app, profile, dry_run=False)
            assert pre_out["status"] == "needs_you"
            assert pre_out["reason"] == "captcha"

            # 2) Captcha AFTER submit click returns terminal "submission state unknown: captcha"
            monkeypatch.setattr(browser_mod, "_wait_confirmation", lambda *a, **kw: "captcha")
            page.goto(FIXTURE_HTML.as_uri(), wait_until="domcontentloaded")
            post_out = easy_apply.run_on_page(page, job, app, profile, dry_run=False)
            assert post_out["status"] == "needs_you"
            assert post_out["reason"] == "submission state unknown: captcha"
        finally:
            context.close()
            browser.close()


def test_file_plus_unanswered_text_uses_retryable_missing_answer(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    fixture = Path(__file__).resolve().parent / "fixtures" / "file_uploads.html"
    profile = fake_profile()  # missing phone (text) AND page also has required Cover Letter file input
    cv_pdf = tmp_path / "cv.pdf"
    cv_pdf.write_bytes(b"%PDF-1.4 test")

    with sync_playwright() as p:
        browser, context, page = _new_page(p)
        try:
            page.goto(fixture.as_uri(), wait_until="domcontentloaded")
            out = easy_apply.run_on_page(page, {"id": 465, "url": ""}, {"cv_pdf": str(cv_pdf)}, profile)
            assert out["status"] == "needs_you"
            assert out["reason"] == "missing_answer"
            assert out["questions"]
            assert all(q["field_type"] != "file" for q in out["questions"])
            assert any("phone" in q["question"].lower() for q in out["questions"])
        finally:
            context.close()
            browser.close()
