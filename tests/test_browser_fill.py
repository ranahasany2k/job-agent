"""Playwright fixture tests for form-filling hardening in browser.py."""
from __future__ import annotations

from pathlib import Path

import pytest

from outreach import settings
from outreach.apply import browser as browser_mod
from outreach.apply import easy_apply
from tests.helpers import fake_profile

FIX = Path(__file__).resolve().parent / "fixtures"
REACT = FIX / "react_form.html"
SCOPE = FIX / "modal_scope.html"


def _chromium_installed() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _chromium_installed(), reason="playwright chromium browser not installed")


@pytest.fixture
def page(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        pg = context.new_page()
        try:
            yield pg
        finally:
            context.close()
            browser.close()


def _field(fields, question):
    return next(f for f in fields if f["question"] == question)


def test_react_input_marked_valid(page):
    page.goto(REACT.as_uri(), wait_until="domcontentloaded")
    fields, _files, err = browser_mod._collect_step_fields(page)
    assert err is None
    f = _field(fields, "Years of experience with Python")
    browser_mod._fill_field(f, "4")
    assert page.locator("#react-in").get_attribute("data-valid") == "1"


def test_combobox_option_selected(page):
    page.goto(REACT.as_uri(), wait_until="domcontentloaded")
    fields, _files, _err = browser_mod._collect_step_fields(page)
    f = _field(fields, "Country")
    assert f["field_type"] == "combobox"
    assert f["options"] == ["Pakistan", "UAE"]
    browser_mod._fill_field(f, "pakistan")
    assert page.locator("#country-cb").inner_text().strip() == "Pakistan"


def test_shadow_dom_field_collected(page):
    page.goto(REACT.as_uri(), wait_until="domcontentloaded")
    fields, _files, _err = browser_mod._collect_step_fields(page)
    assert "Phone" in [f["question"] for f in fields]


def test_arabic_label_goes_needs_you(page):
    page.goto(REACT.as_uri(), wait_until="domcontentloaded")
    profile = fake_profile(phone="+923001234567", years_experience={"python": 4})
    out = easy_apply.run_on_page(page, {"id": 501, "url": ""}, {}, profile, dry_run=False)
    assert out["status"] == "needs_you"
    assert any("سنوات الخبرة في بايثون" in q["question"] for q in out["questions"])


def test_only_modal_fields_collected_not_search_or_language(page):
    page.goto(SCOPE.as_uri(), wait_until="domcontentloaded")
    fields, _files, err = browser_mod._collect_step_fields(page)
    assert err is None
    labels = sorted(f["question"] for f in fields)
    assert labels == ["Mobile phone number", "Phone country code"]


def test_search_and_language_ignored_even_without_modal(page):
    page.set_content(
        '<header><input type="search" name="q"><input type="text" aria-label="Search"></header>'
        '<label for="n">Full name</label><input id="n" name="fullname">'
        '<footer><select name="locale"><option>English</option></select></footer>'
    )
    fields, _files, _err = browser_mod._collect_step_fields(page)
    assert [f["question"] for f in fields] == ["Full name"]


def test_closed_job_detected_and_nothing_clicked(page):
    page.set_content(
        '<h1>Engineer</h1><p>No longer accepting applications</p>'
        '<button class="jobs-apply-button" aria-label="Easy Apply" '
        'onclick="document.title=\'clicked\'">Easy Apply</button>'
    )
    assert browser_mod.detect_job_closed(page) is True
    out = easy_apply.run_on_page(page, {"id": 502, "url": ""}, {}, fake_profile())
    assert out["status"] == "failed"
    assert out["reason"] == "job_closed"
    assert out["screenshot"] and Path(out["screenshot"]).is_file()
    assert page.title() != "clicked"


def test_open_job_not_flagged_closed(page):
    page.set_content("<h1>Engineer</h1><p>Apply now</p>")
    assert browser_mod.detect_job_closed(page) is False


# ---- review round 1 ----

def _labels(page):
    fields, _f, err = browser_mod._collect_step_fields(page)
    return [f["question"] for f in fields], err


def test_modal_keeps_language_and_research_fields(page):
    page.set_content(
        '<footer><select name="locale"><option>English</option></select></footer>'
        '<div role="dialog"><label for="a">Preferred language</label><input id="a" name="preferredLanguage">'
        '<label for="b">Research experience</label><input id="b" name="research"></div>'
    )
    labels, err = _labels(page)
    assert err is None
    assert sorted(labels) == ["Preferred language", "Research experience"]


def test_research_not_matched_by_word_boundary(page):
    page.set_content('<label for="b">Research experience</label><input id="b" name="research" aria-label="Research experience">')
    assert _labels(page)[0] == ["Research experience"]


def test_cookie_dialog_does_not_hide_real_form(page):
    page.set_content(
        '<div role="dialog" aria-label="Cookies"><p>We use cookies</p><button>Accept</button></div>'
        '<label for="n">Full name</label><input id="n" name="fullname">'
    )
    assert _labels(page)[0] == ["Full name"]


def test_dialog_inside_header_is_not_scoped(page):
    page.set_content(
        '<header><div role="dialog"><input aria-label="Search box" name="q"></div></header>'
        '<label for="n">Full name</label><input id="n" name="fullname">'
    )
    assert _labels(page)[0] == ["Full name"]


def test_empty_dialog_with_submit_never_submits(page):
    page.set_content(
        '<div role="dialog"><button aria-label="Submit application" '
        'onclick="document.title=\'clicked\'">Submit application</button></div>'
    )
    out = easy_apply.run_on_page(page, {"id": 601, "url": ""}, {}, fake_profile(), dry_run=False)
    assert out["status"] == "needs_you"
    assert out["reason"] == "no form fields found"
    assert page.title() != "clicked"



def test_page_root_with_no_fields_never_submits(page):
    # No dialog at all: page root, zero fields, a visible submit button -> never clicked.
    page.set_content(
        '<div><p>Apply now</p><button aria-label="Submit application" '
        'onclick="document.title=\'clicked\'">Submit application</button></div>'
    )
    out = easy_apply.run_on_page(page, {"id": 602, "url": ""}, {}, fake_profile(), dry_run=False)
    assert out["status"] in ("needs_you", "failed")
    assert page.title() != "clicked"


def test_ats_page_root_with_no_fields_never_submits(page):
    # Known ATS form root present but empty: page root, zero fields -> Submit never clicked.
    from outreach.apply import ats_apply

    page.set_content(
        '<form id="application_form"><p>Apply for this job</p><button id="submit_app" type="button" '
        'onclick="document.title=\'clicked\'">Submit application</button></form>'
    )
    out = ats_apply.run_on_page(page, {"id": 603, "url": "", "ats": "greenhouse"}, {}, fake_profile(), dry_run=False)
    assert out["status"] == "needs_you"
    assert out["reason"] == "no form fields found"
    assert page.title() != "clicked"

_NATIVE_DIALOG = """
<dialog id="d" open>
  <span id="cl">Country</span>
  <div id="cb" role="combobox" aria-labelledby="cl" aria-controls="lb" aria-expanded="false" tabindex="0">Pick</div>
  <ul id="lb" role="listbox"></ul>
  <script>
    const cb = document.getElementById('cb'), lb = document.getElementById('lb');
    window.clicks = 0;
    cb.addEventListener('click', () => {
      window.clicks++;
      if (lb.children.length) { lb.innerHTML = ''; cb.setAttribute('aria-expanded', 'false'); }
      else { lb.innerHTML = '<li role="option">Pakistan</li><li role="option">UAE</li>'; cb.setAttribute('aria-expanded', 'true'); }
    });
  </script>
</dialog>
"""


def test_native_dialog_combobox_stays_open_after_collection(page):
    page.set_content(_NATIVE_DIALOG)
    root = page.query_selector("dialog")
    fields, _f, err = browser_mod._collect_step_fields(root)
    assert err is None
    assert fields[0]["options"] == ["Pakistan", "UAE"]
    assert page.evaluate("document.getElementById('d').open") is True
    assert page.evaluate("document.getElementById('lb').children.length") == 0


def test_expanded_combobox_not_clicked(page):
    page.set_content(
        '<div role="dialog"><span id="cl">Country</span>'
        '<div id="cb" role="combobox" aria-labelledby="cl" aria-expanded="true" aria-controls="lb" '
        'onclick="window.clicked=true">Pick</div>'
        '<ul id="lb" role="listbox"><li role="option">Pakistan</li></ul></div>'
    )
    fields, _f, _e = browser_mod._collect_step_fields(page)
    assert fields[0]["options"] == ["Pakistan"]
    assert not page.evaluate("Boolean(window.clicked)")


def test_button_combobox_in_form_never_clicked(page):
    page.set_content(
        '<form onsubmit="window.submitted=true; return false">'
        '<button id="cb" role="combobox" aria-label="Country">Pick</button></form>'
    )
    fields, _f, _e = browser_mod._collect_step_fields(page)
    assert [f["question"] for f in fields] == ["Country"]
    assert not page.evaluate("Boolean(window.submitted)")


def test_password_checked_before_ignore_rule(page):
    page.set_content('<input type="password" aria-label="Search password" name="search_pw">')
    fields, files, err = browser_mod._collect_step_fields(page)
    assert err == "account_required"


def test_input_combobox_without_options_falls_back_to_text(page):
    page.set_content('<label for="c">City</label><input id="c" role="combobox" name="city">')
    fields, _f, _e = browser_mod._collect_step_fields(page)
    assert fields[0]["field_type"] == "text" and fields[0]["kind"] == "input"
    browser_mod._fill_field(fields[0], "Lahore")
    assert page.locator("#c").input_value() == "Lahore"


def test_name_aria_ignore_rule_uses_word_boundaries_outside_dialog(page):
    page.set_content(
        '<input aria-label="Select language" name="x1"><input name="site-search" aria-label="q">'
        '<label for="n">Full name</label><input id="n" name="fullname">'
    )
    assert _labels(page)[0] == ["Full name"]
