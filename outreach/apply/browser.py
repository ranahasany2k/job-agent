"""Playwright browser context, screenshots, and shared safe form-stepping helpers."""
from __future__ import annotations

import re
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urlsplit

from .. import settings
from .answers import answer_for

OUTCOME_STATUSES = ("applied", "needs_you", "failed", "login_required")
UNCONFIRMED_REASON = "submitted? check manually"

_CAPTCHA_IFRAME_TOKENS = ("captcha", "recaptcha", "hcaptcha", "turnstile", "challenge", "arkose", "funcaptcha")
_CAPTCHA_TEXT_RE = re.compile(
    r"\b(?:captcha|recaptcha|hcaptcha)\b|verify you are human|are you a human|"
    r"security challenge|complete (?:the|this) challenge",
    re.I,
)
_LOGIN_PATH_RE = re.compile(r"/(?:login|signin|uas/login|authwall)(?:/|$)", re.I)
_SIGNUP_PATH_RE = re.compile(r"/(?:signup|register|join)(?:/|$)", re.I)
_ACCOUNT_TEXT_RE = re.compile(
    r"\b(?:create (?:an? |your )?account|sign up to apply|register to apply)\b",
    re.I,
)
_LOGIN_TEXT_RE = re.compile(
    r"\b(?:sign in to apply|log in to apply|sign in to linkedin|log in to wellfound|"
    r"sign in to continue|log in to continue)\b",
    re.I,
)
_SIGNIN_MODAL_TEXT_RE = re.compile(
    r"\b(?:sign in|log in|join now|continue with google)\b",
    re.I,
)
_DIALOG_SELECTORS = (
    "dialog[open]",
    "[role='dialog']",
    "[aria-modal='true']",
    ".artdeco-modal",
    "[data-test-modal]",
)
_CV_FILE_RE = re.compile(r"(?<![a-z])(?:r[eé]sum[eé]|cv|curriculum)(?![a-z])", re.I)
_ALREADY_APPLIED_MULTI_PHRASES = (
    "application submitted",
    "your application was sent",
    "you've applied",
    "thank you for applying",
    "already applied",
    "application received",
    "application complete",
)
_ALREADY_APPLIED_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:status:\s*)?applied(?:[ \t]+(?:on|to|for|today|yesterday|\d+\s+(?:day|hour|week|month)s?\s+ago)\b.*)?[ \t]*$"
)
_FOLLOW_COMPANY_RE = re.compile(r"follow[-_ ]?company", re.I)
_JOB_CLOSED_PHRASES = (
    "no longer accepting applications",
    "not currently accepting applications",
    "this job is no longer available",
    "job has expired",
    "position has been filled",
)
_IGNORED_FIELD_JS = """(el, scoped) => {
    const type = (el.getAttribute('type') || '').toLowerCase();
    const role = (el.getAttribute('role') || '').toLowerCase();
    if (type === 'search' || role === 'searchbox' || role === 'search') return true;
    if (scoped) return false;
    const meta = (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('name') || '');
    if (/\\b(?:search|language|locale)\\b/i.test(meta)) return true;
    if (el.closest('[role="search"]')) return true;
    if (el.closest('header, nav, footer, [role="banner"], [role="navigation"], [role="contentinfo"]')) return true;
    return false;
}"""
_FIND_LISTBOX_JS = """el => {
    const root = el.getRootNode();
    const byId = id => (id && root.getElementById ? root.getElementById(id) : null);
    const ids = ((el.getAttribute('aria-controls') || '') + ' ' + (el.getAttribute('aria-owns') || '')).split(/\\s+/);
    for (const id of ids) {
        const n = byId(id);
        if (n) return n.getAttribute('role') === 'listbox' ? n : (n.querySelector('[role="listbox"]') || n);
    }
    const scope = el.closest('.field, .form-group, fieldset, div') || el.parentElement;
    return scope ? scope.querySelector('[role="listbox"]') : null;
}"""

