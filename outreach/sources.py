"""Multi-source startup discovery. Each source is isolated: one failing source never stops the others.

Sources (all public, low-volume, no login, no bot-wall bypassing):
  yc          - yc-oss open dataset of the YC directory, newest launches first
  hn_launch   - Hacker News "Launch HN" posts (YC companies launching) via the official Algolia HN API
  hn_show     - Hacker News "Show HN" posts with traction, product sites only (no GitHub repos)
  producthunt - Product Hunt public Atom feed (website resolved by verified domain probe)
  techcrunch  - TechCrunch startups/venture RSS funding headlines (website resolved by verified domain probe)
BetaList has no reachable public feed (checked 2026-11) and Crunchbase needs a paid API key, so neither is used.
"""
from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

import feedparser

from . import fetch
from .db import slugify

log = logging.getLogger("outreach.sources")

# ---------------------------------------------------------------- relevance scoring
# Word-boundary matching (the legacy code used substring checks, so "ai" matched "maintain", "ml" matched "html").
_W = lambda *words: re.compile(r"\b(" + "|".join(words) + r")\b", re.I)  # noqa: E731
AI_RE = _W("ai", "a\\.i\\.", "artificial intelligence", "machine learning", "ml", "llms?", "large language models?",
           "genai", "generative", "agents?", "agentic", "copilot", "rag", "computer vision", "vision", "multimodal",
           "neural", "nlp", "speech", "voice", "transcription", "ocr", "inference", "fine-?tun\\w*", "embeddings?")
DOMAIN_TERMS = {
    "kyc_identity": (_W("kyc", "identity", "verification", "verify", "fraud", "compliance", "aml", "onboarding",
                        "underwriting", "lending", "insurance", "claims", "eligibility", "regtech", "govtech", "legal"), 12),
    "documents_vision": (_W("documents?", "ocr", "paperwork", "forms?", "invoices?", "pdfs?", "vision", "camera",
                            "images?", "video", "inspection", "detection", "multimodal"), 9),
    "infra_mlops": (_W("inference", "latency", "gpu", "serving", "deploy\\w*", "mlops", "infrastructure", "edge",
                       "quantiz\\w*", "evals?", "observability", "pipelines?", "data platform"), 7),
}


def _focus_re():
    """Regex of profile.yaml `company_keywords`, or None to use the built-in AI/ML terms."""
    try:
        from .profile import load_profile
        words = load_profile().company_keywords
    except Exception:
        return None
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b", re.I) if words else None


def fit_score(text: str, team_size: int | None = None, launched_days_ago: float | None = None) -> int:
    text = text or ""
    score = 20
    custom = _focus_re()
    if custom is not None:  # user's own field (profile.yaml company_keywords)
        hits = len(set(m.lower() for m in custom.findall(text)))
        score += (30 if hits else 0) + min(3, hits) * 9
    else:
        if AI_RE.search(text):
            score += 30
        for rx, w in DOMAIN_TERMS.values():
            score += min(3, len(set(m.lower() for m in rx.findall(text)))) * w
    if team_size and 1 <= team_size <= 15:
        score += 10
    if launched_days_ago is not None:
        score += 10 if launched_days_ago <= 30 else 5 if launched_days_ago <= 90 else 0
    return max(0, min(100, score))


def _clean(s: str | None, n: int = 600) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()[:n]


def _lead(source: str, name: str, **kw) -> dict:
    d = {"source": source, "name": name.strip()[:120], "tags": [], **kw}
    text = " ".join(str(d.get(k) or "") for k in ("name", "one_liner", "description")) + " " + " ".join(d["tags"])
    d.setdefault("fit_score", fit_score(text, d.get("team_size"), d.pop("_age_days", None)))
    return d


# ---------------------------------------------------------------- domain probe (for feeds without a website)
_PROBE_TLDS = (".com", ".ai", ".io", ".app")
# slugs of companies already stored (filled by the pipeline) -> skip re-probing them every run
KNOWN_SLUGS: set[str] = set()


