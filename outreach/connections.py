"""Warm leads from the user's own LinkedIn Connections.csv export (no scraping, no auto-sending)."""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from . import tz_fit, db, hunter_db, linkedin_msgs, linkedin_top, profile

MAX_BODY_CHARS = 700

_COMPANY_NOISE = frozenset({
    "inc", "llc", "ltd", "limited", "pvt", "private", "plc", "gmbh",
    "co", "corp", "corporation", "company", "group", "holding", "holdings", "the",
})

_HR_RE = re.compile(
    r"\b(?:recruiter\w*|talent|acquisition|hr|human\s+resources|people\s+(?:partner|operations|ops)|hiring)\b",
    re.I,
)
_SENIOR_ROLE_RE = re.compile(
    r"\b(?:founder|co-founder|ceo|cto|cio|cdo|chief|vp|vice\s+president|head|director|"
    r"principal|lead|manager|partner|owner|president)\b",
    re.I,
)
_PEER_RE = re.compile(
    r"\b(?:engineer\w*|scientist\w*|developer\w*|ml|ai|data|research\w*)\b",
    re.I,
)

_SEN_3_RE = re.compile(
    r"\b(?:founder|co-founder|ceo|cto|cio|cdo|coo|cfo|cmo|cro|chief|vp|vice\s+president|"
    r"head|director|president|owner)\b",
    re.I,
)
_SEN_2_RE = re.compile(
    r"\b(?:manager|lead|principal|senior|sr\.?|staff|partner)\b",
    re.I,
)

_TECH_RE = re.compile(
    r"\b(?:ai|ml|nlp|llm|llms|rag|cv|mlops|devops|saas|cloud|data|analytics|"
    r"machine\s+learning|deep\s+learning|computer\s+vision|generative|"
    r"software|engineer(?:ing)?|developer|tech(?:nolog(?:y|ies))?|"
    r"labs?|robotics|research(?:er)?|scientist|systems|platform|"
    r"intelligence|automation|digital|computing|neural|python|pytorch)\b",
    re.I,
)

_TARGET_JOB_STATUSES = ("new", "matched", "awaiting_approval", "approved", "needs_you", "applied")
_SKIP_TARGET_COMPANIES = frozenset({"", "unknown", "confidential", "unknown startup"})
_LINKEDIN_SEARCH_BASE = "https://www.linkedin.com/search/results/people/"


_ML_SKILL_RE = re.compile(
    r"torch|tensorflow|keras|hugging|transformer|llm|llama|opencv|vision|clip|vit|mlops|rag|langchain|diffusion",
    re.I,
)


def _hours_line(utc: str) -> str:
    """Homes UTC+3..+6 overlap Gulf and EMEA business hours; elsewhere just state the zone."""
    if 3 <= tz_fit.home_utc_offset() <= 6:
        return f"My {utc} hours overlap cleanly with Gulf and EMEA remote teams."
    return f"I work {utc} hours and am used to remote teams."


def _a(phrase: str) -> str:
    """'an engineer' / 'a data scientist'."""
    phrase = (phrase or "candidate").strip()
    return ("an " if phrase[:1].lower() in "aeiou" else "a ") + phrase


def norm_company(name: str | None) -> str:
    """Normalize company name for matching across jobs, outreach companies, and LinkedIn connections."""
    s = (name or "").strip()
    if not s:
        return ""
    s = re.sub(r"\s*[-–—]\s*a\s+.+?\s+company\b.*$", "", s, flags=re.I)
    s = re.split(r"\s*\|\s*|\s+[-–—]\s+", s, maxsplit=1)[0]
    s = re.sub(r"[^\w\s]", " ", s.lower())
    tokens = [t for t in s.split() if t not in _COMPANY_NOISE]
    return " ".join(tokens)


