"""Job-fit scoring (1-10): LLM first, deterministic heuristic fallback. Never invents candidate facts."""
from __future__ import annotations

import logging
import re
from functools import lru_cache
from pathlib import Path

from .llm import LLMError, available_backend, complete_json
from .profile import Profile, load_profile
from .tz_fit import tz_fit

log = logging.getLogger("outreach.matching")

JD_LIMIT = 6000
KNOWN_SKILLS = (
    "Python", "PyTorch", "TensorFlow", "Keras", "scikit-learn", "LLM", "RAG", "LangChain", "NLP", "Computer Vision",
    "Docker", "Kubernetes", "AWS", "Azure", "GCP", "SQL", "PostgreSQL", "Spark", "Airflow", "Kafka", "FastAPI",
    "Flask", "Django", "React", "TypeScript", "JavaScript", "Java", "C++", "C#", "Go", "Rust", "Unity", "MLOps",
    "Pandas", "Linux", "Git", "CUDA", "Hugging Face",
)
_ABBR = {"ml": "machine learning", "ai": "artificial intelligence", "sr": "senior", "jr": "junior"}


def _has(text: str, term: str) -> bool:
    return re.search(r"(?<![\w+#])" + re.escape(term) + r"(?![\w+#])", text, re.I) is not None


def _tokens(s: str) -> set[str]:
    words = re.findall(r"[a-z0-9+#]+", (s or "").lower())
    return set(" ".join(_ABBR.get(w, w) for w in words).split())


@lru_cache(maxsize=8)
def _read_pdf(path: str) -> str:
    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            return "\n".join((pg.extract_text() or "") for pg in pdf.pages).strip()
    except Exception as e:  # missing file, corrupt pdf, missing lib
        log.warning("could not read CV %s: %s", path, e)
        return ""


def cv_text() -> str:
    return _read_pdf(str(Path(load_profile().cv_path)))


def heuristic_score(job: dict, profile: Profile, cv: str) -> dict:
    title, jd = job.get("title") or "", job.get("description") or ""
    reasons: list[str] = []
    t_tok, best, best_role = _tokens(title), 0.0, ""
    for role in profile.target_roles:
        r_tok = _tokens(role)
        ratio = len(r_tok & t_tok) / len(r_tok) if r_tok else 0.0
        if ratio > best:
            best, best_role = ratio, role
    if best >= 0.5:
        reasons.append(f"title matches '{best_role}'")
    hay = f"{title}\n{jd}"
    matched = [s for s in profile.skills if _has(hay, s)]
    if matched:
        reasons.append("skills: " + ", ".join(matched[:5]))
    skill_ratio = min(1.0, len(matched) / max(1, min(len(profile.skills), 5)))
    tz_bonus, tz_label = tz_fit(job.get("location") or "", jd)
    if tz_bonus != 0:
        reasons.append(tz_label)
    score = max(1, min(10, round(1 + 5 * best + 4 * skill_ratio) + tz_bonus))
    have = f"{' '.join(profile.skills)}\n{cv}"
    vocab = list(dict.fromkeys([*KNOWN_SKILLS, *getattr(profile, "skill_terms", [])]))
    missing = [s for s in vocab if _has(hay, s) and not _has(have, s)]
    return {"score": score, "reasons": reasons or ["no clear match"], "missing": missing, "backend": "heuristic"}


def _prompt(job: dict, profile: Profile, cv: str) -> str:
    return (
        "Rate how well this candidate fits this job, 1 (poor) to 10 (excellent). Use only the facts below.\n\n"
        f"CANDIDATE target roles: {', '.join(profile.target_roles)}\nSkills: {', '.join(profile.skills)}\n"
        f"Location: {profile.location}\n"
        "Working-hours overlap with Pakistan (UTC+5) is needed: Gulf/EMEA preferred; US-hours-only roles are poor fits.\n"
        f"CV:\n{cv[:6000]}\n\n"
        f"JOB: {job.get('title', '')} at {job.get('company', '')} ({job.get('location', '')})\n"
        f"{(job.get('description') or '')[:JD_LIMIT]}"
    )


def score_job(job: dict, profile: Profile, cv: str) -> dict:
    fallback = heuristic_score(job, profile, cv)
    try:
        res = complete_json(_prompt(job, profile, cv), '{"score": 1-10 int, "reasons": [max 3 short strings], "missing": [skills]}')
        score = max(1, min(10, int(float(res["score"]))))
        def _list(v):
            v = [v] if isinstance(v, str) else (v if isinstance(v, list) else [])
            return [str(x) for x in v if str(x).strip()]
        return {"score": score, "reasons": _list(res.get("reasons"))[:3], "missing": _list(res.get("missing")),
                "backend": available_backend()}
    except Exception as e:
        log.warning("LLM scoring failed, using heuristic: %s", e)
        return fallback
