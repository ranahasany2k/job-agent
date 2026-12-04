"""Apply from a public LinkedIn post link, pasted post text, and/or post image(s).

Never logs in to LinkedIn, never sends cookies, and never sends emails automatically:
everything lands as a draft in the existing approval queue (where approve -> send attaches the CV).
"""
from __future__ import annotations

import argparse
import json
import re
import logging
import threading
import traceback
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from . import db, gemini, jobs, llm, research, settings

log = logging.getLogger("outreach.post_apply")

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ALLOWED_HOSTS = {"linkedin.com", "www.linkedin.com", "lnkd.in"}
_ALLOWED_LI_PREFIXES = ("/posts/", "/feed/update/", "/pulse/")
_MAX_IMAGES = 4
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_TIMEOUT_S = 15
LOGIN_WALL_ERR = "login wall: paste the post text or upload the image"

POST_EXTRACT_SCHEMA = """{
  "company": "company name or '' if not mentioned",
  "job_title": "role title or '' if not mentioned",
  "location": "city/country/region or '' if not mentioned",
  "remote": true,
  "apply_emails": ["emails explicitly written in the post or image"],
  "apply_url": "application URL if written, else null",
  "subject_hint": "exact requested email subject line if specified (e.g. 'ML Engineer - Name'), else null",
  "requirements": ["concrete skills/requirements explicitly written in the post or image"],
  "summary": "concise 1-3 sentence summary of what the post says"
}"""


def _is_linkedin_host(host: str) -> bool:
    h = (host or "").lower()
    return h == "linkedin.com" or h.endswith(".linkedin.com")


def _is_allowed_post_url(url: str) -> tuple[bool, str]:
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False, "invalid URL"
    if parsed.scheme.lower() != "https":
        return False, "unsupported URL scheme: only https LinkedIn post links are supported"
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_HOSTS:
        return False, "unsupported host: only linkedin.com, www.linkedin.com, or lnkd.in links are supported"
    if host != "lnkd.in" and not any(parsed.path.startswith(p) for p in _ALLOWED_LI_PREFIXES):
        return False, "unsupported LinkedIn path: expected /posts/, /feed/update/, /pulse/, or lnkd.in"
    if host == "lnkd.in" and not parsed.path.strip("/"):
        return False, "incomplete lnkd.in URL"
    return True, ""


_COMMENT_KEYS = ("comment", "comments", "commentCount", "interactionStatistic")