def classify(position: str | None) -> tuple[str, int]:
    """Classify a LinkedIn position into (role_tag, seniority 0-3)."""
    pos = (position or "").strip()
    if not pos:
        return "other", 0

    if _HR_RE.search(pos):
        role_tag = "hr"
    elif _SENIOR_ROLE_RE.search(pos):
        role_tag = "senior"
    elif _PEER_RE.search(pos):
        role_tag = "peer"
    else:
        role_tag = "other"

    if _SEN_3_RE.search(pos):
        seniority = 3
    elif _SEN_2_RE.search(pos):
        seniority = 2
    else:
        seniority = 1

    return role_tag, seniority


def _decode_csv_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _read_csv_text(path_or_bytes: str | Path | bytes | bytearray) -> str:
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return _decode_csv_bytes(bytes(path_or_bytes))
    if isinstance(path_or_bytes, (str, Path)):
        return _decode_csv_bytes(Path(path_or_bytes).read_bytes())
    if hasattr(path_or_bytes, "read"):
        data = path_or_bytes.read()
        return _decode_csv_bytes(data) if isinstance(data, (bytes, bytearray)) else str(data).lstrip("\ufeff")
    raise TypeError(f"Unsupported CSV input type: {type(path_or_bytes).__name__}")


def _clean_profile_url(raw_url: str | None) -> str:
    u = (raw_url or "").strip().rstrip("/")
    if not u or not u.lower().startswith(("http://", "https://")):
        return ""
    return u


def import_csv(path_or_bytes: str | Path | bytes | bytearray) -> dict[str, int]:
    """Import LinkedIn Connections.csv (notes header, UTF-8 BOM, upsert by profile_url)."""
    text = _read_csv_text(path_or_bytes)
    lines = text.splitlines()
    header_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.lstrip("\ufeff").startswith("First Name,"):
            header_idx = idx
            break
    if header_idx is None:
        raise ValueError("Could not find 'First Name,' header row in Connections CSV.")

    reader = csv.DictReader(lines[header_idx:])
    ts = db.now()
    imported = updated = skipped = 0

    with db.connect() as c:
        for row in reader:
            profile_url = _clean_profile_url(row.get("URL"))
            if not profile_url:
                skipped += 1
                continue

            first = (row.get("First Name") or "").strip()
            last = (row.get("Last Name") or "").strip()
            full_name = " ".join(p for p in (first, last) if p)
            email = (row.get("Email Address") or "").strip()
            company = (row.get("Company") or "").strip()
            company_n = norm_company(company)
            position = (row.get("Position") or "").strip()
            connected_on = (row.get("Connected On") or "").strip()
            role_tag, seniority = classify(position)

            existing = c.execute(
                "SELECT id FROM connections WHERE profile_url = ?",
                (profile_url,),
            ).fetchone()
            if existing is not None:
                c.execute(
                    "UPDATE connections SET first_name=?, last_name=?, full_name=?, email=?, "
                    "company=?, company_norm=?, position=?, connected_on=?, role_tag=?, "
                    "seniority=?, imported_at=? WHERE id=?",
                    (
                        first, last, full_name, email, company, company_n,
                        position, connected_on, role_tag, seniority, ts, existing["id"],
                    ),
                )
                updated += 1
            else:
                c.execute(
                    "INSERT INTO connections(first_name, last_name, full_name, profile_url, email, "
                    "company, company_norm, position, connected_on, role_tag, seniority, imported_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        first, last, full_name, profile_url, email, company, company_n,
                        position, connected_on, role_tag, seniority, ts,
                    ),
                )
                imported += 1

    return {"imported": imported, "updated": updated, "skipped": skipped}


