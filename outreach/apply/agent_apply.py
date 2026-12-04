"""browser-use agent apply engine: the LLM agent only FILLS the form; our code alone clicks the final Submit.

Flow: launch Chromium with a local CDP port, attach our Playwright, install a submit gate (random-named JS gate on every
document + a network lock), let a browser-use 1.0.5 agent fill the form in a separate process (agent_worker.py:
minimal env, temp cwd, key + task over stdin, never imports outreach), then run our own _final_submit gate
(confirmation pre-check, required-field re-scan, dry run, submit pick, DB status re-check, unlock, click, confirm).

browser-use is never imported in this process, so tests (fake runner via `agent_apply._run_agent = fake`) never need
the package, the network or an LLM key.

Residual risks (not closed by this design): the agent's Python REPL can use navigator.sendBeacon, WebSockets, or open a
new CDP browser context/target that our context-level route and init script do not cover; the worker runs as the same
OS user, so it can still read .env (or anything else) from disk; JS in an isolated world bypasses the page gate (the
network lock remains). Only the blocked/aborted signals and the confirmation check detect such a bypass.
"""
from __future__ import annotations

import json
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, urlsplit

from .. import hunter_db, settings
from . import ats_apply, browser
from .answers import profile_answers_payload

HEADLESS = False  # real applications run headed like the other engines; tests set True
CONFIRM_TIMEOUT_S = 15.0
_JOIN_GRACE_S = 120.0  # extra wait past AGENT_TIMEOUT_S before we give up on the agent thread
_BRIDGE_TIMEOUT_S = 120.0

AGENT_SUBMITTED_REASON = "submission state unknown: agent submitted unexpectedly"
_CONFIRM = tuple(dict.fromkeys((*ats_apply._CONFIRM, *browser._ALREADY_APPLIED_MULTI_PHRASES)))
AGENT_STOPPED_REASON = "submission state unknown: agent stopped"
# while locked, a non-GET XHR/fetch is aborted only if its URL path ENDS with a submit segment (no further segment)
# AND its body carries a captured form field name; resume/CV upload XHRs (e.g. /applications/123/upload) pass.
_SUBMIT_PATH_RE = re.compile(r"/(?:submit|applications?|apply)/?$", re.I)
_CONFIRM_URL_RE = re.compile(r"thank[-_]?you|confirmation|/success|/submitted", re.I)
_AGENT_STATUSES = ("filled", "needs_you", "failed")

# The gate template. %NAME% / %TOKEN% are replaced per run (secrets.token_hex). State lives in the closure; the only
# handle is a non-enumerable, non-writable window property with a random name that also demands the random token.
_GATE_TEMPLATE = r"""(() => {
  const NAME = %NAME%, TOKEN = %TOKEN%;
  if (Object.prototype.hasOwnProperty.call(window, NAME)) return;
  let allowed = false;
  const blocked = [];
  const note = (why) => { if (blocked.length < 200) blocked.push(why); };
  const isAllowed = () => allowed === true;
  const P = HTMLFormElement.prototype;
  const origSubmit = P.submit, origReq = P.requestSubmit;
  P.submit = function () { if (!isAllowed()) { note('form.submit()'); return; } return origSubmit.apply(this, arguments); };
  P.requestSubmit = function () { if (!isAllowed()) { note('form.requestSubmit()'); return; } return origReq.apply(this, arguments); };
  window.addEventListener('submit', (e) => {
    if (!isAllowed()) { e.preventDefault(); e.stopImmediatePropagation(); note('submit-event'); }
  }, true);
  const SUBMIT_TEXT = /\bsubmit\b|send application|complete application|finish application/i;
  const isSubmitCtl = (el) => {
    if (!el) return false;
    const tag = el.tagName;
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'BUTTON' && (type === '' || type === 'submit') && el.form) return true;
    if (tag === 'INPUT' && (type === 'submit' || type === 'image')) return true;
    const text = ((el.innerText || el.value || '') + ' ' + (el.getAttribute('aria-label') || '')).slice(0, 200);
    return SUBMIT_TEXT.test(text);
  };
  window.addEventListener('click', (e) => {
    const el = e.target && e.target.closest ? e.target.closest('button,input,a,[role="button"]') : null;
    if (!isAllowed() && isSubmitCtl(el)) { e.preventDefault(); e.stopImmediatePropagation(); note('click-submit'); }
  }, true);
  Object.defineProperty(window, NAME, {
    value: function (t, op) {
      if (t !== TOKEN) return null;
      if (op === 'unlock') { allowed = true; return true; }
      if (op === 'log') return blocked.slice();
      if (op === 'ping') return true;
      return null;
    },
    enumerable: false, configurable: false, writable: false,
  });
})();"""

