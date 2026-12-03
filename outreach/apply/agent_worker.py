"""Isolated browser-use agent worker (separate process; never imports the outreach package, so .env is never loaded).

Launched by agent_apply as `python -I <this file>` with a minimal env and a fresh temp cwd.
Protocol (one JSON object per line, UTF-8):
  stdin  line 1 : {"task", "cdp_url", "model", "api_key", "max_steps", "timeout_s"}   (key/task only here, never env/argv)
  stdout        : {"type": "action", "id": n, "name": "upload_cv"|"report_unanswered", "args": {...}}
  stdin  reply  : {"type": "action_result", "id": n, "result": "..."}
  stdout last   : {"type": "result", "status", "output", "error", "quota_error", "steps", "text", "step_log"}

H3 (tool exclusions): browser-use 1.0.5 has no built-in actions to exclude. Tools(exclude_actions=...) raises
("there are no built-in actions to exclude: the model acts in Python"). The model's tools are exactly: the mandatory
`python` REPL (the only way it drives the browser, and it also gives shell/file access as this OS user: cannot be
removed), the built-in `finish`, and our two actions. web_search is kept off (web_search=False). Mitigations: no
secrets in this process (env/argv/cwd), browser blocks linkedin.com, the parent's page gate + network lock.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from contextlib import asynccontextmanager

ALLOWED_ACTIONS = ("upload_cv", "report_unanswered")


def is_quota_exception(exc: BaseException) -> bool:
    """True only for a real model-API quota/rate-limit error object (by type / HTTP status), never by text."""
    try:
        from pydantic_ai.exceptions import ModelHTTPError, ModelQuotaExceededError, ModelRateLimitError

        if isinstance(exc, (ModelRateLimitError, ModelQuotaExceededError)):
            return True
        if isinstance(exc, ModelHTTPError) and getattr(exc, "status_code", None) == 429:
            return True
    except ImportError:
        pass
    try:
        from google.genai.errors import APIError

        if isinstance(exc, APIError) and (getattr(exc, "code", None) == 429 or getattr(exc, "status", None) == "RESOURCE_EXHAUSTED"):
            return True
    except ImportError:
        pass
    return False


class _Proto:
    def __init__(self, out, inp) -> None:
        self._out, self._in = out, inp
        self._lock = threading.Lock()
        self._n = 0

    def send(self, obj: dict) -> None:
        with self._lock:
            self._out.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            self._out.flush()

    def call(self, name: str, args: dict) -> str:
        with self._lock:
            self._n += 1
            n = self._n
            self._out.write(json.dumps({"type": "action", "id": n, "name": name, "args": args}, default=str) + "\n")
            self._out.flush()
            line = self._in.readline()
        if not line:
            return "error: parent closed"
        reply = json.loads(line)
        return str(reply.get("result") if reply.get("id") == n else "error: protocol")


def build_tools(call):
    from browser_use import Tools

    tools = Tools()

    def upload_cv() -> str:
        return call("upload_cv", {})

    def report_unanswered(questions: list[dict]) -> str:
        return call("report_unanswered", {"questions": questions})

    tools.action("Upload the candidate's CV/resume file into the form's CV/resume file input(s). No arguments.")(upload_cv)
    tools.action(
        "Report required questions you cannot answer from the provided answers: a list of objects with keys "
        "question, field_type, options. Then call finish with status needs_you."
    )(report_unanswered)
    return tools


def run(cfg: dict, proto: _Proto) -> dict:
    from typing import Literal

    from browser_use import Agent, Browser, ChatGoogle
    from pydantic import BaseModel
    from pydantic_ai.models.wrapper import WrapperModel

    seen: dict = {"quota": False, "errors": []}

    def note(exc: BaseException) -> None:
        seen["errors"].append(type(exc).__name__)
        if is_quota_exception(exc):
            seen["quota"] = True

    class QuotaSpy(WrapperModel):  # records the real exception type of model API calls (browser-use swallows it)
        async def request(self, *a, **k):
            try:
                return await super().request(*a, **k)
            except BaseException as exc:
                note(exc)
                raise

        @asynccontextmanager
        async def request_stream(self, *a, **k):
            try:
                async with super().request_stream(*a, **k) as s:
                    yield s
            except BaseException as exc:
                note(exc)
                raise

    class AgentFinish(BaseModel):
        status: Literal["filled", "needs_you", "failed"]
        reason: str = ""

    model = QuotaSpy(ChatGoogle(cfg["model"], api_key=cfg["api_key"]).pydantic_model())
    agent = Agent(
        cfg["task"],
        llm=model,
        browser=Browser(cdp_url=cfg["cdp_url"], keep_alive=True, prohibited_domains=["linkedin.com", "*.linkedin.com"]),
        tools=build_tools(proto.call),
        output_model_schema=AgentFinish,
        judge=False,
        web_search=False,
        workspace=os.getcwd(),
    )
    history = asyncio.run(agent.run(max_steps=int(cfg["max_steps"]), timeout=float(cfg["timeout_s"])))
    out = history.structured_output
    if hasattr(out, "model_dump"):
        out = out.model_dump()
    return {
        "status": history.status,
        "output": out,
        "error": history.error,
        "quota_error": bool(seen["quota"]),
        "steps": history.steps,
        "text": (history.text or "")[:2000],
        "step_log": {"model_errors": seen["errors"][:20], "steps": history.steps, "duration_s": history.duration_s},
    }


def main() -> int:
    # protocol stream = a private dup of fd 1; fd 1 itself is pointed at stderr so stray prints cannot corrupt it
    proto_out = os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    inp = sys.stdin
    try:
        inp.reconfigure(encoding="utf-8")
    except Exception:
        pass
    proto = _Proto(proto_out, inp)
    cfg = json.loads(inp.readline() or "{}")
    try:
        result = run(cfg, proto)
    except BaseException as exc:  # the parent decides; report the type, never the key
        result = {"status": "error", "output": None, "error": f"{type(exc).__name__}: {exc}"[:500],
                  "quota_error": is_quota_exception(exc), "steps": 0, "text": "", "step_log": {}}
    proto.send({"type": "result", **result})
    return 0


if __name__ == "__main__":
    sys.exit(main())
