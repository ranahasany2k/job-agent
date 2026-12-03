"""Environment setup checker and manual browser login CLI for Job Hunter.

Usage:
    python -X utf8 -m outreach.setup_cli check
    python -X utf8 -m outreach.setup_cli login linkedin
    python -X utf8 -m outreach.setup_cli login wellfound
"""
from __future__ import annotations

import argparse
import importlib
import os
import shutil
import sys
from pathlib import Path
from typing import Mapping

import yaml

from . import settings

REQUIRED_PACKAGES: tuple[str, ...] = (
    "flask",
    "playwright",
    "jinja2",
    "docx",
    "yaml",
    "jobspy",
    "requests",
)

# Env var names in settings.py with no usable default (required for email sending).
REQUIRED_ENV_KEYS: tuple[str, ...] = (
    "GMAIL_SENDER",
    "GMAIL_APP_PASSWORD",
)
# Optional: without it the agent apply engine returns needs_you/agent_unavailable (reported as WARN, not MISSING).
OPTIONAL_ENV_KEYS: tuple[str, ...] = (
    "GEMINI_API_KEY",
)

PROFILE_CHECK_FIELDS: tuple[str, ...] = (
    "phone",
    "salary",
    "notice_period",
    "years_experience",
    "visa",
)

LOGIN_SITES: dict[str, str] = {
    "linkedin": "https://www.linkedin.com/login",
    "wellfound": "https://wellfound.com/login",
}


def _default_env_path() -> Path:
    custom = getattr(settings, "ENV_PATH", None)
    return Path(custom) if custom else Path(settings.ROOT_DIR) / ".env"


def _is_empty_profile_value(val: object) -> bool:
    if val is None or val == {} or val == []:
        return True
    if isinstance(val, str) and val.strip() == "":
        return True
    return False


def check_packages() -> list[tuple[str, str]]:
    """Return importability status for each required third-party package."""
    results: list[tuple[str, str]] = []
    for pkg in REQUIRED_PACKAGES:
        try:
            importlib.import_module(pkg)
            results.append(("OK", f"package: {pkg}"))
        except Exception:
            results.append(("MISSING", f"package: {pkg}"))
    return results


def check_browsers(
    env: Mapping[str, str] | None = None,
    localappdata: str | Path | None = None,
) -> list[tuple[str, str]]:
    """Check Playwright Chromium directory on disk without launching Playwright."""
    env_map = os.environ if env is None else env
    custom_dir = env_map.get("PLAYWRIGHT_BROWSERS_PATH", "")
    if custom_dir:
        browsers_dir: Path | None = Path(custom_dir)
    else:
        la = localappdata if localappdata is not None else env_map.get("LOCALAPPDATA", "")
        browsers_dir = Path(la) / "ms-playwright" if la else None

    if browsers_dir is not None and browsers_dir.is_dir():
        for entry in sorted(browsers_dir.iterdir()):
            if entry.is_dir() and entry.name.startswith("chromium"):
                return [("OK", f"playwright chromium: {entry}")]
        return [("MISSING", f"playwright chromium: no chromium* folder in {browsers_dir}")]

    loc = str(browsers_dir) if browsers_dir is not None else "PLAYWRIGHT_BROWSERS_PATH/LOCALAPPDATA unset"
    return [("MISSING", f"playwright chromium: directory not found ({loc})")]


def check_env_keys(
    env_path: Path | str | None = None,
    keys: tuple[str, ...] = REQUIRED_ENV_KEYS,
) -> list[tuple[str, str]]:
    """Parse env_path line by line for the key names (default REQUIRED_ENV_KEYS) without storing or returning values."""
    path = _default_env_path() if env_path is None else Path(env_path)
    present: set[str] = set()
    if path.is_file():
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, raw_val = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            if key in keys and raw_val.strip().strip('"').strip("'"):
                present.add(key)
    return [("OK" if k in present else "MISSING", k) for k in keys]


def check_profile(profile_dict: Mapping | None) -> list[tuple[str, str]]:
    """Flag empty or missing candidate profile fields with WARN."""
    data = profile_dict if isinstance(profile_dict, Mapping) else {}
    results: list[tuple[str, str]] = []
    for field in PROFILE_CHECK_FIELDS:
        if field not in data or _is_empty_profile_value(data.get(field)):
            results.append(("WARN", f"profile.{field}: empty"))
        else:
            results.append(("OK", f"profile.{field}"))
    return results


def check_latex() -> list[tuple[str, str]]:
    """Check whether pdflatex is available on PATH."""
    path = shutil.which("pdflatex")
    if path:
        return [("OK", f"pdflatex: {path}")]
    return [("MISSING", "pdflatex: not found on PATH")]


def check_sessions(sessions_dir: Path | str | None = None) -> list[tuple[str, str]]:
    """Check saved Playwright storage_state files for supported login sites."""
    base = Path(settings.SESSIONS_DIR) if sessions_dir is None else Path(sessions_dir)
    results: list[tuple[str, str]] = []
    for site in LOGIN_SITES:
        state_path = base / f"{site}.json"
        if state_path.is_file():
            results.append(("OK", f"session {site}: {state_path}"))
        else:
            results.append(("WARN", f"session {site}: run: python -m outreach.setup_cli login {site}"))
    return results


def run_check(
    *,
    env_path: Path | str | None = None,
    profile_path: Path | str | None = None,
    sessions_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    localappdata: str | Path | None = None,
) -> int:
    """Run all environment checks, print one line per check, and return 1 if any MISSING else 0."""
    lines: list[tuple[str, str]] = []
    lines.extend(check_packages())
    lines.extend(check_browsers(env=env, localappdata=localappdata))

    for status, key_name in check_env_keys(env_path):
        lines.append((status, f"env: {key_name}"))
    for status, key_name in check_env_keys(env_path, OPTIONAL_ENV_KEYS):
        lines.append(("OK" if status == "OK" else "WARN", f"env: {key_name} (optional, agent apply engine)"))

    p_path = Path(settings.PROFILE_PATH) if profile_path is None else Path(profile_path)
    if p_path.is_file():
        profile_data = yaml.safe_load(p_path.read_text(encoding="utf-8")) or {}
        lines.extend(check_profile(profile_data))
    else:
        lines.append(("MISSING", f"profile.yaml: not found ({p_path})"))

    lines.extend(check_latex())
    lines.extend(check_sessions(sessions_dir))

    for status, detail in lines:
        print(f"[{status}] {detail}")

    return 1 if any(status == "MISSING" for status, _ in lines) else 0


def login(site: str) -> int:
    """Open a headed Chromium browser at site's login page and save storage_state on Enter."""
    if site not in LOGIN_SITES:
        print(f"Unsupported site: {site}", file=sys.stderr)
        return 2

    from playwright.sync_api import sync_playwright

    out_path = Path(settings.SESSIONS_DIR) / f"{site}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        try:
            page.goto(LOGIN_SITES[site])
            print("Log in in the browser window, then press Enter here...")
            input()
            context.storage_state(path=str(out_path))
        finally:
            try:
                context.close()
            finally:
                browser.close()

    print(f"Saved session to {out_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for setup checks and manual session login."""
    ap = argparse.ArgumentParser(prog="outreach.setup_cli")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="verify packages, browser, .env keys, profile, LaTeX, and sessions")

    lg = sub.add_parser("login", help="open a headed browser to save a site login session")
    lg.add_argument("site", choices=tuple(LOGIN_SITES))

    args = ap.parse_args(argv)
    if args.cmd == "check":
        return run_check()
    if args.cmd == "login":
        return login(args.site)
    return 1


if __name__ == "__main__":
    sys.exit(main())