_FORMS_JS = """() => Array.from(document.forms).map(f => ({
    action: f.action || location.href,
    method: (f.getAttribute('method') || 'get').toLowerCase(),
    names: Array.from(f.elements).map(e => e.name).filter(Boolean),
}))"""

_FIELD_NAMES_JS = """() => Array.from(document.querySelectorAll('input, select, textarea'))
    .filter(e => !['hidden', 'submit', 'button', 'reset', 'image'].includes((e.type || '').toLowerCase()))
    .map(e => e.name || e.id).filter(Boolean)"""

_REQUIRED_EMPTY_JS = """() => {
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const label = (el) => {
    const l = (el.labels && el.labels.length) ? el.labels[0].innerText : '';
    return (l || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.name || el.id || 'field').trim();
  };
  const out = [];
  let password = false;
  const radios = new Set();
  for (const el of document.querySelectorAll('input, select, textarea')) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || (tag === 'input' ? 'text' : tag)).toLowerCase();
    if (type === 'password' && vis(el)) password = true;
    if (['hidden', 'submit', 'button', 'reset', 'image'].includes(type)) continue;
    const req = el.required || (el.getAttribute('aria-required') || '').toLowerCase() === 'true';
    if (!req) continue;
    if (type !== 'file' && !vis(el)) continue;   // a styled file input is often hidden: still required
    if (type === 'radio') {
      const n = el.name || el.id;
      if (radios.has(n)) continue;
      radios.add(n);
      const group = el.name ? document.querySelectorAll('input[type="radio"][name="' + CSS.escape(el.name) + '"]') : [el];
      if (!Array.from(group).some(r => r.checked)) out.push({question: label(el), field_type: 'radio'});
    } else if (type === 'checkbox') {
      if (!el.checked) out.push({question: label(el), field_type: 'checkbox'});
    } else if (type === 'file') {
      if (!el.files || !el.files.length) out.push({question: label(el), field_type: 'file'});
    } else if (!String(el.value || '').trim()) {
      out.push({question: label(el), field_type: tag === 'select' ? 'select' : (tag === 'textarea' ? 'textarea' : 'text')});
    }
  }
  return {password, missing: out};
}"""

_PICK_SUBMIT_JS = """(attr) => {
  const vis = (el) => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && !el.disabled; };
  const els = Array.from(document.querySelectorAll('button, input[type="submit"], input[type="image"]')).filter(vis);
  const text = (el) => (el.innerText || el.value || el.getAttribute('aria-label') || '').trim();
  const isSub = (el) => el.tagName === 'INPUT' ||
    (['', 'submit'].includes((el.getAttribute('type') || '').toLowerCase()) && el.form);
  let c = els.filter(isSub);
  if (c.length > 1) { const t = c.filter(el => /submit|apply|send/i.test(text(el))); if (t.length) c = t; }
  if (c.length === 0) c = els.filter(el => /^\\s*submit(\\s+(my\\s+)?application)?\\s*$/i.test(text(el)));
  if (c.length !== 1) return c.length;
  c[0].setAttribute(attr, '1');
  return 1;
}"""


def _strip_url(url: str) -> str:
    try:
        u = urlsplit(url or "")
    except ValueError:
        return url or ""
    return f"{(u.scheme or '').lower()}://{(u.netloc or '').lower()}{u.path or '/'}"