def resolve_website(name: str, max_probes: int = 3) -> str | None:
    """Try <slug>.<tld> and accept only when the page <title> contains the product name (verified match)."""
    base = slugify(name).replace("-", "")
    if not base or len(base) < 3 or slugify(name) in KNOWN_SLUGS:
        return None
    want = re.sub(r"[^a-z0-9]", "", name.lower())
    for tld in _PROBE_TLDS[:max_probes]:
        url = f"https://{base}{tld}"
        try:
            r = fetch.get(url, retries=0, timeout=8)
        except fetch.FetchError:
            continue
        if r.status_code != 200:
            continue
        m = re.search(r"<title[^>]*>(.*?)</title>", r.text[:50000], re.I | re.S)
        title = re.sub(r"[^a-z0-9]", "", (m.group(1) if m else "").lower())
        if want and want in title:
            return r.url
    return None


# ---------------------------------------------------------------- sources
def source_yc(max_age_days: int = 120, limit: int = 400) -> list[dict]:
    data = fetch.get_json("https://yc-oss.github.io/api/companies/all.json", check_robots=False, timeout=60, max_bytes=80_000_000)
    now = time.time()
    cutoff = now - max_age_days * 86400
    fresh = [c for c in data if (c.get("launched_at") or 0) >= cutoff and c.get("status", "Active") == "Active"]
    fresh.sort(key=lambda c: c.get("launched_at") or 0, reverse=True)
    out = []
    for c in fresh[:limit]:
        age = (now - c["launched_at"]) / 86400
        out.append(_lead(
            "yc", c.get("name") or c.get("slug"),
            website=c.get("website") or None,
            one_liner=c.get("one_liner") or "",
            description=_clean(c.get("long_description"), 1200),
            tags=list(c.get("tags") or []) + list(c.get("industries") or []),
            batch=c.get("batch"),
            team_size=c.get("team_size"),
            launched_at=datetime.fromtimestamp(c["launched_at"], timezone.utc).date().isoformat(),
            source_url=c.get("url") or f"https://www.ycombinator.com/companies/{c.get('slug')}",
            _age_days=age,
        ))
    return out


_LAUNCH_RE = re.compile(r"^Launch HN:\s*(?P<name>[^(–—\-]+?)\s*(?:\((?P<batch>YC [A-Z]\d{2})\))?\s*[–—\-:]\s*(?P<desc>.+)$")
_SHOW_RE = re.compile(r"^Show HN:\s*(?P<name>[^–—\-:]+?)\s*[–—\-:]\s*(?P<desc>.+)$")
_SKIP_HOSTS = re.compile(r"(github\.com|gitlab\.com|huggingface\.co|arxiv\.org|youtube\.com|youtu\.be|medium\.com|"
                         r"substack\.com|news\.ycombinator\.com|twitter\.com|x\.com|reddit\.com|apps\.apple\.com|"
                         r"play\.google\.com|chromewebstore|notion\.site|docs\.google\.com|gist\.)", re.I)


def _first_product_url(story_text: str | None) -> str | None:
    for u in re.findall(r'href="(https?://[^"]+)"', html.unescape(story_text or "")):
        if not _SKIP_HOSTS.search(u):
            return u
    return None


def source_hn_launch(days: int = 60, limit: int = 60) -> list[dict]:
    since = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
    url = ("https://hn.algolia.com/api/v1/search_by_date?query=%22Launch%20HN%22&tags=story"
           f"&numericFilters=created_at_i>{since}&hitsPerPage={limit}")
    hits = fetch.get_json(url, check_robots=False)["hits"]
    out = []
    for h in hits:
        m = _LAUNCH_RE.match(h.get("title") or "")
        if not m:
            continue
        site = h.get("url")
        if not site or _SKIP_HOSTS.search(site):
            site = _first_product_url(h.get("story_text"))
        age = (time.time() - h["created_at_i"]) / 86400
        out.append(_lead(
            "hn_launch", m["name"], website=site, one_liner=m["desc"].strip(),
            description=_clean(h.get("story_text"), 1500), batch=(m["batch"] or None),
            source_url=f"https://news.ycombinator.com/item?id={h['objectID']}",
            launched_at=h["created_at"][:10], _age_days=age,
        ))
    return out