def stats() -> dict[str, Any]:
    """Return connection counts and last import timestamp."""
    with db.connect() as c:
        row = c.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN role_tag = 'hr' THEN 1 ELSE 0 END) AS hr, "
            "SUM(CASE WHEN role_tag = 'senior' THEN 1 ELSE 0 END) AS senior, "
            "SUM(CASE WHEN role_tag = 'peer' THEN 1 ELSE 0 END) AS peer, "
            "MAX(imported_at) AS last_imported "
            "FROM connections"
        ).fetchone()
    return {
        "total": int(row["total"] or 0),
        "hr": int(row["hr"] or 0),
        "senior": int(row["senior"] or 0),
        "peer": int(row["peer"] or 0),
        "last_imported": row["last_imported"],
    }


def _company_matches(norm_a: str, norm_b: str) -> bool:
    """Exact company_norm equality, or whole-word prefix when shorter has >= 2 words or >= 6 chars."""
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    short, long = (norm_a, norm_b) if len(norm_a) <= len(norm_b) else (norm_b, norm_a)
    if len(short.split()) >= 2 or len(short) >= 6:
        return long.startswith(short + " ")
    return False


def _add_target_job(
    targets: dict[str, dict],
    company_name: str,
    job_entry: dict | None,
    score: float = 0.0,
) -> None:
    cnorm = norm_company(company_name)
    if not cnorm:
        return
    bucket = targets.setdefault(
        cnorm,
        {"company": company_name.strip(), "jobs": [], "best_score": 0.0, "_seen": set()},
    )
    if score > bucket["best_score"]:
        bucket["best_score"] = score
    if job_entry is None:
        return
    if job_entry.get("location"):
        bonus, _label = tz_fit.tz_fit(job_entry["location"], "")
        bucket["tz"] = max(bucket.get("tz", bonus), bonus)
    dedupe_key = ((job_entry.get("url") or "").strip().lower(), (job_entry.get("title") or "").strip().lower())
    if dedupe_key in bucket["_seen"]:
        # Prefer DB-backed entry (with id) over JSON-only entry if seen again
        for existing in bucket["jobs"]:
            ekey = ((existing.get("url") or "").strip().lower(), (existing.get("title") or "").strip().lower())
            if ekey == dedupe_key:
                if job_entry.get("id") is not None and existing.get("id") is None:
                    existing["id"] = job_entry["id"]
                if job_entry.get("score") is not None and (
                    existing.get("score") is None or job_entry["score"] > existing["score"]
                ):
                    existing["score"] = job_entry["score"]
                break
        return
    bucket["_seen"].add(dedupe_key)
    bucket["jobs"].append(job_entry)


def _collect_targets() -> dict[str, dict]:
    targets: dict[str, dict] = {}
    placeholders = ",".join("?" * len(_TARGET_JOB_STATUSES))

    with db.connect() as c:
        job_rows = c.execute(
            f"SELECT id, company, title, url, source, score, location FROM jobs "
            f"WHERE status IN ({placeholders}) OR COALESCE(score, 0) >= 6 "
            f"ORDER BY COALESCE(score, 0) DESC, id DESC",
            _TARGET_JOB_STATUSES,
        ).fetchall()
        draft_companies = c.execute(
            "SELECT DISTINCT co.id, co.name FROM companies co "
            "JOIN drafts d ON d.company_id = co.id "
            "WHERE d.status IN ('draft', 'approved')"
        ).fetchall()

    for r in job_rows:
        comp = (r["company"] or "").strip()
        if not comp:
            continue
        _add_target_job(
            targets,
            comp,
            {
                "id": int(r["id"]),
                "title": r["title"] or "",
                "url": r["url"] or "",
                "source": r["source"] or "",
                "location": r["location"] or "",
                "score": float(r["score"]) if r["score"] is not None else None,
            },
            float(r["score"] or 0.0),
        )

    top_path = Path(linkedin_top.OUTPUT_PATH)
    if top_path.is_file():
        try:
            top_data = json.loads(top_path.read_text(encoding="utf-8"))
        except Exception:
            top_data = []
        if isinstance(top_data, list):
            for item in top_data:
                if not isinstance(item, dict):
                    continue
                comp = (item.get("company") or "").strip()
                if not comp:
                    continue
                _add_target_job(
                    targets,
                    comp,
                    {
                        "id": None,
                        "title": item.get("title") or "",
                        "url": item.get("url") or "",
                        "source": "linkedin_top",
                        "location": item.get("location") or "",
                        "score": float(item["score"]) if item.get("score") is not None else None,
                    },
                    float(item.get("score") or 0.0),
                )

    for r in draft_companies:
        comp = (r["name"] or "").strip()
        if comp:
            _add_target_job(targets, comp, None, 0.0)

    return targets