def _collect_jsonld_text(obj: object, out: list[str]) -> None:
    """Collect the post body from JSON-LD. Comment subtrees are skipped: other people's emails live there."""
    if isinstance(obj, dict):
        if str(obj.get("@type") or "").lower() == "comment":
            return
        for key in ("articleBody", "text"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                out.append(val.strip())
        for key, val in obj.items():
            if key in _COMMENT_KEYS:
                continue
            if isinstance(val, (dict, list)):
                _collect_jsonld_text(val, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_jsonld_text(item, out)


def _is_post_image_url(url: str, *, strict_tag: bool) -> bool:
    try:
        p = urlparse((url or "").strip())
    except ValueError:
        return False
    if p.scheme.lower() != "https" or (p.hostname or "").lower() != "media.licdn.com":
        return False
    low = url.lower()
    if any(bad in low for bad in ("profile-displayphoto", "profile-framedphoto", "company-logo")):
        return False
    if strict_tag:
        return any(tok in low for tok in ("feedshare", "article", "ugc-image"))
    return True


def fetch_public_post(url: str) -> dict:
    """Fetch a public LinkedIn post without cookies/auth. Returns {text, image_urls, error}."""
    ok, err = _is_allowed_post_url(url)
    if not ok:
        return {"text": "", "image_urls": [], "error": err}

    from . import fetch as _fetch
    target = url.strip()
    try:
        for _hop in range(5):  # follow redirects by hand: every hop must be public and an allowed post host
            _fetch.assert_public_url(target)
            resp = requests.get(
                target,
                headers={"User-Agent": _BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"},
                timeout=_TIMEOUT_S,
                allow_redirects=False,
            )
            loc = resp.headers.get("Location") if getattr(resp, "is_redirect", False) else None
            if not loc:
                break
            target = requests.compat.urljoin(target, loc)
            ok, err = _is_allowed_post_url(target)
            if not ok:
                return {"text": "", "image_urls": [], "error": f"redirected away from LinkedIn: {err}"}
        else:
            return {"text": "", "image_urls": [], "error": "too many redirects"}
    except _fetch.FetchError as e:
        return {"text": "", "image_urls": [], "error": str(e)}
    except requests.RequestException as e:
        return {"text": "", "image_urls": [], "error": f"could not fetch post: {e}"}

    final_url = (getattr(resp, "url", None) or url).strip()
    final_parsed = urlparse(final_url)
    if not _is_linkedin_host(final_parsed.hostname or ""):
        return {"text": "", "image_urls": [], "error": "redirected outside linkedin.com"}

    final_low = final_url.lower()
    if resp.status_code in (999, 401, 403) or "authwall" in final_low or "/login" in final_parsed.path.lower() or "uas/login" in final_low:
        return {"text": "", "image_urls": [], "error": LOGIN_WALL_ERR}

    soup = BeautifulSoup(resp.text or "", "lxml")

    commentary_parts: list[str] = []
    # Only the author's commentary. `.attributed-text-segment-list__content` is also used by comments,
    # so it counts only when it sits inside the main activity card (never a comment container).
    main_cards = soup.select('[data-test-id="main-feed-activity-card"], .main-feed-activity-card') or [soup]
    for card in main_cards:
        for el in card.select('[data-test-id="main-feed-activity-card__commentary"], .attributed-text-segment-list__content'):
            if el.find_parent(class_=re.compile(r"comment", re.I)) is not None:
                continue
            if el.find_parent(attrs={"data-test-id": re.compile(r"comment", re.I)}) is not None:
                continue
            txt = " ".join(el.get_text(" ", strip=True).split())
            if txt and txt not in commentary_parts:
                commentary_parts.append(txt)

    ld_parts: list[str] = []
    for script in soup.select('script[type="application/ld+json"]'):
        raw_json = (script.string or script.get_text() or "").strip()
        if not raw_json:
            continue
        try:
            _collect_jsonld_text(json.loads(raw_json), ld_parts)
        except ValueError:
            continue

    meta_parts: list[str] = []
    for prop in ("og:title", "og:description"):
        tag = soup.find("meta", attrs={"property": prop})
        content = (tag.get("content") or "").strip() if tag else ""
        if content and content not in meta_parts:
            meta_parts.append(content)

    # Detect authwall HTML returned with HTTP 200
    title_txt = (soup.title.get_text(" ", strip=True) if soup.title else "").lower()
    has_login_form = bool(soup.select('form[action*="login"], input[name="session_key"], .authwall-sign-in-form'))
    is_auth_title = any(tok in title_txt for tok in ("sign in", "log in", "join linkedin", "authwall"))
    if not commentary_parts and not ld_parts and (has_login_form or is_auth_title):
        return {"text": "", "image_urls": [], "error": LOGIN_WALL_ERR}

    text_parts: list[str] = []
    for chunk in [*meta_parts, *ld_parts, *commentary_parts]:
        norm = " ".join(chunk.split())
        if norm and norm not in text_parts:
            text_parts.append(norm)

    combined = "\n\n".join(text_parts).strip()
    if not combined:
        return {"text": "", "image_urls": [], "error": LOGIN_WALL_ERR}

    image_urls: list[str] = []
    og_img = soup.find("meta", attrs={"property": "og:image"})
    if og_img:
        src = (og_img.get("content") or "").strip()
        if _is_post_image_url(src, strict_tag=False) and src not in image_urls:
            image_urls.append(src)
    for img in soup.select("img[src]"):
        src = (img.get("src") or "").strip()
        if _is_post_image_url(src, strict_tag=True) and src not in image_urls:
            image_urls.append(src)

    return {"text": combined, "image_urls": image_urls, "error": None}


def download_images(urls: Iterable[str]) -> list[bytes]:
    """Download up to 4 images from https://media.licdn.com/... capped at 5 MB each."""
    out: list[bytes] = []
    for raw_url in urls or ():
        if len(out) >= _MAX_IMAGES:
            break
        u = (raw_url or "").strip()
        try:
            parsed = urlparse(u)
        except ValueError:
            continue
        if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "media.licdn.com":
            continue
        try:
            resp = requests.get(
                u,
                headers={"User-Agent": _BROWSER_UA},
                timeout=_TIMEOUT_S,
                stream=True,
                allow_redirects=False,
            )
        except requests.RequestException:
            continue
        if getattr(resp, "status_code", 0) != 200:
            continue
        buf = bytearray()
        oversize = False
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > _MAX_IMAGE_BYTES:
                    oversize = True
                    break
        except Exception:
            continue
        if not buf and getattr(resp, "content", None):
            raw_bytes = resp.content
            if len(raw_bytes) > _MAX_IMAGE_BYTES:
                continue
            buf.extend(raw_bytes)
        if oversize or not buf or len(buf) > _MAX_IMAGE_BYTES:
            continue
        out.append(bytes(buf))
    return out


def _normalize_emails(text: str, model_emails: Iterable[str], *, allow_unseen: bool) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    text_low = (text or "").lower()

    for hit in research._EMAIL_RE.findall(text or ""):
        e = hit.strip().lower()
        if e not in seen:
            seen.add(e)
            ordered.append(e)

    for raw in model_emails or ():
        e = str(raw or "").strip().lower()
        if not e or not research._EMAIL_RE.fullmatch(e):
            continue
        if not allow_unseen and e not in text_low:
            continue
        if e not in seen:
            seen.add(e)
            ordered.append(e)
    return ordered


def extract(text: str, images: Iterable[bytes] = ()) -> dict:
    """Extract structured job info from post text and/or images in ONE model call."""
    text_str = (text or "").strip()
    img_list = [bytes(b) for b in (images or ()) if b]
    warnings: list[str] = []
    raw: dict = {}
    used_images = False

    prompt = (
        "Extract job posting details from the LinkedIn post text and/or attached image(s).\n"
        "RULES: Extract ONLY what is explicitly written in the post or image; NEVER invent or guess "
        "company names, emails, requirements, or URLs. Set subject_hint to the EXACT email subject line "
        "if the post asks candidates to use a specific subject (e.g. 'use subject: ML Engineer - Name'), "
        "otherwise null.\n\n"
        f"POST TEXT:\n{text_str[:8000] if text_str else '(none — read from image)'}"
    )

    has_gemini_key = bool((getattr(settings, "GEMINI_API_KEY", "") or "").strip())
    if img_list or has_gemini_key:
        try:
            raw = gemini.extract_json(prompt, POST_EXTRACT_SCHEMA, images=img_list)
            used_images = bool(img_list)
        except gemini.GeminiUnavailable:
            if img_list:
                warnings.append("image skipped: add GEMINI_API_KEY")
            if text_str:
                try:
                    raw = llm.complete_json(prompt, POST_EXTRACT_SCHEMA)
                except llm.LLMError as e:
                    warnings.append(f"text extraction failed ({e}); used regex only")
        except gemini.GeminiError as e:
            warnings.append(f"Gemini extraction failed ({e})")
            if text_str:
                try:
                    raw = llm.complete_json(prompt, POST_EXTRACT_SCHEMA)
                except llm.LLMError:
                    pass
    elif text_str:
        try:
            raw = llm.complete_json(prompt, POST_EXTRACT_SCHEMA)
        except llm.LLMError as e:
            warnings.append(f"text extraction failed ({e}); used regex only")

    if not isinstance(raw, dict):
        raw = {}

    remote_val = raw.get("remote")
    if not isinstance(remote_val, bool):
        remote_val = None

    reqs = [str(r).strip() for r in (raw.get("requirements") or []) if str(r).strip()]
    apply_url = raw.get("apply_url")
    apply_url = str(apply_url).strip() if isinstance(apply_url, str) and apply_url.strip() else None
    subject_hint = raw.get("subject_hint")
    subject_hint = str(subject_hint).strip() if isinstance(subject_hint, str) and subject_hint.strip() else None

    return {
        "company": str(raw.get("company") or "").strip(),
        "job_title": str(raw.get("job_title") or "").strip(),
        "location": str(raw.get("location") or "").strip(),
        "remote": remote_val,
        "apply_emails": _normalize_emails(text_str, raw.get("apply_emails") or [], allow_unseen=used_images),
        "apply_url": apply_url,
        "subject_hint": subject_hint,
        "requirements": reqs,
        "summary": str(raw.get("summary") or "").strip(),
        "warnings": warnings,
    }


def _build_jd(extracted: dict, combined_text: str) -> str:
    parts: list[str] = []
    if extracted.get("summary"):
        parts.append(f"Summary: {extracted['summary']}")
    if extracted.get("location"):
        parts.append(f"Location: {extracted['location']}")
    if extracted.get("remote") is not None:
        parts.append(f"Remote: {'Yes' if extracted['remote'] else 'No'}")
    reqs = extracted.get("requirements") or []
    if reqs:
        parts.append("Requirements:\n" + "\n".join(f"- {r}" for r in reqs))
    if combined_text:
        parts.append("Post text:\n" + combined_text[:6000])
    return "\n\n".join(parts).strip() or "Role extracted from LinkedIn post image."


def apply_from_post(
    url: str = "",
    text: str = "",
    images: Iterable[bytes] = (),
    *,
    job_id: int | None = None,
) -> dict:
    """Fetch (optional) + extract + create/update job + single-round pitch draft in approval queue."""
    url = (url or "").strip()
    pasted_text = (text or "").strip()
    all_images = list(images or ())[:_MAX_IMAGES]
    warnings: list[str] = []
    fetched_text = ""

    if url:
        fetched = fetch_public_post(url)
        if fetched.get("error"):
            if not pasted_text and not all_images:
                err_msg = fetched["error"]
                if job_id is not None:
                    jobs._set(job_id, "error", err_msg)
                return {
                    "job_id": job_id,
                    "draft_status": "error",
                    "recipient": None,
                    "warnings": [err_msg],
                    "extracted": {},
                    "error": err_msg,
                }
            warnings.append(fetched["error"])
        else:
            fetched_text = (fetched.get("text") or "").strip()
            if fetched.get("image_urls") and len(all_images) < _MAX_IMAGES:
                needed = _MAX_IMAGES - len(all_images)
                all_images.extend(download_images(fetched["image_urls"])[:needed])

    text_chunks: list[str] = []
    for chunk in (fetched_text, pasted_text):
        if chunk and chunk not in text_chunks:
            text_chunks.append(chunk)
    combined_text = "\n\n".join(text_chunks).strip()

    if not combined_text and not all_images:
        err_msg = "provide a LinkedIn post URL, text, or image"
        if job_id is not None:
            jobs._set(job_id, "error", err_msg)
        return {
            "job_id": job_id,
            "draft_status": "error",
            "recipient": None,
            "warnings": warnings or [err_msg],
            "extracted": {},
            "error": err_msg,
        }

    extracted = extract(combined_text, all_images)
    warnings.extend(extracted.get("warnings") or [])

    company = extracted.get("company") or ""
    if not company or company.strip().lower() in ("unknown", "n/a", "confidential"):
        import hashlib
        tag = hashlib.sha1((url or combined_text[:500]).encode("utf-8")).hexdigest()[:6]
        company = f"Unknown company (post {tag})"
    job_title = extracted.get("job_title") or "Role from post"
    emails = extracted.get("apply_emails") or []
    first_email = emails[0] if emails else ""
    jd_text = _build_jd(extracted, combined_text)

    if job_id is None:
        job_id = jobs.create_job(url, company, job_title, jd_text, "", first_email)
    else:
        jobs.update_job_meta(job_id, company, job_title, jd_text, first_email)

    jobs.process_job(job_id, rounds=1)

    subject_hint = (extracted.get("subject_hint") or "").strip()
    draft_status = "drafted" if first_email else "needs_contact"
    with db.connect() as c:
        row = c.execute("SELECT company_id FROM job_posts WHERE id=?", (job_id,)).fetchone()
        cid = row["company_id"] if row else None
        if cid is not None:
            if subject_hint:
                c.execute(
                    "UPDATE drafts SET subject=?, updated_at=? WHERE company_id=? AND status='draft'",
                    (subject_hint, db.now(), cid),
                )
            comp = c.execute("SELECT status FROM companies WHERE id=?", (cid,)).fetchone()
            if comp and comp["status"]:
                draft_status = comp["status"]

    if not first_email:
        msg = "no apply email found — add it in the draft"
        if extracted.get("apply_url"):
            msg += f" (apply URL: {extracted['apply_url']})"
        warnings.append(msg)

    return {
        "job_id": job_id,
        "draft_status": draft_status,
        "recipient": first_email or None,
        "warnings": warnings,
        "extracted": extracted,
    }


def _run_from_post(job_id: int, url: str = "", text: str = "", images: Iterable[bytes] = ()) -> None:
    try:
        apply_from_post(url=url, text=text, images=images, job_id=job_id)
    except Exception as e:
        log.error("post_apply job %s failed: %s\n%s", job_id, e, traceback.format_exc())
        jobs._set(job_id, "error", f"{type(e).__name__}: {e}"[:300])


def start_from_post(job_id: int, url: str = "", text: str = "", images: Iterable[bytes] = ()) -> None:
    """Run post extraction and single-round drafting in a background daemon thread."""
    threading.Thread(
        target=_run_from_post,
        args=(job_id, url, text, list(images or ())),
        daemon=True,
    ).start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a CV-attached email draft from a LinkedIn post.")
    parser.add_argument("url", nargs="?", default="", help="Public LinkedIn post URL")
    parser.add_argument("--text-file", default="", help="Path to a text file with pasted post text")
    parser.add_argument("--image", nargs="+", action="extend", default=[], help="Path(s) to post screenshot image(s)")
    args = parser.parse_args(argv)

    text = Path(args.text_file).read_text(encoding="utf-8") if args.text_file else ""
    images = [Path(p).read_bytes() for p in (args.image or [])[:_MAX_IMAGES]]
    result = apply_from_post(url=args.url, text=text, images=images)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