_EXTRACT_LABEL_JS = """el => {
    const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
    if (el.labels && el.labels.length) {
        const txt = Array.from(el.labels).map(l => clean(l.innerText)).filter(Boolean).join(' ');
        if (txt) return txt;
    }
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
        const txt = labelledBy.split(/\\s+/).map(id => {
            const node = document.getElementById(id);
            return node ? clean(node.innerText) : '';
        }).filter(Boolean).join(' ');
        if (txt) return txt;
    }
    const aria = clean(el.getAttribute('aria-label'));
    if (aria) return aria;
    const container = el.closest(
        '.fb-dash-form-element, .jobs-easy-apply-form-element, .field, .form-group, fieldset, div'
    );
    if (container) {
        const lbl = container.querySelector(
            'legend, label, .fb-dash-form-element__label, [data-test-form-element-label], p, h3, h4'
        );
        if (lbl && !lbl.contains(el)) {
            const txt = clean(lbl.innerText);
            if (txt) return txt;
        }
    }
    return clean(el.getAttribute('placeholder') || el.getAttribute('name') || el.getAttribute('id') || '');
}"""

_EXTRACT_RADIO_GROUP_LABEL_JS = """el => {
    const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
    const fs = el.closest('fieldset, [role="radiogroup"], .fb-dash-form-element, .field, .form-group, div');
    if (fs) {
        const rgAria = clean(fs.getAttribute('aria-label'));
        if (rgAria) return rgAria;
        const lbl = fs.querySelector('legend, .fb-dash-form-element__label, [data-test-form-element-label], p, h3, h4');
        if (lbl) {
            const txt = clean(lbl.innerText);
            if (txt) return txt;
        }
    }
    return clean(el.getAttribute('name') || '');
}"""

_EXTRACT_FILE_META_JS = """el => {
    const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
    const isVis = node => {
        if (!node) return false;
        const st = getComputedStyle(node);
        return st.display !== 'none' && st.visibility !== 'hidden' && node.getClientRects().length > 0;
    };
    const lblList = el.labels ? Array.from(el.labels) : [];
    const lblVis = lblList.some(l => isVis(l));
    const parent = el.parentElement;
    const parentVis = Boolean(parent && parent.querySelectorAll('input, select, textarea').length <= 1 && isVis(parent));
    const visCtx = isVis(el) || lblVis || parentVis;

    let rawLabel = '';
    if (lblList.length) {
        rawLabel = lblList.map(l => clean(l.innerText)).filter(Boolean).join(' ');
    }
    if (!rawLabel) {
        const labelledBy = el.getAttribute('aria-labelledby');
        if (labelledBy) {
            rawLabel = labelledBy.split(/\\s+/).map(id => {
                const node = document.getElementById(id);
                return node ? clean(node.innerText) : '';
            }).filter(Boolean).join(' ');
        }
    }
    const aria = clean(el.getAttribute('aria-label'));
    if (!rawLabel && aria) rawLabel = aria;
    const container = el.closest(
        '.fb-dash-form-element, .jobs-easy-apply-form-element, .field, .form-group, fieldset, div'
    );
    let nearby = '';
    if (container) {
        if (container.querySelectorAll('input, select, textarea').length <= 1) {
            nearby = clean(container.innerText);
        }
        if (!rawLabel) {
            const lbl = container.querySelector(
                'legend, label, .fb-dash-form-element__label, [data-test-form-element-label], p, h3, h4'
            );
            if (lbl && !lbl.contains(el)) {
                rawLabel = clean(lbl.innerText);
            }
        }
    }
    if (!rawLabel) {
        rawLabel = clean(el.getAttribute('placeholder') || el.getAttribute('name') || el.getAttribute('id') || '');
    }
    return {
        rawLabel,
        nearby,
        name: clean(el.getAttribute('name')),
        id: clean(el.getAttribute('id')),
        aria,
        visCtx,
        already: Boolean(el.files && el.files.length > 0),
        requiredAttr: el.hasAttribute('required') || (el.getAttribute('aria-required') || '').toLowerCase() === 'true',
    };
}"""


def outcome(
    status: str,
    reason: str = "",
    questions: list[dict] | None = None,
    screenshot: str | None = None,
) -> dict:
    """Build a normalized engine outcome dictionary."""
    return {
        "status": status,
        "reason": reason or "",
        "questions": list(questions or []),
        "screenshot": screenshot,
    }


