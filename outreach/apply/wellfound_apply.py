"""Wellfound modal apply Playwright engine."""
from __future__ import annotations

from . import browser

_APPLY_SELECTORS = (
    "[data-test='apply-button']",
    "button:has-text('Apply')",
    "button[class*='apply']",
)
_MODAL_SELECTORS = (
    "[data-test='apply-modal']",
    "div[role='dialog']",
    "div[class*='applyModal' i]",
)
_NEXT_SELECTORS = (
    "button:has-text('Next')",
    "button:has-text('Continue')",
    "button:has-text('Review')",
)
_SUBMIT_SELECTORS = (
    "button:has-text('Submit application')",
    "button:has-text('Submit')",
    "button[type='submit']:has-text('Apply')",
)
_CONFIRM_PHRASES = (
    "application submitted",
    "your application was sent",
    "thank you for applying",
    "application received",
    "application complete",
    "you've applied",
)


def run_on_page(page, job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    """Execute the Wellfound modal apply loop on an already-open page."""
    return browser.run_apply_flow(
        page,
        job,
        app,
        profile,
        dry_run,
        apply_selectors=_APPLY_SELECTORS,
        modal_selectors=_MODAL_SELECTORS,
        next_selectors=_NEXT_SELECTORS,
        submit_selectors=_SUBMIT_SELECTORS,
        confirm_phrases=_CONFIRM_PHRASES,
    )


def apply(page, job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    """Navigate to job['url'] and run Wellfound modal apply. Never raises."""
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
