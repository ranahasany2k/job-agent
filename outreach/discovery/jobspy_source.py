"""Indeed / Glassdoor / Google jobs via python-jobspy. LinkedIn is never queried here
(its jobs come only from the user's own alert emails)."""
from __future__ import annotations

import logging

from . import Leads, ats_from_url, make_lead

log = logging.getLogger("outreach.discovery.jobspy")

SITES = ["indeed", "glassdoor", "google"]
COUNTRY = {
    "saudi arabia": "saudi arabia",
    "united arab emirates": "united arab emirates",
    "uae": "united arab emirates",
    "pakistan": "pakistan",
}
_NO_GLASSDOOR = {"saudi arabia", "united arab emirates", "pakistan"}


def sites_for(region: str) -> list[str]:
    key = COUNTRY.get((region or "").strip().lower(), (region or "").strip().lower())
    if key in _NO_GLASSDOOR:
        return [s for s in SITES if s != "glassdoor"]
    return list(SITES)


def _s(v) -> str:
    if v is None:
        return ""
    try:
        if v != v:  # NaN
            return ""
    except Exception:
        pass
    return str(v).strip()


def row_to_lead(row) -> dict:
    direct = _s(row.get("job_url_direct"))
    url = _s(row.get("job_url")) or direct
    ats = ats_from_url(direct)
    if ats:
        apply_type = "ats"
    elif _s(row.get("site")).lower() == "linkedin" and row.get("is_easy_apply") is True:
        apply_type = "easy_apply"
    else:
        apply_type = "external"
    lead = make_lead(f"jobspy:{_s(row.get('site')) or 'unknown'}", url, _s(row.get("company")) or "Unknown",
                     _s(row.get("title")), _s(row.get("location")), _s(row.get("description")),
                     _s(row.get("date_posted")) or None, apply_type, ats)
    website = _s(row.get("company_url_direct"))
    if website.startswith(("http://", "https://")) and "linkedin.com" not in website:
        lead["website"] = website
    return lead


def fetch(roles: list[str], regions: list[str], hours_old: int = 24, per_query: int = 25) -> list:
    out = Leads()
    try:
        import jobspy
    except Exception as e:  # missing package -> error text, never a crash
        out.error = f"python-jobspy unavailable: {type(e).__name__}: {e}"
        return out
    errors, seen = [], set()
    for role in roles:
        for region in regions:
            remote = region.lower() == "remote"
            kw = dict(site_name=sites_for(region), search_term=role, results_wanted=per_query, hours_old=hours_old,
                      description_format="markdown", verbose=0)
            if remote:
                kw.update(is_remote=True, google_search_term=f"{role} remote jobs")
            else:
                kw.update(location=region, country_indeed=COUNTRY.get(region.lower(), region),
                          google_search_term=f"{role} jobs in {region}")
            try:
                df = jobspy.scrape_jobs(**kw)
                rows = df.to_dict("records") if df is not None and len(df) else []
            except Exception as e:
                err_text = f"{type(e).__name__}: {e}"
                if "glassdoor" in err_text.lower() and "403" in err_text:
                    log.warning("jobspy glassdoor 403 skipped (%s/%s): %s", role, region, err_text)
                    continue
                errors.append(f"{role}/{region}: {err_text}")
                continue
            for r in rows:
                lead = row_to_lead(r)
                if lead["url"] and lead["title"] and lead["url"] not in seen:
                    seen.add(lead["url"])
                    out.append(lead)
    if errors:
        out.error = "; ".join(errors)[:500]
        log.warning("jobspy errors: %s", out.error)
    return out