def snap(page, job_id) -> str:
    """Save a screenshot under DATA_DIR/screenshots and return its path."""
    out_dir = Path(settings.DATA_DIR) / "screenshots"
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%f")
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(job_id if job_id is not None else "unknown"))
    path = out_dir / f"{safe_id}_{ts}.png"
    page.screenshot(path=str(path))
    return str(path)


def try_snap(page, job_id) -> str | None:
    """Best-effort screenshot that never raises."""
    try:
        return snap(page, job_id)
    except Exception:
        return None


@contextmanager
def open_context(site: str, headless: bool = False) -> Iterator[tuple]:
    """Open a Playwright Chromium context/page, loading SESSIONS_DIR/<site>.json except for 'generic'."""
    from playwright.sync_api import sync_playwright

    ctx_kwargs: dict = {"viewport": {"width": 1280, "height": 900}}
    if site and site != "generic":
        state_path = Path(settings.SESSIONS_DIR) / f"{site}.json"
        if state_path.is_file():
            ctx_kwargs["storage_state"] = str(state_path)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(**ctx_kwargs)
        page = context.new_page()
        try:
            yield context, page
        finally:
            try:
                context.close()
            finally:
                browser.close()


def _clean_label(raw: str) -> str:
    text = re.sub(r"\s+", " ", raw or "").strip()
    text = re.sub(r"\s*\(?\s*required\s*\)?\s*$", "", text, flags=re.I)
    text = re.sub(r"\s*\*+\s*$", "", text).strip()
    return text


def _safe_body_text(page) -> str:
    try:
        return page.inner_text("body") or ""
    except Exception:
        return ""


def _find_visible(root, selectors: tuple[str, ...] | list[str]):
    for sel in selectors:
        try:
            for el in root.query_selector_all(sel):
                if el.is_visible():
                    return el
        except Exception:
            continue
    return None


def _wait_for_any(page, selectors: tuple[str, ...] | list[str], timeout_ms: int = 5000):
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while True:
        el = _find_visible(page, selectors)
        if el is not None:
            return el
        if time.monotonic() >= deadline:
            return None
        try:
            page.wait_for_timeout(150)
        except Exception:
            return None


def detect_captcha(page) -> bool:
    """Return True if a CAPTCHA/bot challenge iframe, element, or prompt is visible."""
    try:
        for frame in page.query_selector_all("iframe"):
            meta = f"{frame.get_attribute('src') or ''} {frame.get_attribute('title') or ''}".lower()
            if any(tok in meta for tok in _CAPTCHA_IFRAME_TOKENS):
                return True
    except Exception:
        pass
    for sel in ("[id*='captcha' i]", "[class*='captcha' i]", "#challenge-running", "#challenge-form"):
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                return True
        except Exception:
            continue
    return bool(_CAPTCHA_TEXT_RE.search(_safe_body_text(page)))


def _is_email_field(el) -> bool:
    itype = (el.get_attribute("type") or "text").lower()
    if itype == "email":
        return True
    meta = " ".join(filter(None, [
        el.get_attribute("name"),
        el.get_attribute("id"),
        el.get_attribute("placeholder"),
        el.get_attribute("aria-label"),
        el.evaluate(_EXTRACT_LABEL_JS),
    ]))
    return bool(re.search(r"e-?mail", meta, re.I))


def _detect_signin_dialog(page) -> bool:
    for sel in _DIALOG_SELECTORS:
        try:
            dialogs = page.query_selector_all(sel)
        except Exception:
            continue
        for dlg in dialogs:
            try:
                if not dlg.is_visible():
                    continue
                if not _SIGNIN_MODAL_TEXT_RE.search(dlg.inner_text() or ""):
                    continue
                has_job_question = False
                for el in dlg.query_selector_all("input, select, textarea"):
                    tag = el.evaluate("e => e.tagName.toLowerCase()")
                    itype = (el.get_attribute("type") or ("text" if tag == "input" else tag)).lower()
                    if tag == "input" and itype in ("hidden", "submit", "button", "reset", "image", "search"):
                        continue
                    if tag == "input" and itype == "password":
                        if el.is_visible():
                            return True
                        continue
                    if not el.is_visible():
                        continue
                    if tag != "input" or itype in ("file", "radio", "checkbox"):
                        has_job_question = True
                        break
                    if not _is_email_field(el):
                        has_job_question = True
                        break
                if not has_job_question:
                    return True
            except Exception:
                continue
    return False