def _sort_contacts(contacts: list[dict]) -> list[dict]:
    return sorted(
        contacts,
        key=lambda x: (
            0 if x["role_tag"] == "hr" else 1,
            -int(x["seniority"] or 0),
            (x["full_name"] or "").lower(),
        ),
    )


def search_links(company: str) -> dict[str, str]:
    """Build LinkedIn people-search URLs for a target company (user opens in own browser)."""
    name = (company or "").strip()

    def _url(keywords: str, network: list[str]) -> str:
        params = {
            "keywords": keywords,
            "network": json.dumps(network, separators=(",", ":")),
            "origin": "FACETED_SEARCH",
        }
        return f"{_LINKEDIN_SEARCH_BASE}?{urlencode(params)}"

    return {
        "connections": _url(name, ["F"]),
        "second": _url(name, ["S"]),
        "recruiters": _url(f'{name} (recruiter OR "talent acquisition" OR HR)'.strip(), ["F", "S"]),
        "leaders": _url(
            f'{name} (founder OR CTO OR "head of" OR director OR "engineering manager")'.strip(),
            ["F", "S"],
        ),
    }


def target_companies(q: str | None = None, limit: int = 60) -> list[dict]:
    """Target companies from jobs/drafts with LinkedIn people-search URLs and saved contacts."""
    targets = _collect_targets()
    if not targets:
        return []

    query = (q or "").strip().lower()
    with db.connect() as c:
        conns = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM connections WHERE company_norm != '' ORDER BY id"
            ).fetchall()
        ]

    items: list[dict] = []
    for t_norm, bucket in targets.items():
        company = (bucket["company"] or "").strip()
        if company.lower() in _SKIP_TARGET_COMPANIES or t_norm in _SKIP_TARGET_COMPANIES:
            continue
        if query:
            in_company = query in company.lower()
            in_jobs = any(query in (j.get("title") or "").lower() for j in bucket["jobs"])
            if not (in_company or in_jobs):
                continue
        jobs_list = sorted(
            bucket["jobs"],
            key=lambda j: -(float(j["score"]) if j.get("score") is not None else -1.0),
        )[:5]
        matched_contacts = _sort_contacts(
            [conn for conn in conns if _company_matches(conn["company_norm"], t_norm)]
        )
        best_score = float(bucket["best_score"] or 0.0)
        items.append({
            "company": company,
            "norm": t_norm,
            "jobs": jobs_list,
            "best_score": best_score,
            "tz": int(bucket.get("tz", 0)),
            "links": search_links(company),
            "contacts": matched_contacts,
        })

    # Scores saturate at 10, so Gulf/PK (then EMEA/Asia) time-zone fit breaks ties before the name.
    items.sort(key=lambda it: (0 if it["best_score"] > 0 else 1, -it["best_score"], -it["tz"], it["company"].lower()))
    return items[:limit] if limit is not None else items