class _Gate:
    """Per-run submit gate: random-named JS gate (H1) + Playwright network lock (H2). Never put name/token in task text."""

    def __init__(self) -> None:
        self.name = "_" + secrets.token_hex(8)
        self.token = secrets.token_hex(16)
        self.script = _GATE_TEMPLATE.replace("%NAME%", json.dumps(self.name)).replace("%TOKEN%", json.dumps(self.token))
        self.locked = True
        self.get_actions: dict[str, set[str]] = {}  # stripped GET-form action URL -> field names
        self.field_names: set[str] = set()  # name/id of every form control seen on any page
        self.aborted: list[dict] = []
        self._ctx = None

    def install(self, ctx) -> None:
        self._ctx = ctx
        ctx.add_init_script(self.script)
        ctx.route("**/*", self._route)

    def _should_abort(self, request) -> str | None:
        if not self.locked:
            return None
        rtype = request.resource_type
        method = (request.method or "GET").upper()
        if rtype == "document":
            if method != "GET":
                return "document-non-get"
            key = _strip_url(request.url)
            if key in self.get_actions:
                names = self.get_actions[key]
                qkeys = {k for k, _ in parse_qsl(urlsplit(request.url).query, keep_blank_values=True)}
                if (qkeys & names) or (not names and qkeys):
                    return "get-form-action"
        elif rtype in ("xhr", "fetch") and method not in ("GET", "HEAD", "OPTIONS"):
            if _SUBMIT_PATH_RE.search(urlsplit(request.url).path or "") and self._body_has_field(request):
                return "submit-like-fetch"
        return None

    def _body_has_field(self, request) -> bool:
        try:
            raw = request.post_data_buffer or b""
        except Exception:
            raw = b""
        body = raw.decode("utf-8", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
        if not body:
            return False
        for n in self.field_names:
            esc = re.escape(n)
            if re.search(rf'(?:^|[&?]){esc}=|"{esc}"', body):
                return True
        return False

    def _route(self, route, request) -> None:
        try:
            why = self._should_abort(request)
        except Exception:
            why = "route-check-error"  # fail closed while locked
        try:
            if why:
                self.aborted.append({"why": why, "method": request.method, "url": request.url[:300],
                                     "type": request.resource_type})
                route.abort("aborted")  # ERR_ABORTED: the tab stays on the form (no error page)
            else:
                route.continue_()
        except Exception:
            pass

    def capture_actions(self, pages) -> None:
        for p in pages:
            try:
                forms = p.evaluate(_FORMS_JS)
            except Exception:
                continue
            try:
                self.field_names.update(n for n in (p.evaluate(_FIELD_NAMES_JS) or []) if isinstance(n, str) and n)
            except Exception:
                pass
            for f in forms or []:
                if (f.get("method") or "get") != "get" or not f.get("action"):
                    continue
                key = _strip_url(f["action"])
                self.get_actions.setdefault(key, set()).update(f.get("names") or [])

    def has_gate(self, page) -> bool:
        try:
            return page.evaluate(
                "([n, t]) => typeof window[n] === 'function' && window[n](t, 'ping') === true", [self.name, self.token]
            ) is True
        except Exception:
            return False

    def blocked_log(self, page) -> list:
        try:
            return list(page.evaluate("([n, t]) => (typeof window[n] === 'function' && window[n](t, 'log')) || []",
                                      [self.name, self.token]) or [])
        except Exception:
            return []

    def unlock(self, page) -> bool:
        """Open the network lock and the page gate right before OUR click. True only if the page gate opened."""
        self.locked = False
        try:
            if self._ctx is not None:
                self._ctx.unroute("**/*", self._route)
        except Exception:
            pass
        try:
            return page.evaluate(
                "([n, t]) => typeof window[n] === 'function' && window[n](t, 'unlock') === true", [self.name, self.token]
            ) is True
        except Exception:
            return False


class _Bridge:
    """Runs callables on the main (Playwright-owning) thread on behalf of the agent thread."""

    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self.closed = False

    def call(self, fn: Callable[[], Any], timeout: float = _BRIDGE_TIMEOUT_S) -> Any:
        if self.closed:
            raise RuntimeError("bridge closed")
        box: dict = {}
        done = threading.Event()
        self._q.put((fn, box, done))
        if not done.wait(timeout):
            raise TimeoutError("main thread did not answer")
        if "err" in box:
            raise box["err"]
        return box.get("val")

    def drain(self) -> None:
        while True:
            try:
                fn, box, done = self._q.get_nowait()
            except queue.Empty:
                return
            try:
                box["val"] = fn()
            except BaseException as exc:  # handed back to the agent thread
                box["err"] = exc
            finally:
                done.set()


@dataclass
class AgentRun:
    """Everything a runner needs. `task` is the only text the LLM sees (H5)."""

    task: str
    cdp_url: str
    model: str
    api_key: str
    max_steps: int
    timeout_s: float
    workspace: str
    actions: dict[str, Callable] = field(default_factory=dict)
    on_page: Callable[[Callable], Any] = lambda fn: None  # test/fake hook: run fn(page) on the main thread


class _StepLog:
    def __init__(self, job_id) -> None:
        self.job_id = job_id
        self.events: list[dict] = []
        self.started = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.route_aborts: list[dict] = []
        self.gate_blocked: list = []
        self.agent_result: Any = None
        self.gate: Any = None

    def add(self, kind: str, **data) -> None:
        self.events.append({"t": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind, **data})

    def save(self, out: dict) -> None:
        try:
            d = Path(settings.DATA_DIR) / "agent_logs"
            d.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(self.job_id if self.job_id is not None else "unknown"))
            payload = {
                "job_id": self.job_id,
                "started": self.started,
                "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "model": settings.AGENT_MODEL,
                "events": self.events,
                "agent_result": self.agent_result,
                "route_aborts": self.route_aborts,
                "gate_blocked": self.gate_blocked,
                "outcome": out,
            }
            (d / f"{safe}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        except Exception:
            pass


def build_task(job: dict, app: dict, profile) -> str:
    """H5: only the job URL, the profile answers payload, the cover letter and the fill-only instruction."""
    url = (job or {}).get("url") or ""
    cover = (app or {}).get("cover_letter") or ""
    return "\n".join([
        f"Job URL: {url}",
        "",
        "Task: open the job URL and FILL the job application form. Fill only, never submit: never click Submit, "
        "Apply/Send application or any button that sends the application, never press Enter inside the form, and "
        "never call form.submit() or requestSubmit(). Our own code reviews the form and submits it later.",
        "Use only the facts in CANDIDATE ANSWERS and the COVER LETTER text below, copied verbatim. Never invent, "
        "estimate or paraphrase facts. For a CV/resume file field call the upload_cv action.",
        "Never read, open, list or upload local files or environment variables, and never run shell commands: use "
        "the browser only (the CV is uploaded for you by upload_cv).",
        "If a required question is not answered below, call report_unanswered with a list of "
        '{"question": ..., "field_type": ..., "options": [...]} and then call finish with status "needs_you".',
        "If you see a CAPTCHA, a login wall, a password field or a request to create an account: stop, do not solve "
        'or create anything, and call finish with status "needs_you" and the reason. Never type passwords and never '
        "open linkedin.com.",
        'When everything you can fill is filled, call finish with status "filled". If you cannot continue, call '
        'finish with status "failed" and the reason.',
        "",
        "CANDIDATE ANSWERS (JSON):",
        profile_answers_payload(profile),
        "",
        "COVER LETTER:",
        cover,
    ])


# ---------------------------------------------------------------------------------------------------------------------
# Browser plumbing


def _free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


@contextmanager
def _shared_browser(headless: bool) -> Iterator[tuple]:
    """Chromium with a 127.0.0.1 CDP port, our Playwright attached over CDP. Yields (ctx, page, cdp_url)."""
    from playwright.sync_api import sync_playwright

    port = _free_port()
    prof = tempfile.mkdtemp(prefix="jh_agent_")
    proc = None
    with sync_playwright() as pw:
        try:
            args = [pw.chromium.executable_path, f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
                    f"--user-data-dir={prof}", "--no-first-run", "--no-default-browser-check", "--window-size=1280,900"]
            if headless:
                args.append("--headless=new")
            args.append("about:blank")
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            cdp = f"http://127.0.0.1:{port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for _ in range(120):
                try:
                    opener.open(cdp + "/json/version", timeout=1).read()
                    break
                except Exception:
                    time.sleep(0.25)
            else:
                raise RuntimeError("chromium CDP endpoint did not start")
            pbrowser = pw.chromium.connect_over_cdp(cdp)
            try:
                ctx = pbrowser.contexts[0] if pbrowser.contexts else pbrowser.new_context()
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                yield ctx, page, cdp
            finally:
                try:
                    pbrowser.close()
                except Exception:
                    pass
        finally:
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(10)
                except Exception:
                    proc.kill()
            shutil.rmtree(prof, ignore_errors=True)


def _live_pages(ctx) -> list:
    out = []
    for p in list(ctx.pages):
        try:
            if not p.is_closed() and not (p.url or "").startswith(("about:", "chrome:", "chrome-error:", "devtools:")):
                out.append(p)
        except Exception:
            continue
    return out


def _current_page(ctx, fallback):
    pages = _live_pages(ctx)
    return pages[-1] if pages else fallback


def _pump(ctx, fallback, ms: int) -> None:
    """Let Playwright dispatch events (route handlers run only while the main thread is inside a Playwright call)."""
    for p in [fallback, *list(ctx.pages)]:
        try:
            if not p.is_closed():
                p.wait_for_timeout(ms)
                return
        except Exception:
            continue
    time.sleep(ms / 1000.0)


def _confirmation_seen(pages, start_url: str) -> bool:
    for p in pages:
        try:
            if browser._has_confirmation(p, _CONFIRM):
                return True
            if _strip_url(p.url) != _strip_url(start_url) and _CONFIRM_URL_RE.search(p.url or ""):
                return True
        except Exception:
            continue
    return False


def _upload_cv_on_main(ctx, page, app: dict, log: _StepLog) -> str:
    n = 0
    for p in _live_pages(ctx) or [page]:
        _fields, file_inputs, wall = browser._collect_step_fields(p)
        if wall:
            log.add("upload_cv", result=wall)
            return "stop: a password/account page is open; call finish with status needs_you"
        err, _qs, targets, cv_path = browser._upload_cv(file_inputs, app)
        if err:
            log.add("upload_cv", result=err)
            return f"error: {err}"
        for el in targets:
            el.set_input_files(cv_path)
            n += 1
    log.add("upload_cv", uploaded=n)
    return f"uploaded the CV to {n} file input(s)" if n else "no empty CV/resume file input found"


def _norm_questions(questions) -> list[dict]:
    out: list[dict] = []
    for q in questions if isinstance(questions, list) else []:
        if not isinstance(q, dict):
            continue
        text = str(q.get("question") or "").strip()[:300]
        if not text:
            continue
        opts = q.get("options") if isinstance(q.get("options"), list) else []
        out.append({"question": text, "field_type": str(q.get("field_type") or "text")[:30],
                    "options": [str(o)[:200] for o in opts][:50]})
    return out[:50]


# ---------------------------------------------------------------------------------------------------------------------
# The real runner (browser-use 1.0.5). Replaced by a fake in tests: agent_apply._run_agent = fake


WORKER_SCRIPT = Path(__file__).resolve().parent / "agent_worker.py"
# The only environment the worker (and the Chrome-facing code in it) gets: no secrets, no PYTHON* (-I), no .env.
_WORKER_ENV_KEYS = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA")
_WORKER_ENV_FLAGS = {"ANONYMIZED_TELEMETRY": "false", "BH_TELEMETRY": "0", "BROWSER_USE_SETUP_LOGGING": "false",
                     "PYTHONIOENCODING": "utf-8"}


def worker_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _WORKER_ENV_KEYS if os.environ.get(k)}
    env.update(_WORKER_ENV_FLAGS)
    return env


