"""Free (heuristic + timezone) top-matched ranking for guest LinkedIn job search."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from . import hunter_db, matching, settings, tz_fit
from .discovery import linkedin_jobs
from .profile import LinkedInSearchConfig, Profile, load_profile

OUTPUT_PATH = settings.ROOT_DIR / "output" / "linkedin_top.json"
_RAW_LEAD_KEYS = (
    "source", "url", "company", "title", "location", "description", "posted_at", "apply_type", "ats", "website",
)


def rank(leads: list[dict], profile: Profile, cv: str, top_n: int | None = None) -> list[dict]:
    """Score leads with heuristic_score (including tz_fit), sort by score desc then posted_at desc, keep top_n."""
    limit = top_n if top_n is not None else getattr(getattr(profile, "linkedin_search", None), "top_n", 30)
    ranked: list[dict] = []
    for lead in leads:
        scored = matching.heuristic_score(lead, profile, cv)
        tz_bonus, tz_label = tz_fit.tz_fit(lead.get("location") or "", lead.get("description") or "")
        hay = f"{lead.get('title') or ''}\n{lead.get('description') or ''}"
        entry = dict(lead)
        # The 1-10 score saturates at 10 for most good leads; break ties by timezone fit, then skill hits.
        entry["_tz_bonus"] = tz_bonus
        entry["_skill_hits"] = sum(1 for s in profile.skills if matching._has(hay, s))
        entry["score"] = scored["score"]
        entry["reasons"] = list(scored.get("reasons") or [])
        entry["missing"] = list(scored.get("missing") or [])
        entry["tz"] = tz_label
        ranked.append(entry)

    ranked.sort(key=lambda item: str(item.get("posted_at") or ""), reverse=True)
    ranked.sort(key=lambda item: (item["score"], item["_tz_bonus"], item["_skill_hits"]), reverse=True)
    if limit is not None and limit >= 0:
        ranked = ranked[:limit]
    return ranked


def run_top(
    remote_only: bool | None = None,
    roles: list[str] | None = None,
    locations: list[str] | None = None,
    hours_old: int | None = None,
    top_n: int | None = None,
    save: bool = True,
) -> list[dict]:
    """Fetch guest LinkedIn jobs, rank them, upsert into hunter_db, and write output/linkedin_top.json."""
    profile = load_profile()
    cv = matching.cv_text()
    cfg = getattr(profile, "linkedin_search", None) or LinkedInSearchConfig()
    if hours_old is not None or top_n is not None:
        cfg = replace(
            cfg,
            hours_old=hours_old if hours_old is not None else cfg.hours_old,
            top_n=top_n if top_n is not None else cfg.top_n,
        )

    leads = linkedin_jobs.fetch(cfg, remote_only=remote_only, roles=roles, locations=locations)
    ranked = rank(leads, profile, cv, top_n=cfg.top_n)

    output_rows = [
        {
            "rank": idx,
            "score": item["score"],
            "tz": item["tz"],
            "title": item.get("title") or "",
            "company": item.get("company") or "",
            "location": item.get("location") or "",
            "url": item.get("url") or "",
            "posted_at": item.get("posted_at"),
            "apply_type": item.get("apply_type") or "external",
            "reasons": list(item.get("reasons") or []),
        }
        for idx, item in enumerate(ranked, start=1)
    ]

    if save:
        hunter_db.init()
        for item in ranked:
            raw_lead = {k: item[k] for k in _RAW_LEAD_KEYS if k in item}
            jid, _ = hunter_db.upsert_job(raw_lead)
            existing = hunter_db.get_job(jid)
            if existing is not None and existing.get("score") is None:
                hunter_db.set_job_score(jid, item["score"], item.get("reasons"))

        out_path = Path(OUTPUT_PATH)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(output_rows, indent=2, ensure_ascii=False), encoding="utf-8")

    return output_rows
