"""Deterministic Greenhouse / Lever / Ashby apply engine (no LLM)."""
from __future__ import annotations

from . import browser

_CONFIRM = (
    "application submitted",
    "your application has been submitted",
    "your application was successfully submitted",
    "your application was sent",
    "thank you for applying",
    "thanks for applying",
    "application received",
)

SELECTORS: dict[str, dict] = {
    "greenhouse": {
        "apply": ("a:has-text('Apply for this job')", "button:has-text('Apply')"),
        "form": ("#application_form", "form#application-form"),
        "next": (),
        "submit": ("#submit_app", "button:has-text('Submit application')"),
        "confirm": _CONFIRM,
    },
    "lever": {
        "apply": ("a.postings-btn:has-text('Apply')", "a:has-text('Apply for this job')"),
        "form": (".application-form", "form[action*='apply']"),
        "next": (),
        "submit": ("button:has-text('Submit application')", "#btn-submit"),
        "confirm": _CONFIRM,
    },
    "ashby": {
        "apply": ("a:has-text('Apply for this Job')", "button:has-text('Apply')"),
        "form": ("form:has(input[name='_systemfield_name'])", "form:has(input[name='_systemfield_email'])"),
        "next": (),
        "submit": ("button:has-text('Submit Application')",),
        "confirm": _CONFIRM,
    },
}


def _detect_ats(page, job: dict) -> str | None:
    """Pick the ATS key whose form root is visible, preferring job['ats']."""
    hint = ((job or {}).get("ats") or "").strip().lower()
    order = ([hint] if hint in SELECTORS else []) + [k for k in SELECTORS if k != hint]
    for key in order:
        if browser._find_visible(page, SELECTORS[key]["form"]) is not None:
            return key
    return None


_HOSTS = (("greenhouse.io", "greenhouse"), ("lever.co", "lever"), ("ashbyhq.com", "ashby"))


def _known_ats(job: dict) -> str | None:
    hint = ((job or {}).get("ats") or "").strip().lower()
    if hint in SELECTORS:
        return hint
    from urllib.parse import urlsplit

    try:
        host = (urlsplit((job or {}).get("url") or "").hostname or "").lower()
    except ValueError:
        return None
    for suffix, key in _HOSTS:
        if host == suffix or host.endswith("." + suffix):
            return key
    return None


def _reveal_form(page, job: dict) -> str | None:
    """Click the ATS Apply button (never a submit) once and wait for the form root."""
    known = _known_ats(job)
    if known is None:
        return None
    btn = browser._find_visible(page, SELECTORS[known]["apply"])
    if btn is None:
        return None
    btn.click()
    browser._wait_for_any(page, SELECTORS[known]["form"], timeout_ms=10000)
    return _detect_ats(page, job)


def _blocked(page, job_id) -> dict | None:
    if browser.detect_captcha(page):
        return browser.outcome("needs_you", reason="captcha", screenshot=browser.try_snap(page, job_id))
    wall = browser.detect_auth_wall(page, has_apply_or_modal=False)
    if wall in ("login_required", "account_required"):
        return browser.outcome("needs_you", reason="account_required", screenshot=browser.try_snap(page, job_id))
    return None


def run_on_page(page, job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    """Run the deterministic flow on an already-open page. Never raises."""
    job_id = (job or {}).get("id")
    try:
        key = _detect_ats(page, job)
        if key is None:
            blocked = _blocked(page, job_id)
            if blocked:
                return blocked
            key = _reveal_form(page, job)
        if key is None:
            blocked = _blocked(page, job_id)
            if blocked:
                return blocked
            return browser.outcome("failed", reason="unsupported_form", screenshot=browser.try_snap(page, job_id))
        sel = SELECTORS[key]
        return browser.run_apply_flow(
            page,
            job,
            app,
            profile,
            dry_run,
            apply_selectors=sel["apply"],
            modal_selectors=sel["form"],
            next_selectors=sel["next"],
            submit_selectors=sel["submit"],
            confirm_phrases=sel["confirm"],
        )
    except Exception as exc:
        return browser.outcome(
            "failed",
            reason=f"{type(exc).__name__}: {exc}"[:300],
            screenshot=browser.try_snap(page, job_id),
        )


def apply(page, job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    """Navigate to job['url'] and run the ATS flow. Never raises."""
    job_id = (job or {}).get("id")
    url = (job or {}).get("url") or ""
    try:
        if url:
            page.goto(url, timeout=45000, wait_until="domcontentloaded")
        return run_on_page(page, job, app, profile, dry_run=dry_run)
    except Exception as exc:
        return browser.outcome(
            "failed",
            reason=f"{type(exc).__name__}: {exc}"[:300],
            screenshot=browser.try_snap(page, job_id),
        )