def detect_auth_wall(page, *, has_apply_or_modal: bool = False) -> str | None:
    """Detect login wall ('login_required') or account creation wall ('account_required')."""
    path = urlsplit(page.url or "").path.lower()
    if _SIGNUP_PATH_RE.search(path):
        return "account_required"
    if _LOGIN_PATH_RE.search(path):
        return "login_required"

    body = _safe_body_text(page)
    try:
        for pw in page.query_selector_all("input[type='password']"):
            if pw.is_visible():
                if _ACCOUNT_TEXT_RE.search(body) and not _LOGIN_TEXT_RE.search(body):
                    return "account_required"
                return "login_required"
    except Exception:
        pass

    if _detect_signin_dialog(page):
        return "login_required"

    if not has_apply_or_modal:
        if _ACCOUNT_TEXT_RE.search(body):
            return "account_required"
        if _LOGIN_TEXT_RE.search(body):
            return "login_required"
    return None


def detect_job_closed(page) -> bool:
    """Return True if the page text says the job is closed/expired/filled."""
    body = _norm_quotes(_safe_body_text(page)).lower()
    return any(p in body for p in _JOB_CLOSED_PHRASES)


_CHROME_ANCESTOR_JS = "e => Boolean(e.closest('header, nav, footer, [role=\"banner\"], [role=\"navigation\"], [role=\"contentinfo\"]'))"


def _effective_root(root, modal_selectors: tuple[str, ...] = ()):
    """If root is a page, scope to an open apply dialog: one matching modal_selectors, or a
    non-chrome dialog that holds form controls. Otherwise return the page unchanged."""
    if not hasattr(root, "goto"):
        return root
    if modal_selectors:
        dlg = _find_visible(root, modal_selectors)
        if dlg is not None:
            return dlg
    for sel in _DIALOG_SELECTORS:
        try:
            cands = root.query_selector_all(sel)
        except Exception:
            continue
        for dlg in cands:
            try:
                if not dlg.is_visible() or dlg.evaluate(_CHROME_ANCESTOR_JS):
                    continue
                if dlg.query_selector("input, select, textarea"):
                    return dlg
            except Exception:
                continue
    return root


def _read_listbox(el) -> list[tuple[str, object]]:
    """Read (text, handle) pairs from the combobox's listbox without any interaction."""
    try:
        lb = el.evaluate_handle(_FIND_LISTBOX_JS).as_element()
    except Exception:
        return []
    if lb is None:
        return []
    opts = []
    for o in lb.query_selector_all("[role='option']"):
        txt = re.sub(r"\s+", " ", o.text_content() or "").strip()
        if txt:
            opts.append((txt, o))
    return opts


def _may_click_combobox(el) -> bool:
    if (el.get_attribute("aria-expanded") or "").lower() == "true":
        return False
    return not el.evaluate("e => e.tagName === 'BUTTON' && Boolean(e.closest('form'))")


def _listbox_options(el, close: bool = False) -> list[tuple[str, object]]:
    """Options from the DOM; click the combobox open only if needed (and close it again if asked)."""
    opts = _read_listbox(el)
    if opts or not _may_click_combobox(el):
        return opts
    try:
        el.click()
    except Exception:
        return []
    for _ in range(3):
        opts = _read_listbox(el)
        if opts:
            break
        try:
            el.page.wait_for_timeout(150)
        except Exception:
            break
    if close:
        try:
            el.click()
        except Exception:
            pass
    return opts


