"""agent_apply engine: fake agent runner (no network, no LLM) + local HTTP fixture server + real Chromium gate."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from outreach import db, executor, hunter_db, settings
from outreach.apply import agent_apply, browser, caps
from tests.helpers import fake_profile

FIX = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(autouse=True)
def _agent_enabled(monkeypatch):
    """These tests exercise the agent itself, so turn on the opt-in flag regardless of the local .env."""
    monkeypatch.setattr(settings, "AGENT_ENABLED", True)
DONE_HTML = b"<!doctype html><html><body><h1 id='submitted'>Application submitted</h1></body></html>"


def _chromium_installed() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


needs_chromium = pytest.mark.skipif(not _chromium_installed(), reason="playwright chromium browser not installed")


@pytest.fixture
def site():
    """Local 127.0.0.1 server: serves fixtures, records every submission request (POST or GET to a done URL)."""
    hits: list[tuple[str, str]] = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body: bytes, code: int = 200):
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path.startswith("/agent_get_done") or path.startswith("/agent_done"):
                hits.append(("GET", self.path))
                return self._send(DONE_HTML)
            f = FIX / path.lstrip("/")
            if f.is_file() and f.suffix == ".html":
                return self._send(f.read_bytes())
            return self._send(b"not found", 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            hits.append(("POST", self.path))
            return self._send(DONE_HTML)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield {"base": f"http://127.0.0.1:{srv.server_address[1]}", "hits": hits}
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def env(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setattr(agent_apply, "HEADLESS", True)
    monkeypatch.setattr(agent_apply, "CONFIRM_TIMEOUT_S", 2.0)
    return tmp_path


def _job(url: str, status: str = "applying") -> dict:  # executor claimed it: approved -> applying
    jid, _ = hunter_db.upsert_job({
        "source": "test", "url": url, "company": "Acme", "title": "AI Engineer",
        "location": "Remote", "apply_type": "external",
    })
    hunter_db.set_job_status(jid, status)
    hunter_db.upsert_application(jid, cover_letter="I build reliable ML systems.", status=status)
    return hunter_db.get_job(jid)


def _fake(output=None, fill=("name", "email"), extra=None, calls=None):
    def fake(run):
        if calls is not None:
            calls.append(run)

        def _fill(page):
            for fid in fill:
                page.fill(f"#{fid}", "Test User" if fid == "name" else "t@example.com")

        run.on_page(_fill)
        if extra is not None:
            run.on_page(extra)
        return {"status": "completed", "output": output or {"status": "filled", "reason": ""}, "error": None}

    return fake


def _apply(job, dry_run, prof=None):
    app = hunter_db.get_application_by_job(job["id"])
    return agent_apply.apply(job, app, prof or fake_profile(email="t@example.com"), dry_run=dry_run)


def test_no_key_needs_you(env, monkeypatch, site):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    called = []
    monkeypatch.setattr(agent_apply, "_run_agent", lambda run: called.append(run))
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert (out["status"], out["reason"]) == ("needs_you", "agent_unavailable")
    assert called == []


@needs_chromium
def test_dry_run_never_clicks_submit(env, monkeypatch, site):
    calls = []
    monkeypatch.setattr(agent_apply, "_run_agent", _fake(calls=calls))
    job = _job(site["base"] + "/agent_form.html")
    out = _apply(job, dry_run=True)
    assert (out["status"], out["reason"]) == ("applied", "dry_run")
    assert site["hits"] == []  # the done marker page was never requested
    assert len(calls) == 1
    log = json.loads((env / "agent_logs" / f"{job['id']}.json").read_text(encoding="utf-8"))
    assert log["outcome"]["reason"] == "dry_run"


@needs_chromium
def test_real_submit_confirmed(env, monkeypatch, site):
    monkeypatch.setattr(agent_apply, "_run_agent", _fake())
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert (out["status"], out["reason"]) == ("applied", "submitted")
    assert site["hits"] == [("POST", "/agent_done")]


@needs_chromium
def test_gate_refuses_unapproved_job(env, monkeypatch, site):
    monkeypatch.setattr(agent_apply, "_run_agent", _fake())
    out = _apply(_job(site["base"] + "/agent_form.html", status="rejected"), dry_run=False)
    assert (out["status"], out["reason"]) == ("failed", "not approved")
    assert site["hits"] == []


@needs_chromium
def test_empty_required_field_needs_you(env, monkeypatch, site):
    monkeypatch.setattr(agent_apply, "_run_agent", _fake(fill=("name",)))
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert (out["status"], out["reason"]) == ("needs_you", "missing_answer")
    assert [q["question"] for q in out["questions"]] == ["Email"]
    assert site["hits"] == []


@needs_chromium
def test_unconfirmed_submit_needs_you(env, monkeypatch, site):
    monkeypatch.setattr(agent_apply, "_run_agent", _fake())
    out = _apply(_job(site["base"] + "/agent_form.html?noconfirm=1"), dry_run=False)
    assert (out["status"], out["reason"]) == ("needs_you", browser.UNCONFIRMED_REASON)
    assert executor._is_submit_touched_reason(out["reason"])


@needs_chromium
@pytest.mark.parametrize("result", [
    {"status": "completed", "output": {"foo": 1}, "error": None},
    {"status": "completed", "output": {"status": "maybe", "reason": ""}, "error": None},
    {"status": "max_steps", "output": None, "error": None},
    "not a dict",
])
def test_bad_agent_output_failed(env, monkeypatch, site, result):
    monkeypatch.setattr(agent_apply, "_run_agent", lambda run: result)
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert (out["status"], out["reason"]) == ("failed", "bad agent output")
    assert site["hits"] == []


# --- H1: random per-run gate name, never in task text, not a well-known window property ---------------------------

@needs_chromium
def test_h1_gate_name_random_hidden_and_not_in_task(env, monkeypatch, site):
    g1, g2 = agent_apply._Gate(), agent_apply._Gate()
    assert g1.name != g2.name and g1.token != g2.token
    assert g1.name not in g2.script and "__jh_allow_submit" not in g1.script

    made: list = []
    real_gate = agent_apply._Gate

    def spy():
        g = real_gate()
        made.append(g)
        return g

    monkeypatch.setattr(agent_apply, "_Gate", spy)
    seen: dict = {}

    def agent_tries(page):
        seen["keys"] = page.evaluate("Object.keys(window)")
        seen["forin"] = page.evaluate("(() => { const a = []; for (const k in window) a.push(k); return a; })()")
        page.evaluate("window.__jh_allow_submit = true; window.__jh_gate_installed = true")
        page.click("#btn-submit")
        page.evaluate("document.getElementById('f').submit()")
        page.evaluate("document.getElementById('f').requestSubmit()")
        page.press("#name", "Enter")
        page.wait_for_timeout(300)
        seen["url"] = page.url

    calls: list = []
    monkeypatch.setattr(agent_apply, "_run_agent", _fake(extra=agent_tries, calls=calls))
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)

    gate = made[0]
    task = calls[0].task
    assert gate.name not in task and gate.token not in task
    assert gate.name not in seen["keys"] and gate.name not in seen["forin"]
    assert seen["url"].endswith("/agent_form.html")  # every agent submit attempt was blocked
    # only our own click went through, exactly once
    assert site["hits"] == [("POST", "/agent_done")]
    assert (out["status"], out["reason"]) == ("applied", "submitted")


# --- H2: network lock while the agent runs (bypasses the JS gate) --------------------------------------------------

@needs_chromium
def test_h2_network_lock_blocks_post_and_get_action(env, monkeypatch, site):
    def bypass(page):
        # GET navigation straight to the GET form's action URL with its field (no JS gate involved)
        try:
            page.evaluate("location.href = '/agent_get_done?q=x'")
        except Exception:
            pass
        page.wait_for_timeout(500)
        # POST document navigation built from a pristine prototype in a fresh iframe (defeats the main-world gate)
        try:
            page.evaluate(
                """() => { const fr = document.createElement('iframe'); document.body.appendChild(fr);
                   const f = document.getElementById('f');
                   fr.contentWindow.HTMLFormElement.prototype.submit.call(f); }"""
            )
        except Exception:
            pass
        page.wait_for_timeout(500)

    job = _job(site["base"] + "/agent_form.html")
    monkeypatch.setattr(agent_apply, "_run_agent", _fake(extra=bypass))
    out = _apply(job, dry_run=True)
    assert site["hits"] == []
    log = json.loads((env / "agent_logs" / f"{job['id']}.json").read_text(encoding="utf-8"))
    aborted = log["route_aborts"]
    assert any(a["method"] == "GET" and "/agent_get_done" in a["url"] for a in aborted)
    assert (out["status"], out["reason"]) == ("applied", "dry_run")


# --- H4: confirmation already on screen before our click => agent submitted on its own ----------------------------

@needs_chromium
def test_h4_agent_submitted_unexpectedly(env, monkeypatch, site):
    def fake_submitted(page):
        page.evaluate("document.body.innerHTML = '<h1>Thank you for applying!</h1>'")

    monkeypatch.setattr(agent_apply, "_run_agent", _fake(extra=fake_submitted))
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert out["status"] == "needs_you"
    assert out["reason"] == agent_apply.AGENT_SUBMITTED_REASON
    assert out["reason"] == "submission state unknown: agent submitted unexpectedly"
    assert executor._is_submit_touched_reason(out["reason"])
    assert site["hits"] == []


# --- H5: task text holds only url, answers payload, cover letter, fill-only instruction ----------------------------

def test_h5_task_text_contents(monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "SECRET-GEMINI")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "SECRET-SMTP", raising=False)
    prof = fake_profile(email="t@example.com", phone="+92300")
    task = agent_apply.build_task({"url": "https://jobs.example.com/1"}, {"cover_letter": "Hello cover.", "cv_pdf": "C:/x/cv.pdf"}, prof)
    assert "https://jobs.example.com/1" in task and "Hello cover." in task and "t@example.com" in task
    assert "never submit" in task.lower() and "finish" in task
    assert "SECRET" not in task and "cv.pdf" not in task


# --- executor wiring ---------------------------------------------------------------------------------------------

def _seed(url, apply_type, company, ats=None, status="approved"):
    jid, _ = hunter_db.upsert_job({
        "source": "test", "url": url, "company": company, "title": "AI Engineer",
        "location": "Remote", "apply_type": apply_type, "ats": ats,
    })
    hunter_db.set_job_status(jid, status)
    hunter_db.upsert_application(jid, cv_docx="cv.docx", cover_letter="Cover.", status=status)
    return jid


def test_router_sends_other_jobs_to_agent():
    for job in ({"apply_type": "external"}, {"apply_type": None}, {"apply_type": "ats", "ats": "smartrecruiters"}):
        assert executor.route(job) is executor._AGENT_ADAPTER


def test_quota_error_pauses_agent_only(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    a1 = _seed("https://careers.one.example/1", "external", "One")
    a2 = _seed("https://careers.two.example/2", "external", "Two")
    gh = _seed("https://boards.greenhouse.io/acme/jobs/3", "ats", "Three", ats="greenhouse")

    agent_calls: list[int] = []
    ats_calls: list[int] = []

    def fake_agent(job, app, profile, dry_run=False):
        agent_calls.append(job["id"])
        return browser.outcome("failed", reason="agent_quota")

    def fake_ats(job, app, profile, dry_run=False):
        ats_calls.append(job["id"])
        return browser.outcome("applied", reason="submitted")

    monkeypatch.setattr(agent_apply, "apply", fake_agent)
    monkeypatch.setattr(executor, "_ATS_ADAPTER", fake_ats)
    executor.run_once(dry_run=False, sleep=lambda _: None)

    assert agent_calls == [a1]
    assert ats_calls == [gh]
    assert hunter_db.get_job(a1)["status"] == "approved"
    assert hunter_db.get_job(a2)["status"] == "approved"
    assert hunter_db.get_job(gh)["status"] == "applied"
    assert caps.agent_paused_today() is True
    assert hunter_db.get_application_by_job(a1)["engine"] == "agent"
    assert hunter_db.get_application_by_job(gh)["engine"] == "ats"
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM needs_you").fetchone()[0] == 0


def test_agent_daily_cap(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "AGENT_DAILY_CAP", 1)
    monkeypatch.setattr(executor, "load_profile", lambda: fake_profile())
    done = _seed("https://careers.done.example/1", "external", "Done", status="applied")
    hunter_db.upsert_application(done, engine="agent", status="applied", submitted_at=db.now(), submit_clicked_at=db.now())
    nxt = _seed("https://careers.next.example/2", "external", "Next")

    called: list[int] = []
    monkeypatch.setattr(agent_apply, "apply", lambda job, *a, **k: called.append(job["id"]) or browser.outcome("applied", reason="submitted"))
    summary = executor.run_once(dry_run=False, sleep=lambda _: None)

    assert caps.agent_allowed() is False
    assert called == []
    assert summary["skipped_cap"] == 1
    assert hunter_db.get_job(nxt)["status"] == "approved"


def test_agent_pause_file_is_dated(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    assert caps.agent_paused_today() is False
    caps.pause_agent_today("agent_quota")
    assert caps.agent_paused_today() is True
    data = json.loads((tmp_path / "agent_pause.json").read_text(encoding="utf-8"))
    data["date"] = "2000-01-01"
    (tmp_path / "agent_pause.json").write_text(json.dumps(data), encoding="utf-8")
    assert caps.agent_paused_today() is False


def test_ats_fallback_goes_to_agent_and_is_tagged(monkeypatch):
    from contextlib import contextmanager

    from outreach.apply import ats_apply

    @contextmanager
    def fake_ctx(site, headless=False):
        yield None, object()

    monkeypatch.setattr(browser, "open_context", fake_ctx)
    monkeypatch.setattr(ats_apply, "apply", lambda page, *a, **k: browser.outcome("failed", reason="unsupported_form"))
    monkeypatch.setattr(caps, "agent_paused_today", lambda: False)
    monkeypatch.setattr(caps, "agent_allowed", lambda: True)
    monkeypatch.setattr(agent_apply, "apply", lambda *a, **k: browser.outcome("needs_you", reason="missing_answer"))
    job = {"id": 1, "url": "https://boards.greenhouse.io/a/jobs/1", "apply_type": "ats", "ats": "greenhouse"}
    out = executor.route(job)(job, {}, fake_profile(), False)
    assert out["reason"] == "missing_answer" and out["engine"] == "agent"


# === security round 1 ==============================================================================================

ROOT_DIR = Path(__file__).resolve().parent.parent

# --- 1: agent runs in a separate, env-free process; key/task only over stdin ---------------------------------------

FAKE_WORKER = r'''
import json, os, sys
cfg = json.loads(sys.stdin.readline())
sys.stdout.write(json.dumps({"type": "action", "id": 1, "name": "report_unanswered",
                             "args": {"questions": [{"question": "Q?"}]}}) + "\n"); sys.stdout.flush()
reply = json.loads(sys.stdin.readline())
sys.stdout.write(json.dumps({"type": "result", "status": "completed", "output": {"status": "filled", "reason": ""},
    "error": None, "quota_error": False,
    "probe": {"env": dict(os.environ), "cwd": os.getcwd(), "argv": sys.argv, "key": cfg.get("api_key"),
              "task": cfg.get("task"), "reply": reply.get("result"), "isolated": sys.flags.isolated,
              "outreach_loaded": any(m.startswith("outreach") for m in sys.modules)}}) + "\n")
'''


def test_worker_process_env_cwd_and_stdin_only(tmp_path, monkeypatch):
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE_WORKER, encoding="utf-8")
    monkeypatch.setattr(agent_apply, "WORKER_SCRIPT", script)
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "SECRET-SMTP")
    monkeypatch.setenv("GMAIL_SENDER", "me@example.com")
    monkeypatch.setenv("GEMINI_API_KEY", "SECRET-PARENT-ENV")
    monkeypatch.setenv("PYTHONPATH", str(ROOT_DIR))
    got_q: list = []
    run = agent_apply.AgentRun(
        task="Job URL: https://x.example/1", cdp_url="http://127.0.0.1:1", model="m", api_key="k-STDIN-123",
        max_steps=3, timeout_s=30, workspace=str(tmp_path),
        actions={"upload_cv": lambda: "no", "report_unanswered": lambda qs: got_q.append(qs) or "recorded"},
    )
    res = agent_apply._real_run_agent(run)
    probe = res["probe"]
    env = probe["env"]
    assert not [k for k in env if k.upper().startswith(("GMAIL_", "GEMINI_", "GOOGLE_", "PYTHONPATH"))]
    allowed = {k.upper() for k in (*agent_apply._WORKER_ENV_KEYS, *agent_apply._WORKER_ENV_FLAGS)}
    assert {k.upper() for k in env} <= allowed
    assert "SECRET" not in json.dumps(env)
    cwd = Path(probe["cwd"]).resolve()
    assert cwd != ROOT_DIR and ROOT_DIR not in cwd.parents
    assert not cwd.exists()  # temp cwd removed afterwards
    assert probe["key"] == "k-STDIN-123" and "k-STDIN-123" not in json.dumps(probe["argv"])
    assert probe["isolated"] == 1 and probe["outreach_loaded"] is False
    assert probe["reply"] == "recorded" and got_q == [[{"question": "Q?"}]]


def test_real_worker_never_imports_outreach_or_dotenv():
    import ast

    src = (ROOT_DIR / "outreach" / "apply" / "agent_worker.py").read_text(encoding="utf-8")
    mods = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add(("." * node.level) + (node.module or ""))
    assert not [m for m in mods if m.startswith((".", "outreach", "dotenv"))]
    assert agent_apply.WORKER_SCRIPT.name == "agent_worker.py"


# --- 2: H3 tool exclusions -------------------------------------------------------------------------------------------

def test_worker_tools_are_only_ours_and_builtin_exclusion_impossible():
    pytest.importorskip("browser_use")
    from browser_use import Tools

    from outreach.apply import agent_worker

    tools = agent_worker.build_tools(lambda name, args: "ok")
    assert {t.name for t in tools.functions} == set(agent_worker.ALLOWED_ACTIONS)
    with pytest.raises(TypeError):  # browser-use 1.0.5 has no built-in actions that could be excluded
        Tools(exclude_actions=["python"])
    src = (ROOT_DIR / "outreach" / "apply" / "agent_worker.py").read_text(encoding="utf-8")
    assert "web_search=False" in src and "judge=False" in src


def test_task_tells_agent_never_to_read_local_files():
    task = agent_apply.build_task({"url": "https://x.example/1"}, {"cover_letter": "c"}, fake_profile())
    assert "never read" in task.lower() and "local files" in task.lower()


# --- 3: quota requeue only on a real API quota error with a clean page ------------------------------------------------

def _err(quota=True):
    return {"status": "error", "output": None, "error": "ModelHTTPError: status_code: 429", "quota_error": quota}


@needs_chromium
def test_quota_clean_requeues(env, monkeypatch, site):
    monkeypatch.setattr(agent_apply, "_run_agent", lambda run: _err(True))
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert (out["status"], out["reason"]) == ("failed", "agent_quota")


@needs_chromium
def test_quota_text_without_api_error_type_is_not_quota(env, monkeypatch, site):
    def boom(run):
        raise RuntimeError("status_code: 429, RESOURCE_EXHAUSTED: quota exceeded")  # text only, not an API error type

    monkeypatch.setattr(agent_apply, "_run_agent", boom)
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert out["status"] == "failed" and out["reason"].startswith("agent error")
    # a worker result whose error TEXT mentions quota but whose exception type was not a quota error
    monkeypatch.setattr(agent_apply, "_run_agent", lambda run: _err(False))
    out = _apply(_job(site["base"] + "/agent_form.html?v=2"), dry_run=False)
    assert out["reason"] != "agent_quota"


@needs_chromium
def test_real_api_quota_exception_type_requeues(env, monkeypatch, site):
    pytest.importorskip("pydantic_ai")
    from pydantic_ai.exceptions import ModelHTTPError

    def boom(run):
        raise ModelHTTPError(429, "gemini-x", body={"error": {"status": "RESOURCE_EXHAUSTED"}})

    monkeypatch.setattr(agent_apply, "_run_agent", boom)
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert (out["status"], out["reason"]) == ("failed", "agent_quota")


@needs_chromium
@pytest.mark.parametrize("dirty", ["blocked_click", "doc_abort", "url_changed"])
def test_quota_with_submit_signals_is_terminal_unknown(env, monkeypatch, site, dirty):
    def act(page):
        if dirty == "blocked_click":
            page.fill("#name", "x")
            page.click("#btn-submit")
        elif dirty == "doc_abort":
            try:
                page.evaluate("location.href = '/agent_get_done?q=x'")
            except Exception:
                pass
            page.wait_for_timeout(400)
        else:
            page.goto(page.url + "?step=2")

    def fake(run):
        run.on_page(act)
        return _err(True)

    monkeypatch.setattr(agent_apply, "_run_agent", fake)
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert (out["status"], out["reason"]) == ("needs_you", "submission state unknown: agent stopped")
    assert executor._is_submit_touched_reason(out["reason"])


# --- 4: upload XHRs pass, the final submit-like POST with field names is aborted ------------------------------------

@needs_chromium
def test_upload_xhr_allowed_submit_fetch_aborted(env, monkeypatch, site):
    def act(page):
        page.evaluate("""async () => {
            const fd = new FormData();
            fd.append('resume', new Blob(['%PDF-1.4 test'], {type: 'application/pdf'}), 'cv.pdf');
            await fetch('/applications/123/upload', {method: 'POST', body: fd});
            try { await fetch('/applications', {method: 'POST', body: 'name=Test+User&email=t%40example.com',
                  headers: {'Content-Type': 'application/x-www-form-urlencoded'}}); } catch (e) {}
            try { await fetch('/api/apply', {method: 'POST', body: JSON.stringify({"email": "t@example.com"}),
                  headers: {'Content-Type': 'application/json'}}); } catch (e) {}
        }""")

    job = _job(site["base"] + "/agent_form.html")
    monkeypatch.setattr(agent_apply, "_run_agent", _fake(extra=act))
    out = _apply(job, dry_run=True)
    assert ("POST", "/applications/123/upload") in site["hits"]
    assert ("POST", "/applications") not in site["hits"] and ("POST", "/api/apply") not in site["hits"]
    log = json.loads((env / "agent_logs" / f"{job['id']}.json").read_text(encoding="utf-8"))
    whys = {(a["why"], a["url"].rsplit("/", 1)[-1]) for a in log["route_aborts"]}
    assert ("submit-like-fetch", "applications") in whys and ("submit-like-fetch", "apply") in whys
    assert (out["status"], out["reason"]) == ("applied", "dry_run")


# --- 5: DB status re-check is the last step before our click, and only 'applying' passes -----------------------------

@needs_chromium
def test_unclaimed_approved_job_is_refused(env, monkeypatch, site):
    monkeypatch.setattr(agent_apply, "_run_agent", _fake())
    out = _apply(_job(site["base"] + "/agent_form.html", status="approved"), dry_run=False)
    assert (out["status"], out["reason"]) == ("failed", "not approved")
    assert site["hits"] == []


@needs_chromium
def test_status_check_runs_after_submit_pick_right_before_unlock(env, monkeypatch, site):
    events: list[str] = []
    real_get, real_unlock = hunter_db.get_job, agent_apply._Gate.unlock
    monkeypatch.setattr(agent_apply.hunter_db, "get_job", lambda jid: events.append("get_job") or real_get(jid))
    monkeypatch.setattr(agent_apply._Gate, "unlock", lambda self, page: events.append("unlock") or real_unlock(self, page))
    monkeypatch.setattr(agent_apply, "_run_agent", _fake())
    out = _apply(_job(site["base"] + "/agent_form.html"), dry_run=False)
    assert out["reason"] == "submitted" and events[-2:] == ["get_job", "unlock"]

    # a rejected job with an ambiguous form: earlier checks stop it before the status is even read
    def two_buttons(page):
        page.evaluate("document.getElementById('f').insertAdjacentHTML('beforeend', "
                      "'<button type=\"submit\">Submit now</button>')")

    job2 = _job(site["base"] + "/agent_form.html?v=2", status="rejected")
    events.clear()
    monkeypatch.setattr(agent_apply, "_run_agent", _fake(extra=two_buttons))
    out = _apply(job2, dry_run=False)
    assert out["reason"].startswith("manual submit") and "get_job" not in events and "unlock" not in events