def _normalize_linkedin_profile_url(raw_url: str | None) -> str:
    raw = (raw_url or "").strip()
    if not raw:
        raise ValueError("LinkedIn profile URL is required.")
    try:
        parsed = urlsplit(raw)
    except ValueError as e:
        raise ValueError("Invalid LinkedIn profile URL.") from e
    if parsed.scheme.lower() != "https" or parsed.username or parsed.password:
        raise ValueError("Profile URL must start with https:// and point to linkedin.com.")
    host = (parsed.hostname or "").lower()
    if not (host == "linkedin.com" or (host.endswith(".linkedin.com") and len(host) > len(".linkedin.com"))):
        raise ValueError("Profile URL host must be linkedin.com or *.linkedin.com.")
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) != 2 or parts[0].lower() != "in" or not parts[1]:
        raise ValueError("Profile URL path must be /in/<slug>.")
    return f"https://www.linkedin.com/in/{parts[1].lower()}"


def add_contact(
    profile_url: str,
    full_name: str,
    position: str | None,
    company: str,
    degree: int = 1,
) -> int:
    """Validate, normalize, classify, and upsert a manually-found LinkedIn contact."""
    norm_url = _normalize_linkedin_profile_url(profile_url)

    name = " ".join((full_name or "").split())
    if not name:
        raise ValueError("Full name is required.")
    if len(name) > 120:
        raise ValueError("Full name must be at most 120 characters.")

    pos = (position or "").strip()
    if len(pos) > 200:
        raise ValueError("Position must be at most 200 characters.")

    comp = (company or "").strip()
    if not comp:
        raise ValueError("Company is required.")
    comp_norm = norm_company(comp)

    if isinstance(degree, bool) or degree not in (1, 2):
        raise ValueError("Degree must be 1 (1st connection) or 2 (2nd/3rd).")

    name_parts = name.split()
    first_name = name_parts[0]
    last_name = " ".join(name_parts[1:])
    role_tag, seniority = classify(pos)
    ts = db.now()

    with db.connect() as c:
        existing = c.execute(
            "SELECT id FROM connections WHERE profile_url = ?",
            (norm_url,),
        ).fetchone()
        if existing is not None:
            cid = int(existing["id"])
            c.execute(
                "UPDATE connections SET first_name=?, last_name=?, full_name=?, "
                "company=?, company_norm=?, position=?, role_tag=?, seniority=?, "
                "degree=?, source='manual', added_at=? WHERE id=?",
                (first_name, last_name, name, comp, comp_norm, pos, role_tag, seniority, degree, ts, cid),
            )
            return cid
        cur = c.execute(
            "INSERT INTO connections(first_name, last_name, full_name, profile_url, "
            "company, company_norm, position, role_tag, seniority, degree, source, added_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,'manual',?)",
            (first_name, last_name, name, norm_url, comp, comp_norm, pos, role_tag, seniority, degree, ts),
        )
        return int(cur.lastrowid)


def csv_has_company() -> bool:
    """True if any CSV-imported connection row has a non-empty company."""
    with db.connect() as c:
        row = c.execute(
            "SELECT 1 FROM connections "
            "WHERE TRIM(COALESCE(company, '')) != '' AND COALESCE(source, 'csv') = 'csv' LIMIT 1"
        ).fetchone()
    return row is not None


def matches(limit: int = 200) -> list[dict]:
    """Match connections to tracked job/outreach companies; HR first, then seniority desc."""
    targets = _collect_targets()
    if not targets:
        return []

    with db.connect() as c:
        conns = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM connections WHERE company_norm != '' ORDER BY id"
            ).fetchall()
        ]
    if not conns:
        return []

    results: list[dict] = []
    for t_norm, bucket in targets.items():
        matched_contacts = _sort_contacts(
            [conn for conn in conns if _company_matches(conn["company_norm"], t_norm)]
        )
        if not matched_contacts:
            continue
        has_hr = any(x["role_tag"] == "hr" for x in matched_contacts)
        max_sen = max(int(x["seniority"] or 0) for x in matched_contacts)
        results.append({
            "company": bucket["company"],
            "jobs": bucket["jobs"],
            "contacts": matched_contacts,
            "_sort": (1 if has_hr else 0, max_sen, bucket["best_score"]),
        })

    results.sort(key=lambda r: r["_sort"], reverse=True)
    for r in results:
        r.pop("_sort", None)
    return results[:limit] if limit is not None else results