def _collect_step_fields(root, modal_selectors: tuple[str, ...] = ()) -> tuple[list[dict], list[dict], str | None]:
    """Collect visible form fields and file inputs inside root; stop immediately on password inputs."""
    fields: list[dict] = []
    file_inputs: list[dict] = []
    seen_radios: set[str] = set()
    field_counts: Counter = Counter()
    file_counts: Counter = Counter()

    def _add_field(entry: dict, el_name: str, el_id: str) -> None:
        base = (entry["field_type"], entry["question"], el_name, el_id, tuple(entry["options"]))
        occ = field_counts[base]
        field_counts[base] += 1
        entry["key"] = (base, occ)
        fields.append(entry)

    root = _effective_root(root, modal_selectors)
    scoped = not hasattr(root, "goto")
    # Playwright CSS selectors pierce open shadow roots, so shadow-DOM inputs are included.
    elements = root.query_selector_all("input, select, textarea, [role='combobox']")
    for el in elements:
        tag = el.evaluate("e => e.tagName.toLowerCase()")
        itype = (el.get_attribute("type") or ("text" if tag == "input" else tag)).lower()
        is_combobox = (el.get_attribute("role") or "").lower() == "combobox" and tag != "select"
        if tag == "input" and itype == "password":
            if el.is_visible():
                return [], [], "account_required"
            continue
        if el.evaluate(_IGNORED_FIELD_JS, scoped):
            continue
        if is_combobox:
            if not el.is_visible():
                continue
            q_label = _clean_label(el.evaluate(_EXTRACT_LABEL_JS))
            opts_c = _listbox_options(el, close=True)
            if scoped and not root.is_visible():
                return [], [], "form closed unexpectedly"
            el_name_c = el.get_attribute("name") or ""
            el_id_c = el.get_attribute("id") or ""
            if tag == "input" and not opts_c:
                _add_field({
                    "question": q_label, "field_type": "text", "options": [],
                    "kind": "input", "el": el,
                }, el_name_c, el_id_c)
                continue
            _add_field({
                "question": q_label,
                "field_type": "combobox",
                "options": [t for t, _ in opts_c],
                "kind": "combobox",
                "el": el,
            }, el_name_c, el_id_c)
            continue
        if tag == "input" and itype == "file":
            meta = el.evaluate(_EXTRACT_FILE_META_JS)
            if not meta.get("visCtx"):
                continue
            f_base = ("file", meta["rawLabel"], meta["name"], meta["id"])
            occ = file_counts[f_base]
            file_counts[f_base] += 1
            file_inputs.append({"el": el, "meta": meta, "key": (f_base, occ)})
            continue
        if tag == "input" and itype in ("hidden", "submit", "button", "reset", "image", "search"):
            continue
        if not el.is_visible():
            continue

        el_id = el.get_attribute("id") or ""
        el_name = el.get_attribute("name") or ""
        if tag == "input" and itype == "checkbox" and _FOLLOW_COMPANY_RE.search(f"{el_id} {el_name}"):
            continue

        if tag == "input" and itype == "radio":
            gkey = el_name or el_id or f"_anon_{len(seen_radios)}"
            if gkey in seen_radios:
                continue
            seen_radios.add(gkey)
            group_els = [
                r for r in elements
                if (r.get_attribute("type") or "").lower() == "radio"
                and (r.get_attribute("name") or r.get_attribute("id") or "") == (el_name or el_id)
                and r.is_visible()
            ] or [el]
            q_label = _clean_label(el.evaluate(_EXTRACT_RADIO_GROUP_LABEL_JS))
            opts: list[tuple[str, object]] = []
            for r in group_els:
                opt_label = _clean_label(r.evaluate(_EXTRACT_LABEL_JS)) or (r.get_attribute("value") or "")
                opts.append((opt_label, r))
            _add_field({
                "question": q_label,
                "field_type": "radio",
                "options": [o for o, _ in opts],
                "kind": "radio",
                "items": opts,
            }, el_name, el_id)
            continue

        q_label = _clean_label(el.evaluate(_EXTRACT_LABEL_JS))
        if tag == "select":
            opts_data: list[tuple[str, str]] = []
            for opt in el.query_selector_all("option"):
                if opt.get_attribute("disabled") is not None:
                    continue
                val = (opt.get_attribute("value") or "").strip()
                txt = re.sub(r"\s+", " ", opt.inner_text() or "").strip()
                low = txt.lower()
                if not val and (not txt or low.startswith(("select", "choose", "--"))):
                    continue
                opts_data.append((txt or val, val))
            _add_field({
                "question": q_label,
                "field_type": "select",
                "options": [t for t, _ in opts_data],
                "kind": "select",
                "el": el,
                "opt_map": opts_data,
            }, el_name, el_id)
        elif tag == "input" and itype == "checkbox":
            _add_field({
                "question": q_label,
                "field_type": "checkbox",
                "options": ["Yes", "No"],
                "kind": "checkbox",
                "el": el,
            }, el_name, el_id)
        else:
            ftype = "textarea" if tag == "textarea" else ("number" if itype == "number" else "text")
            _add_field({
                "question": q_label,
                "field_type": ftype,
                "options": [],
                "kind": "input",
                "el": el,
            }, el_name, el_id)
    return fields, file_inputs, None


