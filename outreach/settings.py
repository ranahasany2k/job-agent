"""Runtime settings. Secrets come from environment / .env only, never from code."""
from __future__ import annotations

import os
import sys
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
ROOT_DIR = PKG_DIR.parent
DATA_DIR = ROOT_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "hunter.db"


def _migrate_legacy_db(src: Path, dst: Path) -> bool:
    """One-time copy of the old outreach.db to hunter.db via sqlite backup (includes WAL contents).
    Never touches or deletes src. Never raises: on failure logs a warning, removes the temp file and
    returns False so the caller continues with a fresh empty DB. Returns True if a copy was made."""
    import logging
    import sqlite3

    if dst.exists() or not src.exists():
        return False
    tmp = dst.with_name(dst.name + ".tmp")
    s = d = None
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        s = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True)
        d = sqlite3.connect(tmp)
        s.backup(d)
        d.close()
        d = None
        s.close()
        s = None
        tmp.replace(dst)
        return True
    except Exception as exc:  # corrupt/locked legacy db must not crash every entry point
        logging.getLogger("outreach.settings").warning("legacy db migration skipped: %s", exc)
        for conn in (d, s):
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def ensure_migrated() -> bool:
    """Called from hunter_db.init(), not at import. HUNTER_SKIP_MIGRATE=1 disables it (tests)."""
    if os.environ.get("HUNTER_SKIP_MIGRATE") == "1":
        return False
    return _migrate_legacy_db(ROOT_DIR / "outreach_data" / "outreach.db", DB_PATH)
LOG_DIR = DATA_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LLM_SANDBOX = DATA_DIR / "llm_sandbox"  # empty cwd for agy/claude so they cannot touch the project
LLM_SANDBOX.mkdir(parents=True, exist_ok=True)


def _load_dotenv() -> None:
    env_file = ROOT_DIR / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

# Reuse the grounded candidate profile from the legacy config (single source of truth).
sys.path.insert(0, str(ROOT_DIR))
try:
    from config import CANDIDATE_PROFILE  # type: ignore  # noqa: E402
except Exception:  # fresh clone: config.py is personal and git-ignored -> use the sample
    try:
        from config_example import CANDIDATE_PROFILE  # type: ignore  # noqa: E402
    except Exception:  # pragma: no cover - keeps the package importable
        CANDIDATE_PROFILE = {"name": os.environ.get("OUTREACH_SENDER_NAME", "Candidate"), "verified_experience": []}

USER_AGENT = os.environ.get(
    "OUTREACH_USER_AGENT",
    "Mozilla/5.0 (compatible; startup-outreach-research/2.0; personal, low-volume)",
)
PER_HOST_DELAY_S = float(os.environ.get("OUTREACH_PER_HOST_DELAY", "1.5"))
HTTP_TIMEOUT_S = float(os.environ.get("OUTREACH_HTTP_TIMEOUT", "15"))
MAX_PAGE_BYTES = 1_500_000

# LLM backend: "agy" (Gemini via Antigravity CLI), "claude" (claude -p), or "none" (heuristics only)
LLM_BACKEND = os.environ.get("OUTREACH_LLM", "none")
AGY_MODEL = os.environ.get("OUTREACH_AGY_MODEL", "gemini-4-hydrogen-medium")
AGY_FALLBACK_MODEL = os.environ.get("OUTREACH_AGY_FALLBACK_MODEL", "gemini-4-hydrogen-low")
LLM_TIMEOUT_S = int(os.environ.get("OUTREACH_LLM_TIMEOUT", "180"))
LLM_WORKERS = int(os.environ.get("OUTREACH_LLM_WORKERS", "3"))
DEBATE_ROUNDS = int(os.environ.get("OUTREACH_DEBATE_ROUNDS", "2"))
DEBATE_ACCEPT_SCORE = int(os.environ.get("OUTREACH_DEBATE_ACCEPT", "8"))

# Sending (only ever triggered from the dashboard after approval + confirmation)
SMTP_HOST = os.environ.get("OUTREACH_SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("OUTREACH_SMTP_PORT", "587"))
SMTP_USER = os.environ.get("GMAIL_SENDER", "")
SMTP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
DAILY_SEND_CAP = int(os.environ.get("OUTREACH_DAILY_SEND_CAP", "10"))
def _default_cv() -> Path:
    """output/CV.pdf, else the first *CV*.pdf in output/ (so a personal file name needs no config)."""
    out = ROOT_DIR / "output"
    preferred = out / "CV.pdf"
    if preferred.exists():
        return preferred
    found = sorted(out.glob("*CV*.pdf")) if out.is_dir() else []
    return found[0] if found else preferred


CV_PATH = Path(os.environ.get("OUTREACH_CV_PATH") or _default_cv())

DASHBOARD_PORT = int(os.environ.get("OUTREACH_DASHBOARD_PORT", "5057"))

# Job Hunter
PROFILE_PATH = ROOT_DIR / "profile.yaml"
if not PROFILE_PATH.exists() and (ROOT_DIR / "profile.example.yaml").exists():
    PROFILE_PATH = ROOT_DIR / "profile.example.yaml"  # fresh clone: copy it to profile.yaml and edit
HUNTER_CAP_LINKEDIN = int(os.environ.get("HUNTER_CAP_LINKEDIN", "15"))
HUNTER_CAP_OTHER = int(os.environ.get("HUNTER_CAP_OTHER", "25"))
HUNTER_MIN_SCORE = int(os.environ.get("HUNTER_MIN_SCORE", "7"))  # fit threshold, scale 1-10
# Token budget: free keyword pre-filter first; only the best HUNTER_LLM_SCORE_CAP new jobs per run go to agy.
HUNTER_PREFILTER_MIN = int(os.environ.get("HUNTER_PREFILTER_MIN", "4"))
HUNTER_LLM_SCORE_CAP = int(os.environ.get("HUNTER_LLM_SCORE_CAP", "12"))
HUNTER_MAX_PREPARE = int(os.environ.get("HUNTER_MAX_PREPARE", "6"))
HUNTER_OUTREACH_MAX_NEW = int(os.environ.get("HUNTER_OUTREACH_MAX_NEW", "3"))
REGIONS = ["Saudi Arabia", "United Arab Emirates", "Remote", "Pakistan"]
# Browser sessions live outside OneDrive; never store the LinkedIn password.
SESSIONS_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "JobHunter" / "sessions"

# Agent apply engine (browser-use + Gemini). The key lives only in .env; it is never printed or put in agent task text.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
# The AI form-filling agent reads untrusted job pages and runs with your user's file access, so it is
# OFF unless you opt in (HUNTER_AGENT_ENABLED=1). See README "Security".
AGENT_ENABLED = os.environ.get("HUNTER_AGENT_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
GEMINI_VISION_MODEL = os.environ.get("GEMINI_VISION_MODEL", "gemini-flash-latest")
# Newest GA Flash ID in pydantic-ai 2.66's Gemini model list (gemini-3.8-flash); override with HUNTER_AGENT_MODEL.
AGENT_MODEL = os.environ.get("HUNTER_AGENT_MODEL", "gemini-3.8-flash")
AGENT_DAILY_CAP = int(os.environ.get("HUNTER_AGENT_CAP", "15"))
AGENT_MAX_STEPS = 40
AGENT_TIMEOUT_S = 600