def well_placed(limit: int = 100, q: str | None = None) -> list[dict]:
    """Senior (>=2) or HR connections at AI/ML/data/tech companies or tracked target companies."""
    target_norms = set(_collect_targets().keys())
    query = (q or "").strip().lower()

    with db.connect() as c:
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM connections WHERE seniority >= 2 OR role_tag = 'hr'"
            ).fetchall()
        ]

    out: list[dict] = []
    for conn in rows:
        hay = f"{conn.get('company') or ''} {conn.get('position') or ''}"
        in_tech = bool(_TECH_RE.search(hay))
        in_targets = bool(conn.get("company_norm")) and any(
            _company_matches(conn["company_norm"], t) for t in target_norms
        )
        if not (in_tech or in_targets):
            continue
        if query:
            search_hay = f"{conn.get('full_name') or ''} {conn.get('company') or ''} {conn.get('position') or ''}".lower()
            if query not in search_hay:
                continue
        out.append(conn)

    out.sort(
        key=lambda x: (
            -int(x["seniority"] or 0),
            0 if x["role_tag"] == "hr" else 1,
            (x["full_name"] or "").lower(),
        )
    )
    return out[:limit] if limit is not None else out


def _trim_body(text: str, limit: int = MAX_BODY_CHARS) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-")


def _resolve_company_id(company_name: str, job: dict | None) -> int | None:
    if isinstance(job, dict) and job.get("company_id") is not None:
        return int(job["company_id"])
    name = (company_name or "").strip()
    if not name:
        return None
    with db.connect() as c:
        row = c.execute(
            "SELECT id FROM companies WHERE LOWER(TRIM(name)) = LOWER(?)",
            (name,),
        ).fetchone()
        if row is not None:
            return int(row["id"])
    cid, _ = db.upsert_company({"name": name, "source": "linkedin_connection"})
    return cid