def _fill_field(field: dict, ans: str) -> None:
    kind = field["kind"]
    if kind == "input":
        el = field["el"]
        el.fill(ans)
        for evt in ("input", "change", "blur"):
            el.dispatch_event(evt)
    elif kind == "combobox":
        el = field["el"]
        target = ans.strip().lower()
        for text, opt in _listbox_options(el):
            if text.strip().lower() == target:
                if not opt.is_visible() and _may_click_combobox(el):
                    el.click()
                opt.click(timeout=5000)
                return
        raise ValueError(f"combobox option not found: {ans}")
    elif kind == "select":
        for opt_text, opt_val in field["opt_map"]:
            if opt_text.strip().lower() == ans.strip().lower():
                field["el"].select_option(value=opt_val)
                return
        field["el"].select_option(label=ans)
    elif kind == "radio":
        target = ans.strip().lower()
        for opt_label, radio_el in field["items"]:
            if opt_label.strip().lower() == target:
                radio_el.check()
                return
    elif kind == "checkbox":
        low = ans.strip().lower()
        el = field["el"]
        if low in ("yes", "true", "1") and not el.is_checked():
            el.check()
        elif low in ("no", "false", "0") and el.is_checked():
            el.uncheck()


def _upload_cv(file_inputs: list[dict], app: dict) -> tuple[str | None, list[dict], list, str | None]:
    """Validate CV/non-CV file inputs.

    Returns (fatal_error, unanswered_file_questions, cv_elements_to_upload, cv_path).
    Only targets file inputs matching /resume|cv|curriculum/i; required non-CV file
    inputs become unanswered 'file' questions; optional non-CV inputs are left empty.
    """
    if not file_inputs:
        return None, [], [], None

    cv_targets: list = []
    file_questions: list[dict] = []
    for item in file_inputs:
        meta = item["meta"]
        if meta.get("already"):
            continue
        raw_label = meta.get("rawLabel") or ""
        haystack = " ".join(filter(None, [
            raw_label,
            meta.get("name"),
            meta.get("id"),
            meta.get("aria"),
            # container text only when the input has no label of its own
            None if raw_label else meta.get("nearby"),
        ]))
        if _CV_FILE_RE.search(haystack):
            cv_targets.append(item["el"])
        else:
            is_req = bool(
                meta.get("requiredAttr")
                or "*" in raw_label
                or re.search(r"\brequired\b", raw_label, re.I)
            )
            if is_req:
                clean_lbl = _clean_label(raw_label) or meta.get("name") or meta.get("id") or "attachment"
                file_questions.append({
                    "question": f"File upload: {clean_lbl}",
                    "field_type": "file",
                    "options": [],
                })

    cv_path = (app or {}).get("cv_pdf") or (app or {}).get("cv_docx")
    if cv_targets and (not cv_path or not Path(str(cv_path)).is_file()):
        return "cv file missing", [], [], None

    return None, file_questions, cv_targets, str(cv_path) if cv_path else None


def _norm_quotes(text: str) -> str:
    return text.replace("’", "'").replace("‘", "'")


def _has_confirmation(page, phrases: tuple[str, ...]) -> bool:
    body = _norm_quotes(_safe_body_text(page)).lower()
    return any(p in body for p in phrases)


def _has_already_applied(page, phrases: tuple[str, ...]) -> bool:
    body = _norm_quotes(_safe_body_text(page))
    low = body.lower()
    all_phrases = {p.lower() for p in (*phrases, *_ALREADY_APPLIED_MULTI_PHRASES)}
    if any(p in low for p in all_phrases):
        return True
    return bool(_ALREADY_APPLIED_LINE_RE.search(body) or re.search(r"\byou(?:'ve| have)?\s+applied\b", body, re.I))


