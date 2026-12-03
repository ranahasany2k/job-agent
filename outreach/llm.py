"""LLM backends. Default: Gemini via Antigravity CLI (`agy -p`), run in plan mode + sandbox from an
empty directory so the model cannot edit project files or run commands. Every call returns parsed JSON."""
from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from typing import Any

from .settings import AGY_FALLBACK_MODEL, AGY_MODEL, LLM_BACKEND, LLM_SANDBOX, LLM_TIMEOUT_S

log = logging.getLogger("outreach.llm")


class LLMError(Exception):
    pass


SYSTEM_RULES = (
    "You are a component inside an automated pipeline. Do NOT use any tools, do NOT browse, do NOT read or "
    "write files, do NOT run commands. Use ONLY the facts given in this prompt; if something is unknown, say "
    "so instead of inventing it. Reply with ONE JSON object and nothing else (no markdown fences, no prose)."
)


def available_backend() -> str:
    if LLM_BACKEND == "agy" and shutil.which("agy"):
        return "agy"
    if LLM_BACKEND == "claude" and shutil.which("claude"):
        return "claude"
    if LLM_BACKEND not in ("none", "claude") and shutil.which("agy"):
        return "agy"  # never fall back to Claude: Claude tokens are reserved for other work
    return "none"


def _extract_json(text: str) -> dict:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.M).strip()
    try:
        v = json.loads(text)
        if isinstance(v, dict):
            return v
    except ValueError:
        pass
    # scan for the last balanced {...} block that parses
    starts = [m.start() for m in re.finditer(r"\{", text)]
    for s in starts:
        depth = 0
        in_str = False
        esc = False
        for i in range(s, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        v = json.loads(text[s : i + 1])
                        if isinstance(v, dict):
                            return v
                    except ValueError:
                        pass
                    break
    raise LLMError(f"no JSON object in model output: {text[:300]!r}")


def _run(cmd: list[str], prompt_via_stdin: str | None = None) -> str:
    try:
        p = subprocess.run(
            cmd, cwd=str(LLM_SANDBOX), input=prompt_via_stdin if prompt_via_stdin is not None else "",
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=LLM_TIMEOUT_S + 30,
        )
    except subprocess.TimeoutExpired as e:
        raise LLMError(f"timeout after {LLM_TIMEOUT_S}s") from e
    if p.returncode != 0:
        raise LLMError(f"exit {p.returncode}: {(p.stderr or p.stdout)[-400:]}")
    return p.stdout


def _call_agy(prompt: str, model: str) -> str:
    out = _run([
        "agy", "-p", prompt, "--model", model, "--mode", "plan", "--sandbox", "--disable-slash-commands",
        "--output-format", "json", "--print-timeout", f"{LLM_TIMEOUT_S}s",
    ])
    try:
        env = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        env = _extract_json(out)
    if env.get("status") not in (None, "SUCCESS"):
        raise LLMError(f"agy status {env.get('status')}: {str(env)[:300]}")
    return env.get("response", "")


def _call_claude(prompt: str) -> str:
    out = _run(["claude", "-p", "--output-format", "json", "--tools", ""], prompt_via_stdin=prompt)
    env = _extract_json(out)
    return env.get("result", "")


def complete_json(prompt: str, schema_hint: str, *, backend: str | None = None) -> dict[str, Any]:
    """Run one prompt, return a parsed JSON dict. Retries once (fallback model for agy)."""
    backend = backend or available_backend()
    if backend == "none":
        raise LLMError("no LLM backend available")
    full = f"{SYSTEM_RULES}\n\nJSON shape to return:\n{schema_hint}\n\n{prompt}"
    errors = []
    attempts = [AGY_MODEL, AGY_FALLBACK_MODEL] if backend == "agy" else [None, None]
    for model in attempts:
        try:
            text = _call_agy(full, model) if backend == "agy" else _call_claude(full)
            return _extract_json(text)
        except LLMError as e:
            errors.append(f"{model or backend}: {e}")
            log.warning("LLM call failed (%s): %s", model or backend, e)
    raise LLMError("; ".join(errors))