def draft_message(connection_id: int, job: dict | int | None = None) -> int:
    """Create (or return existing) token-free LinkedIn message draft for a 1st-degree connection."""
    with db.connect() as c:
        row = c.execute("SELECT * FROM connections WHERE id = ?", (connection_id,)).fetchone()
    if row is None:
        raise ValueError(f"Connection {connection_id} not found.")
    conn = dict(row)

    job_dict: dict | None = None
    if isinstance(job, int):
        job_dict = hunter_db.get_job(job)
    elif isinstance(job, dict):
        job_dict = job

    profile_url = conn["profile_url"]
    job_id = int(job_dict["id"]) if job_dict and job_dict.get("id") is not None else None
    job_title = (job_dict.get("title") or "").strip() if job_dict else ""
    company_name = (
        (job_dict.get("company") or "").strip() if job_dict else ""
    ) or (conn.get("company") or "").strip()
    company_id = _resolve_company_id(company_name, job_dict)

    with db.connect() as c:
        existing = c.execute(
            "SELECT id FROM li_messages WHERE profile_url = ? AND status IN ('draft','approved') "
            "AND kind IN ('connect_note','message') ORDER BY id DESC LIMIT 1",
            (profile_url,),
        ).fetchone()
    if existing is not None:
        return int(existing["id"])
    if linkedin_msgs._pending_exists(company_id, profile_url):
        with db.connect() as c:
            existing = c.execute(
                "SELECT id FROM li_messages WHERE profile_url = ? AND company_id IS ? "
                "AND status IN ('draft','approved','sent') AND kind IN ('connect_note','message') "
                "ORDER BY id DESC LIMIT 1",
                (profile_url, company_id),
            ).fetchone()
        if existing is not None:
            return int(existing["id"])

    prof = profile.load_profile()
    first_name = (conn.get("first_name") or "").strip()
    if not first_name:
        full = (conn.get("full_name") or "").strip()
        first_name = full.split()[0] if full else "there"

    target_role = prof.target_roles[0] if prof.target_roles else profile.headline(prof)
    who = profile.headline(prof)
    utc = profile.utc_label()
    all_skills = [str(s) for s in (prof.skills or [])]
    ml_first = [s for s in all_skills if _ML_SKILL_RE.search(s)]
    skills = ", ".join((ml_first or all_skills or ["the core tools of my field"])[:3])
    location = prof.location or ""
    team_label = company_name or "your team"
    person_name = conn.get("full_name") or first_name
    degree = int(conn.get("degree") or 1)

    if degree >= 2:
        if job_title:
            body = (
                f"Hi {first_name}, I'm {_a(who)} ({utc}, remote) interested in the "
                f"{job_title} role at {team_label} — would love to connect."
            )
        else:
            body = (
                f"Hi {first_name}, I'm {_a(who)} ({utc}, remote) following "
                f"{team_label}'s work — would love to connect."
            )
        body = _trim_body(body, linkedin_msgs.CONNECT_NOTE_MAX)
        return linkedin_msgs._insert(company_id, job_id, person_name, profile_url, "connect_note", body)

    if job_title and conn.get("role_tag") == "hr":
        body = (
            f"Hi {first_name},\n\n"
            f"I saw the {job_title} opening at {team_label} and wanted to reach out directly.\n"
            f"I'm a {target_role} based in {location} with experience in {skills}, "
            f"and my background aligns closely with the role.\n\n"
            f"Would you be open to pointing me to the best application path or considering a referral? "
            f"Happy to share my CV."
        )
    elif job_title:
        body = (
            f"Hi {first_name},\n\n"
            f"Hope you're doing well! I noticed the {job_title} role at {team_label} "
            f"and it matches my background as a {target_role} working with {skills}.\n\n"
            f"Would you be open to referring me or pointing me toward the hiring manager? "
            f"Happy to share my CV."
        )
    else:
        body = (
            f"Hi {first_name},\n\n"
            f"Hope all is well! I'm {_a(who)}" + (f" in {location}" if location else "") + " "
            f"with hands-on experience in {skills}. {_hours_line(utc)}\n\n"
            f"If {team_label} could use {_a(target_role)}, "
            f"I'd love to share how I could help. Happy to share my CV."
        )

    body = _trim_body(body, MAX_BODY_CHARS)
    return linkedin_msgs._insert(company_id, job_id, person_name, profile_url, "message", body)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m outreach.connections")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_imp = sub.add_parser("import", help="Import LinkedIn Connections.csv")
    p_imp.add_argument("csv_path", help="Path to Connections.csv")

    p_mat = sub.add_parser("matches", help="Show warm connections at tracked job/outreach companies")
    p_mat.add_argument("--top", type=int, default=20, help="Max companies to print")

    sub.add_parser("stats", help="Show imported connection statistics")

    args = parser.parse_args(argv)
    hunter_db.init()

    if args.cmd == "import":
        res = import_csv(Path(args.csv_path))
        print(f"Imported: {res['imported']}, Updated: {res['updated']}, Skipped: {res['skipped']}")
        return 0

    if args.cmd == "matches":
        rows = matches(limit=args.top)
        if not rows:
            print("No matching connections found.")
            return 0
        for item in rows:
            job_titles = ", ".join(j["title"] for j in item["jobs"][:3] if j.get("title"))
            print(f"{item['company']}" + (f" [{job_titles}]" if job_titles else ""))
            for c in item["contacts"]:
                print(f"  - {c['full_name']} | {c['role_tag']} (s={c['seniority']}) | {c['position']} | {c['profile_url']}")
        return 0

    if args.cmd == "stats":
        st = stats()
        print(
            f"Total: {st['total']} | HR: {st['hr']} | Senior: {st['senior']} | "
            f"Peer: {st['peer']} | Last import: {st['last_imported'] or 'never'}"
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