def _wait_confirmation(page, phrases: tuple[str, ...], timeout_s: float = 15.0) -> str:
    """Poll up to timeout_s for confirmation text or challenge/auth wall."""
    deadline = time.monotonic() + timeout_s
    while True:
        if _has_confirmation(page, phrases):
            return "applied"
        if detect_captcha(page):
            return "captcha"
        if time.monotonic() >= deadline:
            return "no confirmation"
        try:
            page.wait_for_timeout(200)
        except Exception:
            return "no confirmation"


def run_apply_flow(
    page,
    job: dict,
    app: dict,
    profile,
    dry_run: bool,
    *,
    apply_selectors: tuple[str, ...],
    modal_selectors: tuple[str, ...],
    next_selectors: tuple[str, ...],
    submit_selectors: tuple[str, ...],
    confirm_phrases: tuple[str, ...],
    dismiss_fn: Callable | None = None,
    confirm_timeout_s: float = 15.0,
) -> dict:
    """Shared step-by-step modal apply loop for browser engines. Never raises."""
    job_id = (job or {}).get("id")
    cover_letter = (app or {}).get("cover_letter") or ""
    submitted_clicked = False
    try:
        if detect_captcha(page):
            return outcome("needs_you", reason="captcha", screenshot=try_snap(page, job_id))

        modal = _find_visible(page, modal_selectors)
        if modal is None:
            if detect_job_closed(page):
                return outcome("failed", reason="job_closed", screenshot=try_snap(page, job_id))
            if dismiss_fn is not None:
                dismiss_fn(page)
            wall = detect_auth_wall(page, has_apply_or_modal=False)
            if wall == "login_required":
                return outcome("login_required", reason="login wall", screenshot=try_snap(page, job_id))
            if wall == "account_required":
                return outcome("needs_you", reason="account_required", screenshot=try_snap(page, job_id))
            if _has_already_applied(page, confirm_phrases):
                return outcome("needs_you", reason="already_applied", screenshot=try_snap(page, job_id))

            apply_btn = _wait_for_any(page, apply_selectors, timeout_ms=3000)
            wall = detect_auth_wall(page, has_apply_or_modal=bool(apply_btn))
            if wall == "login_required":
                return outcome("login_required", reason="login wall", screenshot=try_snap(page, job_id))
            if wall == "account_required":
                return outcome("needs_you", reason="account_required", screenshot=try_snap(page, job_id))
            if _has_already_applied(page, confirm_phrases):
                return outcome("needs_you", reason="already_applied", screenshot=try_snap(page, job_id))
            if apply_btn is None:
                return outcome("failed", reason="apply button not found", screenshot=try_snap(page, job_id))
            apply_btn.click()
            _wait_for_any(page, (*modal_selectors, *submit_selectors, *next_selectors), timeout_ms=3000)

        last_sig: tuple[str, ...] | None = None
        same_sig_count = 0

        fields_total = 0  # fields/files seen across all steps (fail-closed guard)
        for _step in range(20):
            if detect_captcha(page):
                return outcome("needs_you", reason="captcha", screenshot=try_snap(page, job_id))

            modal = _find_visible(page, modal_selectors)
            wall = detect_auth_wall(page, has_apply_or_modal=modal is not None)
            if wall == "login_required":
                return outcome("login_required", reason="login wall", screenshot=try_snap(page, job_id))
            if wall == "account_required":
                return outcome("needs_you", reason="account_required", screenshot=try_snap(page, job_id))
            if _has_already_applied(page, confirm_phrases):
                return outcome("needs_you", reason="already_applied", screenshot=try_snap(page, job_id))

            root = modal if modal is not None else _effective_root(page, modal_selectors)
            seen_field_keys: set[tuple] = set()
            seen_file_keys: set[tuple] = set()
            step_questions: list[str] = []

            for _pass in range(4):
                fields, file_inputs, field_wall = _collect_step_fields(root)
                if field_wall:
                    return outcome("needs_you", reason=field_wall, screenshot=try_snap(page, job_id))

                new_fields = [f for f in fields if f["key"] not in seen_field_keys]
                new_files = [fi for fi in file_inputs if fi["key"] not in seen_file_keys]

                if _pass > 0 and not new_fields and not new_files:
                    break
                if _pass == 3 and (new_fields or new_files):
                    return outcome("failed", reason="form kept changing", screenshot=try_snap(page, job_id))
                if _pass == 0 and not new_fields and not new_files:
                    # Never click Submit when no field was ever collected (wrong root, lazy render):
                    # a field-less final review step is fine only after earlier steps had fields.
                    if fields_total == 0 and _find_visible(root, submit_selectors) is not None:
                        return outcome("needs_you", reason="no form fields found", screenshot=try_snap(page, job_id))
                    break
                fields_total += len(new_fields) + len(new_files)

                cv_err, file_questions, cv_uploads, cv_path = _upload_cv(new_files, app)
                if cv_err:
                    return outcome("failed", reason=cv_err, screenshot=try_snap(page, job_id))

                answered: list[tuple[dict, str]] = []
                unanswered: list[dict] = list(file_questions)
                for f in new_fields:
                    ans = answer_for(f["question"], f["field_type"], f["options"], profile, cover_letter)
                    if ans is not None and f["field_type"] in ("radio", "select", "combobox"):
                        allowed_opts = {o.strip().lower() for o in f["options"]}
                        if ans.strip().lower() not in allowed_opts:
                            ans = None
                    if ans is None:
                        unanswered.append({
                            "question": f["question"],
                            "field_type": f["field_type"],
                            "options": f["options"],
                        })
                    else:
                        answered.append((f, ans))

                if unanswered:
                    non_file = [q for q in unanswered if q.get("field_type") != "file"]
                    if non_file:
                        return outcome("needs_you", reason="missing_answer", questions=non_file, screenshot=try_snap(page, job_id))
                    return outcome("needs_you", reason="manual apply: file upload required", questions=unanswered, screenshot=try_snap(page, job_id))

                for fi_el in cv_uploads:
                    fi_el.set_input_files(cv_path)
                for f, ans in answered:
                    _fill_field(f, ans)
                    step_questions.append(f["question"])

                for fi in new_files:
                    seen_file_keys.add(fi["key"])
                for f in new_fields:
                    seen_field_keys.add(f["key"])

                page.wait_for_timeout(50)

            submit_btn = _find_visible(root, submit_selectors)
            if submit_btn is not None:
                if dry_run:
                    return outcome("applied", reason="dry_run", screenshot=try_snap(page, job_id))
                submitted_clicked = True
                submit_btn.click()
                status_sig = _wait_confirmation(page, confirm_phrases, timeout_s=confirm_timeout_s)
                shot = try_snap(page, job_id)
                if status_sig == "applied":
                    return outcome("applied", reason="submitted", screenshot=shot)
                if status_sig == "captcha":
                    return outcome("needs_you", reason="submission state unknown: captcha", screenshot=shot)
                return outcome("needs_you", reason=UNCONFIRMED_REASON, screenshot=shot)

            next_btn = _find_visible(root, next_selectors)
            if next_btn is not None:
                sig = tuple(step_questions) + (next_btn.inner_text() or "",)
                same_sig_count = same_sig_count + 1 if sig == last_sig else 0
                last_sig = sig
                if same_sig_count >= 3:
                    return outcome("failed", reason="stuck on form step", screenshot=try_snap(page, job_id))
                next_btn.click()
                page.wait_for_timeout(200)
                continue

            if _has_already_applied(page, confirm_phrases):
                return outcome("needs_you", reason="already_applied", screenshot=try_snap(page, job_id))
            return outcome("failed", reason="no navigation or submit button found", screenshot=try_snap(page, job_id))

        return outcome("failed", reason="exceeded max form steps", screenshot=try_snap(page, job_id))
    except Exception as exc:
        if submitted_clicked:
            return outcome("needs_you", reason="submission state unknown", screenshot=try_snap(page, job_id))
        return outcome("failed", reason=f"{type(exc).__name__}: {exc}"[:300], screenshot=try_snap(page, job_id))