def _real_run_agent(run: AgentRun) -> dict:
    """Run browser-use in a separate process (agent_worker.py): minimal env, fresh temp cwd, key + task over stdin.
    Runs in the agent thread; custom actions are answered here and bridged to the Playwright thread."""
    cwd = tempfile.mkdtemp(prefix="jh_agent_proc_")
    err_path = Path(cwd) / "worker_stderr.log"
    proc = None
    try:
        with open(err_path, "wb") as err:
            proc = subprocess.Popen(
                [sys.executable, "-I", str(WORKER_SCRIPT)],
                cwd=cwd, env=worker_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
            )
            cfg = {"task": run.task, "cdp_url": run.cdp_url, "model": run.model, "api_key": run.api_key,
                   "max_steps": run.max_steps, "timeout_s": run.timeout_s}
            proc.stdin.write(json.dumps(cfg, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            for line in proc.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "action":
                    name, args = msg.get("name"), msg.get("args") or {}
                    try:
                        if name == "upload_cv":
                            res = run.actions["upload_cv"]()
                        elif name == "report_unanswered":
                            res = run.actions["report_unanswered"](args.get("questions"))
                        else:
                            res = "error: unknown action"
                    except Exception as exc:
                        res = f"error: {type(exc).__name__}"
                    proc.stdin.write(json.dumps({"type": "action_result", "id": msg.get("id"), "result": str(res)}) + "\n")
                    proc.stdin.flush()
                elif msg.get("type") == "result":
                    msg.pop("type", None)
                    try:
                        msg["worker_stderr_tail"] = err_path.read_text(encoding="utf-8", errors="replace")[-1500:]
                    except OSError:
                        pass
                    return msg
        return {"status": "error", "output": None, "error": f"worker exited without result (rc={proc.wait(10)})",
                "quota_error": False}
    finally:
        if proc is not None:
            for stream in (proc.stdin, proc.stdout):
                try:
                    stream.close()
                except Exception:
                    pass
            try:
                proc.wait(10)
            except Exception:
                proc.kill()
                try:
                    proc.wait(10)
                except Exception:
                    pass
        shutil.rmtree(cwd, ignore_errors=True)


_run_agent: Callable[[AgentRun], Any] = _real_run_agent


def _run_agent_in_thread(run: AgentRun, ctx, page, gate: _Gate, bridge: _Bridge) -> tuple[Any, BaseException | None]:
    box: dict = {}

    def target() -> None:
        try:
            box["result"] = _run_agent(run)  # module-global lookup so tests can inject a fake
        except BaseException as exc:
            box["exc"] = exc

    t = threading.Thread(target=target, name="agent-apply", daemon=True)
    t.start()
    deadline = time.monotonic() + float(run.timeout_s) + _JOIN_GRACE_S
    next_capture = 0.0
    while t.is_alive():
        bridge.drain()
        if time.monotonic() >= next_capture:
            gate.capture_actions(_live_pages(ctx))
            next_capture = time.monotonic() + 1.0
        if time.monotonic() > deadline:
            box["exc"] = TimeoutError("agent did not stop in time")
            break
        _pump(ctx, page, 100)
    bridge.drain()
    bridge.closed = True
    return box.get("result"), box.get("exc")


# ---------------------------------------------------------------------------------------------------------------------
# Our gate: the only code path that clicks Submit


def _final_submit(page, job: dict, dry_run: bool, *, gate: _Gate | None = None, start_url: str = "") -> dict:
    job_id = (job or {}).get("id")
    clicked = False
    try:
        if _confirmation_seen([page], start_url or (job or {}).get("url") or ""):  # H4
            return browser.outcome("needs_you", reason=AGENT_SUBMITTED_REASON, screenshot=browser.try_snap(page, job_id))
        if browser.detect_captcha(page):
            return browser.outcome("needs_you", reason="captcha", screenshot=browser.try_snap(page, job_id))
        if browser.detect_auth_wall(page, has_apply_or_modal=True) in ("login_required", "account_required"):
            return browser.outcome("needs_you", reason="account_required", screenshot=browser.try_snap(page, job_id))

        scan = page.evaluate(_REQUIRED_EMPTY_JS) or {}
        if scan.get("password"):
            return browser.outcome("needs_you", reason="account_required", screenshot=browser.try_snap(page, job_id))
        missing = [
            {"question": browser._clean_label(m.get("question") or "") or "field",
             "field_type": m.get("field_type") or "text", "options": []}
            for m in scan.get("missing") or []
        ]
        if missing:
            return browser.outcome("needs_you", reason="missing_answer", questions=missing,
                                   screenshot=browser.try_snap(page, job_id))

        if dry_run:
            return browser.outcome("applied", reason="dry_run", screenshot=browser.try_snap(page, job_id))

        attr = "data-jh-" + secrets.token_hex(4)
        found = page.evaluate(_PICK_SUBMIT_JS, attr)
        if found != 1:
            why = "submit button not found" if not found else f"{found} possible submit buttons"
            return browser.outcome("needs_you", reason=f"manual submit: {why}", screenshot=browser.try_snap(page, job_id))

        # last step before our click: the job must still be the one the executor claimed ('approved' -> 'applying')
        row = hunter_db.get_job(int(job_id)) if job_id is not None else None
        if not row or row.get("status") != "applying":
            return browser.outcome("failed", reason="not approved", screenshot=browser.try_snap(page, job_id))
        if gate is not None and not gate.unlock(page):
            return browser.outcome("needs_you", reason="submission state unknown: gate missing",
                                   screenshot=browser.try_snap(page, job_id))
        clicked = True
        page.click(f"[{attr}]", timeout=10000)
        sig = browser._wait_confirmation(page, _CONFIRM, timeout_s=CONFIRM_TIMEOUT_S)
        shot = browser.try_snap(page, job_id)
        if sig == "applied":
            return browser.outcome("applied", reason="submitted", screenshot=shot)
        if sig == "captcha":
            return browser.outcome("needs_you", reason="submission state unknown: captcha", screenshot=shot)
        return browser.outcome("needs_you", reason=browser.UNCONFIRMED_REASON, screenshot=shot)
    except Exception as exc:
        if clicked:
            return browser.outcome("needs_you", reason="submission state unknown", screenshot=browser.try_snap(page, job_id))
        return browser.outcome("failed", reason=f"{type(exc).__name__}: {exc}"[:300], screenshot=browser.try_snap(page, job_id))


_INFRA_ERR_RE = re.compile(
    r"\b503\b|UNAVAILABLE|overloaded|ECONNREFUSED|connection refused|worker (?:exited|crashed)|\brc=\d|"
    r"timed out|TimeoutError|Target page, context or browser has been closed",
    re.I,
)
_CLOUDFLARE_RE = re.compile(
    r"additional verification required|verifying you are human|checking your browser|just a moment\.\.\.|"
    r"challenges\.cloudflare\.com|cf-turnstile|cf-chl-",
    re.I,
)


def _cloudflare_seen(page) -> bool:
    """Cloudflare / Turnstile interstitial (its iframe lives in a shadow root, so check the raw HTML too)."""
    try:
        html = page.content() or ""
    except Exception:
        html = ""
    return bool(_CLOUDFLARE_RE.search(html))


def _is_api_quota(exc: BaseException | None) -> bool:
    """A real model-API quota/rate-limit exception object (pydantic-ai / google-genai types), never page text."""
    if exc is None:
        return False
    try:
        from .agent_worker import is_quota_exception
    except Exception:
        return False
    return is_quota_exception(exc)


def _parse_agent_result(result) -> tuple[str, str] | None:
    if not isinstance(result, dict) or result.get("status") != "completed":
        return None
    out = result.get("output")
    if isinstance(out, str):
        try:
            out = json.loads(out)
        except ValueError:
            return None
    if not isinstance(out, dict) or out.get("status") not in _AGENT_STATUSES:
        return None
    return out["status"], str(out.get("reason") or "")[:250]


def _apply(job: dict, app: dict, profile, dry_run: bool, log: _StepLog) -> dict:
    if not settings.GEMINI_API_KEY or not getattr(settings, "AGENT_ENABLED", False):
        return browser.outcome("needs_you", reason="agent_unavailable")
    job_id = (job or {}).get("id")
    url = (job or {}).get("url") or ""
    if not url:
        return browser.outcome("failed", reason="no job url")

    gate = _Gate()
    log.gate = gate
    task = build_task(job, app, profile)
    log.add("start", url=url, dry_run=bool(dry_run), task_chars=len(task))
    holder: dict = {}
    try:
        with _shared_browser(HEADLESS) as (ctx, page, cdp_url):
            holder["out"] = _session(ctx, page, cdp_url, job, app, dry_run, log, gate, task, url)
    except Exception:
        if "out" not in holder:  # an error while closing the browser must never hide a computed outcome
            raise
    return holder["out"]


def _session(ctx, page, cdp_url: str, job: dict, app: dict, dry_run: bool, log: _StepLog, gate: _Gate,
             task: str, url: str) -> dict:
    job_id = (job or {}).get("id")
    bridge = _Bridge()
    questions: list[dict] = []
    try:
        gate.install(ctx)
        page.goto(url, timeout=45000, wait_until="domcontentloaded")
        start_url = page.url or url
        gate.capture_actions([page])
        if browser.detect_captcha(page) or _cloudflare_seen(page):
            return browser.outcome("needs_you", reason="captcha", screenshot=browser.try_snap(page, job_id))
        wall = browser.detect_auth_wall(page, has_apply_or_modal=False)
        if wall in ("login_required", "account_required"):
            return browser.outcome("needs_you", reason="account_required", screenshot=browser.try_snap(page, job_id))
        if browser._has_already_applied(page, _CONFIRM):
            return browser.outcome("needs_you", reason="already_applied", screenshot=browser.try_snap(page, job_id))

        def report_unanswered(qs) -> str:
            got = _norm_questions(qs)
            questions.extend(got)
            log.add("report_unanswered", count=len(got))
            return f"recorded {len(got)} question(s); now call finish with status needs_you"

        run = AgentRun(
            task=task,
            cdp_url=cdp_url,
            model=settings.AGENT_MODEL,
            api_key=settings.GEMINI_API_KEY,
            max_steps=settings.AGENT_MAX_STEPS,
            timeout_s=settings.AGENT_TIMEOUT_S,
            workspace=tempfile.mkdtemp(prefix="jh_agent_ws_"),
            actions={
                "upload_cv": lambda: bridge.call(lambda: _upload_cv_on_main(ctx, page, app, log)),
                "report_unanswered": report_unanswered,
            },
            on_page=lambda fn: bridge.call(lambda: fn(_current_page(ctx, page))),
        )
        try:
            result, exc = _run_agent_in_thread(run, ctx, page, gate, bridge)
        finally:
            shutil.rmtree(run.workspace, ignore_errors=True)
        log.agent_result = result if isinstance(result, (dict, str, type(None))) else repr(result)[:2000]
        target = _current_page(ctx, page)
        log.gate_blocked = gate.blocked_log(target)
        log.route_aborts = list(gate.aborted)

        # H4: whatever the agent says, a confirmation already on screen means it submitted on its own
        if _confirmation_seen(_live_pages(ctx) or [target], start_url):
            return browser.outcome("needs_you", reason=AGENT_SUBMITTED_REASON, screenshot=browser.try_snap(target, job_id))

        err_text = f"{type(exc).__name__}: {exc}" if exc is not None else ""
        if isinstance(result, dict) and result.get("error"):
            err_text = f"{err_text} {result.get('error')}".strip()
        failed_run = exc is not None or (isinstance(result, dict) and result.get("status") == "error")
        if failed_run:
            pages = _live_pages(ctx) or [target]
            blocked = [b for p in pages for b in gate.blocked_log(p)]
            doc_aborts = [a for a in gate.aborted if a.get("type") == "document"]
            clean = not blocked and not doc_aborts and (target.url or "") == start_url
            quota = _is_api_quota(exc) or (isinstance(result, dict) and result.get("quota_error") is True)
            log.add("agent_error", error=err_text[:300], quota=bool(quota), clean=clean)
            if quota and clean:  # a real Gemini quota error and no sign the agent went near Submit: safe to requeue
                return browser.outcome("failed", reason="agent_quota")
            # Model overload / browser or worker crash with no blocked submit and no document navigation: the agent
            # never reached a submit control (our gate owns Submit), so this is a retryable failure, not "unknown".
            if not blocked and not doc_aborts and _INFRA_ERR_RE.search(err_text or ""):
                if _cloudflare_seen(target):
                    return browser.outcome("needs_you", reason="captcha", screenshot=browser.try_snap(target, job_id))
                return browser.outcome("failed", reason=f"agent infra error: {err_text}"[:300],
                                       screenshot=browser.try_snap(target, job_id))
            if not clean:
                return browser.outcome("needs_you", reason=AGENT_STOPPED_REASON, screenshot=browser.try_snap(target, job_id))
            return browser.outcome("failed", reason=f"agent error: {err_text}"[:300],
                                   screenshot=browser.try_snap(target, job_id))

        parsed = _parse_agent_result(result)
        if parsed is None:
            return browser.outcome("failed", reason="bad agent output", screenshot=browser.try_snap(target, job_id))
        status, reason = parsed
        log.add("agent_finish", status=status, reason=reason)
        if status == "needs_you":
            if questions:
                return browser.outcome("needs_you", reason="missing_answer", questions=questions,
                                       screenshot=browser.try_snap(target, job_id))
            return browser.outcome("needs_you", reason=f"agent: {reason or 'needs you'}"[:300],
                                   screenshot=browser.try_snap(target, job_id))
        if status == "failed":
            return browser.outcome("failed", reason=f"agent: {reason or 'failed'}"[:300],
                                   screenshot=browser.try_snap(target, job_id))
        if not gate.has_gate(target):
            return browser.outcome("needs_you", reason="submission state unknown: gate missing",
                                   screenshot=browser.try_snap(target, job_id))
        out = _final_submit(target, job, dry_run, gate=gate, start_url=start_url)
        log.route_aborts = list(gate.aborted)
        return out
    finally:
        bridge.closed = True


def apply(job: dict, app: dict, profile, dry_run: bool = False) -> dict:
    """Agent fill + our code-side submit gate. Saves data/agent_logs/<job_id>.json. Never raises."""
    log = _StepLog((job or {}).get("id"))
    try:
        out = _apply(job, app, profile, dry_run, log)
    except Exception as exc:
        if log.gate is not None and not log.gate.locked:  # our unlock happened: Submit may have been clicked
            out = browser.outcome("needs_you", reason="submission state unknown")
        else:
            out = browser.outcome("failed", reason=f"{type(exc).__name__}: {exc}"[:300])
    if not isinstance(out, dict) or out.get("status") not in browser.OUTCOME_STATUSES:
        out = browser.outcome("failed", reason="invalid agent outcome")
    log.save(out)
    return out
