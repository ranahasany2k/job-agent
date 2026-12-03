"""Gemini multimodal JSON extraction via google-genai."""
from __future__ import annotations

from typing import Iterable

from . import llm, settings

FALLBACK_MODEL = "gemini-flash-lite-latest"
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024


class GeminiError(Exception):
    """Base error for Gemini extraction failures."""


class GeminiUnavailable(GeminiError):
    """Raised when GEMINI_API_KEY or google-genai is unavailable."""


def detect_image_mime(data: bytes) -> str | None:
    """Detect PNG, JPEG, or WebP MIME type from magic bytes."""
    if not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def extract_json(prompt: str, schema_hint: str, images: Iterable[bytes] = ()) -> dict:
    """Call Gemini vision model with text prompt + up to 4 images (<= 5 MB each), returning a parsed JSON dict."""
    api_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    if not api_key:
        raise GeminiUnavailable("GEMINI_API_KEY is not configured")

    try:
        from google import genai
        from google.genai import types
    except ImportError as e:
        raise GeminiUnavailable(f"google.genai package unavailable: {e}") from e

    image_parts = []
    for raw in images or ():
        if not isinstance(raw, (bytes, bytearray)):
            continue
        buf = bytes(raw)
        if not buf or len(buf) > MAX_IMAGE_BYTES:
            continue
        mime = detect_image_mime(buf)
        if mime is None:
            continue
        image_parts.append(types.Part.from_bytes(data=buf, mime_type=mime))
        if len(image_parts) >= MAX_IMAGES:
            break

    full_prompt = f"{prompt}\n\nReturn ONE JSON object matching this schema:\n{schema_hint}"
    contents = [full_prompt, *image_parts]
    model = getattr(settings, "GEMINI_VISION_MODEL", FALLBACK_MODEL) or FALLBACK_MODEL
    models = [model] + ([FALLBACK_MODEL] if model != FALLBACK_MODEL else [])

    client = genai.Client(api_key=api_key)
    response, errors = None, []
    for m in models:  # busy (503/429) or retired (404) model -> one try on the lighter alias
        try:
            response = client.models.generate_content(
                model=m,
                contents=contents,
                config={"response_mime_type": "application/json"},
            )
            break
        except Exception as e:
            errors.append(f"{m}: {e}")
            if not any(code in str(e) for code in ("503", "429", "404", "UNAVAILABLE", "NOT_FOUND")):
                break
    if response is None:
        raise GeminiError("Gemini request failed: " + " | ".join(errors)[:600])

    text = getattr(response, "text", None) or ""
    try:
        return llm._extract_json(text)
    except llm.LLMError as e:
        raise GeminiError(str(e)) from e


def search_json(prompt: str, schema_hint: str) -> dict:
    """Gemini with Google Search grounding; returns a parsed JSON dict. Raises GeminiError/GeminiUnavailable."""
    api_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    if not api_key:
        raise GeminiUnavailable("GEMINI_API_KEY is not configured")
    try:
        from google import genai
        from google.genai import types
    except ImportError as e:
        raise GeminiUnavailable(f"google.genai package unavailable: {e}") from e
    full_prompt = f"{prompt}\n\nAnswer with ONE JSON object only (no prose) matching this schema:\n{schema_hint}"
    model = getattr(settings, "GEMINI_VISION_MODEL", FALLBACK_MODEL) or FALLBACK_MODEL
    models = [model] + ([FALLBACK_MODEL] if model != FALLBACK_MODEL else [])
    client = genai.Client(api_key=api_key)
    cfg = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
    errors = []
    for m in models:
        try:
            response = client.models.generate_content(model=m, contents=full_prompt, config=cfg)
            return llm._extract_json(getattr(response, "text", None) or "")
        except llm.LLMError as e:
            errors.append(f"{m}: {e}")
        except Exception as e:
            errors.append(f"{m}: {e}")
            if not any(code in str(e) for code in ("503", "429", "404", "UNAVAILABLE", "NOT_FOUND")):
                break
    raise GeminiError("Gemini search failed: " + " | ".join(errors)[:600])
