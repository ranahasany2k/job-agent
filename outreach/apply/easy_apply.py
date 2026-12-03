"""LinkedIn Easy Apply Playwright engine."""
from __future__ import annotations

from . import browser

_DISMISS_SELECTORS = (
    "button[aria-label='Dismiss']",
    "button[aria-label='Close']",
    "button[data-test-modal-close-btn]",
    "button.artdeco-modal__dismiss",
)
_APPLY_SELECTORS = (
    "button.jobs-apply-button[aria-label*='Easy Apply' i]",
    "button[aria-label*='Easy Apply' i]",
    "button:has-text('Easy Apply')",
)
_MODAL_SELECTORS = (
    "div.jobs-easy-apply-content",
    "div[data-test-modal][role='dialog']",
    "div[role='dialog']",
)
_NEXT_SELECTORS = (
    "button[aria-label='Review your application']",
    "button[aria-label='Continue to next step']",
    "button:has-text('Review')",
    "button:has-text('Next')",
)
_SUBMIT_SELECTORS = (
    "button[aria-label='Submit application']",
    "button:has-text('Submit application')",
    "button[type='submit']:has-text('Submit')",
)
_CONFIRM_PHRASES = (
    "application submitted",
    "your application was sent",
)


def _dismiss_overlays(page) -> None:
    for sel in _DISMISS_SELECTORS:
        try:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                btn.click()
                page.wait_for_timeout(200)
                break
        except Exception:
            pass


def run_on_page(page, job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    """Execute the Easy Apply step loop on an already-open page."""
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
        dismiss_fn=_dismiss_overlays,
    )


def apply(page, job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    """Navigate to job['url'] and run LinkedIn Easy Apply. Never raises."""
    job_id = (job or {}).get("id")
    url = (job or {}).get("url") or ""
    try:
        if url:
            page.goto(url, timeout=60000, wait_until="domcontentloaded")
        return run_on_page(page, job, app, profile, dry_run=dry_run)
    except Exception as exc:
        return browser.outcome(
            "failed",
            reason=f"{type(exc).__name__}: {exc}"[:300],
            screenshot=browser.try_snap(page, job_id),
        )
