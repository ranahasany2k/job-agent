"""Executor safety (dry-run default, confirm, counts), approved-jobs list, email preview, type badges, default tab."""
from __future__ import annotations

from outreach import db, executor, hunter_db, queue
from tests.test_queue_origin import _seed_company_draft, _seed_job


def _client():
    from outreach import dashboard
    return dashboard, dashboard.app.test_client()


def test_ready_summary_counts_engines(tmp_db):
    _seed_job(url="https://www.linkedin.com/jobs/view/1/", apply_type="easy_apply", status="approved")
    _seed_job(url="https://boards.greenhouse.io/acme/jobs/2", company="Acme2", apply_type="ats", ats="greenhouse",
              status="approved")
    _seed_job(url="https://careers.example.com/3", company="Acme3", apply_type="external", status="approved")
    _seed_job(url="https://careers.example.com/4", company="Acme4", apply_type="external")  # not approved
    r = executor.ready_summary()
    assert r["count"] == 3
    assert r["by_engine"] == {"LinkedIn Easy Apply": 1, "ATS form": 1, "AI agent": 1}


def test_executor_bar_dry_run_default_confirm_and_disabled_when_empty(tmp_db):
    dashboard, client = _client()
    html = client.get("/partials/executor").get_data(as_text=True)
    assert "0 approved jobs ready" in html
    assert 'name="dry_run" value="1" checked' in html
    start = html[html.index('class="primary"'):html.index("</button>", html.index('class="primary"'))]
    assert "disabled" in start

    _seed_job(status="approved")
    html = client.get("/partials/executor").get_data(as_text=True)
    assert "1 approved job ready" in html
    assert "LinkedIn Easy Apply 1" in html
    start = html[html.index('class="primary"'):html.index("</button>", html.index('class="primary"'))]
    assert "disabled" not in start
    assert "confirm(" in start and "REAL application" in start


def test_approved_jobs_listed_and_unapprove(tmp_db):
    dashboard, client = _client()
    jid = _seed_job(status="approved", title="Vision Engineer")
    html = client.get("/queue?tab=approved").get_data(as_text=True)
    assert "Approved job applications" in html and "Vision Engineer" in html

    assert client.post(f"/queue/job/{jid}/unapprove", data={}).status_code in (400, 403)  # CSRF enforced
    r = client.post(f"/queue/job/{jid}/unapprove", data={"csrf": dashboard.CSRF, "tab": "approved"},
                    headers={"HX-Request": "true"})
    assert r.status_code == 200 and "Moved back to the queue" in r.get_data(as_text=True)
    with db.connect() as c:
        assert c.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()[0] == "awaiting_approval"
    r2 = client.post(f"/queue/job/{jid}/unapprove", data={"csrf": dashboard.CSRF}, headers={"HX-Request": "true"})
    assert "not approved" in r2.get_data(as_text=True)


def test_attach_cv_default_and_email_preview(tmp_db):
    _, client = _client()
    _seed_company_draft(company_name="PitchCo", website="https://pitchco.ai", recipient="ceo@pitchco.ai",
                        status="approved", body="Hello PitchCo, concrete ML idea.")
    p = queue.pending()
    assert p["approved_emails"][0]["attach_cv"] is False
    html = client.get("/queue?tab=approved").get_data(as_text=True)
    assert "Email text" in html and "concrete ML idea" in html
    assert "Cold pitch (no opening)" in html


def test_type_badges_and_human_codes(tmp_db):
    _, client = _client()
    _seed_job(apply_type="external", url="https://careers.example.com/9", company="ExtCo")
    _seed_company_draft(company_name="DraftCo", website="https://draftco.ai", recipient="a@draftco.ai")
    html = client.get("/queue?tab=jobs").get_data(as_text=True)
    assert "Job application" in html
    assert "Company website" in html and ">external<" not in html
    assert "Cold pitch (no opening)" in client.get("/queue?tab=pitches").get_data(as_text=True)
    assert queue.human_code("missing_answer") == "A question needs your answer"
    assert queue.human_code("Some Text") == "Some Text"


def test_default_tab_first_non_empty(tmp_db):
    assert queue.default_tab({"jobs": [], "job_emails": [], "pitches": [1], "followups": [], "approved_emails": []}) == "pitches"
    assert queue.default_tab({"jobs": [1], "pitches": [1]}) == "jobs"
    assert queue.default_tab({}, approved_jobs=2) == "approved"
    assert queue.default_tab({}) == "jobs"
    _, client = _client()
    _seed_company_draft(company_name="OnlyPitch", website="https://onlypitch.ai", recipient="x@onlypitch.ai")
    html = client.get("/queue").get_data(as_text=True)
    assert 'id="panel-pitches" data-panel class=""' in html


def test_stats_tile_shows_confirmed(tmp_db):
    _, client = _client()
    html = client.get("/partials/stats").get_data(as_text=True)
    assert "Apply attempts today" in html and "confirmed submitted: 0" in html


def test_ui_strip_placement_and_contrast(tmp_db):
    from pathlib import Path
    _, client = _client()
    assert 'id="stats-strip"' in client.get("/queue").get_data(as_text=True)
    assert 'id="stats-strip"' in client.get("/stats").get_data(as_text=True)
    assert 'id="stats-strip"' not in client.get("/guide").get_data(as_text=True)
    css = (Path(__file__).resolve().parents[1] / "outreach" / "static" / "app.css").read_text(encoding="utf-8")
    import re as _re

    def _hex(name):
        return _re.search(rf"--{name}: (#[0-9A-Fa-f]{{6}});", css).group(1)

    def _lum(h):
        ch = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        ch = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
        return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]

    def _ratio(a, b):
        la, lb = sorted((_lum(a), _lum(b)), reverse=True)
        return (la + 0.05) / (lb + 0.05)

    for fg in ("faint", "muted", "fg"):
        assert _ratio(_hex(fg), _hex("card")) >= 4.5, fg   # WCAG AA on cards
    assert ".warn { color" not in css  # text utility scoped so .item.warn cards are not recoloured
    assert "minmax(0, 1fr); }" in css and ".main { min-width: 0; }" in css