def source_hn_show(days: int = 14, min_points: int = 15, limit: int = 100) -> list[dict]:
    since = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
    url = ("https://hn.algolia.com/api/v1/search_by_date?tags=show_hn"
           f"&numericFilters=created_at_i>{since},points>={min_points}&hitsPerPage={limit}")
    hits = fetch.get_json(url, check_robots=False)["hits"]
    out = []
    for h in hits:
        m = _SHOW_RE.match(h.get("title") or "")
        site = h.get("url")
        if not m or not site or _SKIP_HOSTS.search(site):
            continue
        age = (time.time() - h["created_at_i"]) / 86400
        out.append(_lead(
            "hn_show", m["name"], website=site, one_liner=m["desc"].strip(),
            description=_clean(h.get("story_text"), 1200),
            source_url=f"https://news.ycombinator.com/item?id={h['objectID']}",
            launched_at=h["created_at"][:10], _age_days=age,
        ))
    return out


def _feed(url: str):
    r = fetch.get(url, accept="application/atom+xml, application/rss+xml, application/xml;q=0.9, */*;q=0.5")
    if r.status_code != 200:
        raise fetch.FetchError(f"HTTP {r.status_code} for {url}")
    return feedparser.parse(r.content)


def source_producthunt(limit: int = 40, resolve: bool = True) -> list[dict]:
    f = _feed("https://www.producthunt.com/feed")
    out = []
    for e in f.entries[:limit]:
        name = (e.get("title") or "").strip()
        if not name:
            continue
        tagline = _clean(e.get("summary"), 300).replace("Discussion | Link", "").strip()
        lead = _lead("producthunt", name, one_liner=tagline, source_url=e.get("link"),
                     launched_at=(e.get("published") or "")[:10], _age_days=1)
        # Only probe for a website if the product looks relevant (keeps request volume low).
        if resolve and lead["fit_score"] >= 55:
            lead["website"] = resolve_website(name)
        out.append(lead)
    return out


_FUNDING_RE = re.compile(r"^(?P<name>[A-Z][\w.&' -]{1,40}?)(?:,\s[^,]+,)?\s+(?:raises|lands|secures|nabs|snags|bags|closes|gets)\s", re.I)


def source_techcrunch(limit: int = 40, resolve: bool = True) -> list[dict]:
    out = []
    seen = set()
    for url in ("https://techcrunch.com/category/startups/feed/", "https://techcrunch.com/category/venture/feed/"):
        f = _feed(url)
        for e in f.entries[:limit]:
            m = _FUNDING_RE.match(e.get("title") or "")
            if not m:
                continue
            name = m["name"].strip()
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            lead = _lead("techcrunch", name, one_liner=_clean(e.get("title"), 200),
                         description=_clean(e.get("summary"), 800), source_url=e.get("link"),
                         launched_at=(e.get("published") or "")[:16], _age_days=3)
            if resolve and lead["fit_score"] >= 55:
                lead["website"] = resolve_website(name)
            out.append(lead)
    return out


SOURCES: dict[str, Callable[[], list[dict]]] = {
    "yc": source_yc,
    "hn_launch": source_hn_launch,
    "hn_show": source_hn_show,
    "producthunt": source_producthunt,
    "techcrunch": source_techcrunch,
}


def collect(names: Iterable[str] | None = None) -> tuple[list[dict], dict]:
    """Run each selected source independently. Returns (leads, per-source stats)."""
    leads: list[dict] = []
    stats: dict[str, dict] = {}
    for name in names or SOURCES:
        fn = SOURCES.get(name)
        if fn is None:
            stats[name] = {"ok": False, "error": "unknown source"}
            continue
        t0 = time.time()
        try:
            got = fn()
            leads.extend(got)
            stats[name] = {"ok": True, "count": len(got), "seconds": round(time.time() - t0, 1)}
            log.info("source %s: %d leads", name, len(got))
        except Exception as e:  # isolate every source
            stats[name] = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
            log.warning("source %s failed: %s", name, e)
    return leads, stats
