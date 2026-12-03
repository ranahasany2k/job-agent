"""Offline unit tests: python -X utf8 -m pytest outreach/test_outreach.py -q"""
from outreach import agents, db, llm, sources


def test_normalize_domain():
    assert db.normalize_domain("https://www.Kanopy-AI.com/path") == "kanopy-ai.com"
    assert db.normalize_domain("grep.ai") == "grep.ai"
    assert db.normalize_domain("") is None
    assert db.company_key("Foo Bar", None) == "name:foo-bar"


def test_fit_score_word_boundary():
    # legacy bug: substring "ai" matched "maintain", "ml" matched "html"
    plain = sources.fit_score("We maintain html templates for florists")
    ai = sources.fit_score("AI agents for KYC document verification")
    assert plain < 30 < ai


def test_extract_json():
    assert llm._extract_json('noise {"a": 1} trailing') == {"a": 1}
    assert llm._extract_json('```json\n{"b": "x}"}\n```') == {"b": "x}"}


def test_grounding_flags():
    company = {"name": "Acme", "one_liner": "AI for invoices", "description": "", "tags": "[]", "sources": "[]"}
    research = {"summary": {"text_excerpt": "Acme processes 5,000 invoices a day"}, "issues": []}
    ok = "Hi Acme team,\nYou handle 5,000 invoices a day. I cut Docker images from 70GB to 4.8GB. 15-minute call?"
    assert agents.grounding_flags(ok, "Hello", company, research) == []
    bad = "Hi John,\nI audited your codebase and can lift accuracy by 37%."
    flags = agents.grounding_flags(bad, "x", company, research)
    assert any("37%" in f for f in flags)
    assert any("risky claim" in f for f in flags)
    assert any("John" in f for f in flags)


def test_heuristic_draft_has_no_unbacked_numbers():
    company = {"name": "Acme", "website": "https://acme.ai", "one_liner": "AI for invoices", "tags": "[]", "sources": "[]"}
    research = {"summary": {}, "issues": [{"id": "no_viewport", "title": "Not mobile-optimised",
                                          "evidence": "no <meta name=viewport>", "severity": "high"}]}
    d = agents.heuristic_draft(company, research)
    assert agents.grounding_flags(d["body"], d["subject"], company, research) == []


def test_trailing_period_not_flagged():
    company = {"name": "Acme", "one_liner": "", "description": "", "tags": "[]", "sources": "[]"}
    body = "Hi Acme team,\nI cut microservices from 130 to 100."
    assert agents.grounding_flags(body, "x", company, {"summary": {}, "issues": []}) == []


def test_numbers_inside_links_not_flagged():
    company = {"name": "Acme", "one_liner": "", "description": "", "tags": "[]", "sources": "[]"}
    body = "Hi Acme team,\nApplying for the role (https://www.linkedin.com/jobs/view/4012345678/)."
    assert agents.grounding_flags(body, "x", company, {"summary": {}, "issues": []}) == []


def test_linkedin_helpers():
    from outreach import jobs
    assert jobs.is_linkedin("https://www.linkedin.com/jobs/view/1/") and not jobs.is_linkedin("https://acme.com/jobs")
    assert jobs.fetch_job_text("https://www.linkedin.com/jobs/view/1/")[0] == ""  # never scraped
    assert len(jobs.linkedin_note({"name": "Acme", "one_liner": "x" * 500}, None)) <= 280
