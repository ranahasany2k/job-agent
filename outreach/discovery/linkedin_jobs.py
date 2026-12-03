"""LinkedIn public guest job search via python-jobspy (no login, no cookies, no credentials)."""
from __future__ import annotations

import logging
import time

from ..profile import DEFAULT_LINKEDIN_LOCATIONS, DEFAULT_LINKEDIN_ROLES, LinkedInSearchConfig
from . import Leads, jobspy_source

log = logging.getLogger("outreach.discovery.linkedin_jobs")

QUERY_PAUSE = 2.0


def _cfg_val(cfg, key: str, default):
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        v = cfg.get(key)
        return default if v is None else v
    v = getattr(cfg, key, None)
    return default if v is None else v


def fetch(
    cfg: LinkedInSearchConfig | dict | None = None,
    remote_only: bool | None = None,
    roles: list[str] | None = None,
    locations: list[str] | None = None,
) -> Leads:
    """Query LinkedIn's public guest job search for each (role, location) pair."""
    out = Leads()
    try:
        import jobspy
    except Exception as e:
        out.error = f"python-jobspy unavailable: {type(e).__name__}: {e}"
        return out

    use_roles = list(roles) if roles is not None else list(_cfg_val(cfg, "roles", DEFAULT_LINKEDIN_ROLES))
    use_locations = list(locations) if locations is not None else list(_cfg_val(cfg, "locations", DEFAULT_LINKEDIN_LOCATIONS))
    use_remote_only = bool(remote_only) if remote_only is not None else bool(_cfg_val(cfg, "remote_only", False))
    hours_old = int(_cfg_val(cfg, "hours_old", 72))
    per_query = int(_cfg_val(cfg, "per_query", 25))

    queries = [(role, loc) for role in use_roles for loc in use_locations]
    errors: list[str] = []
    seen: set[str] = set()

    for idx, (role, loc) in enumerate(queries):
        if idx > 0 and QUERY_PAUSE > 0:
            time.sleep(QUERY_PAUSE)

        kw: dict = {
            "site_name": ["linkedin"],
            "search_term": role,
            "results_wanted": per_query,
            "hours_old": hours_old,
            "linkedin_fetch_description": True,
            "description_format": "markdown",
            "verbose": 0,
        }
        if loc.strip().lower() == "remote":
            kw["is_remote"] = True
            kw["location"] = "Worldwide"
        else:
            kw["location"] = loc
            if use_remote_only:
                kw["is_remote"] = True

        try:
            df = jobspy.scrape_jobs(**kw)
            rows = df.to_dict("records") if df is not None and len(df) else []
        except Exception as e:
            err_text = f"{type(e).__name__}: {e}"
            errors.append(f"{role}/{loc}: {err_text}")
            if "429" in err_text:
                log.warning("linkedin_search rate limited (429) on %s/%s; stopping remaining queries", role, loc)
                break
            continue

        for r in rows:
            row = dict(r)
            if not row.get("site"):
                row["site"] = "linkedin"
            ea = row.get("is_easy_apply")
            if ea != ea:  # NaN
                row["is_easy_apply"] = False
            lead = jobspy_source.row_to_lead(row)
            lead["source"] = "linkedin_search"
            if lead["url"] and lead["title"] and lead["url"] not in seen:
                seen.add(lead["url"])
                out.append(lead)

    if errors:
        out.error = "; ".join(errors)[:500]
        log.warning("linkedin_search errors: %s", out.error)
    return out
