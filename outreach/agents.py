"""Analyst -> (Pitcher <-> Critic debate) -> grounded draft.

The critic role-plays the target company's skeptical founder and scores the pitch; the pitcher must fix every
problem it raises. A deterministic grounding check then flags any number or claim not backed by the candidate
profile or by research evidence, so hallucinated metrics never slip into an email unnoticed."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from .llm import LLMError, complete_json
from .settings import CANDIDATE_PROFILE, DEBATE_ACCEPT_SCORE, DEBATE_ROUNDS

log = logging.getLogger("outreach.agents")


def _headline() -> str:
    from .profile import headline
    return str(CANDIDATE_PROFILE.get("headline") or headline())


def candidate_facts() -> str:
    p = CANDIDATE_PROFILE
    lines = [f"Name: {p.get('name')}", f"Location/timezone: {p.get('location')} ({p.get('timezone')})",
             "Target roles: " + ", ".join(p.get("target_roles", []))]
    for ed in p.get("education", []):
        lines.append(f"Education: {ed['degree']}, {ed['institution']} ({ed['period']}), GPA {ed['gpa']}. {ed.get('details', '')}")
    for ex in p.get("verified_experience", []):
        lines.append(f"Experience: {ex['role']} at {ex['company']} ({ex['period']}):")
        lines += [f"  - {h}" for h in ex.get("highlights", [])]
    for k, v in (p.get("technical_skills") or {}).items():
        lines.append(f"Skills/{k}: {', '.join(v)}")
    pod = (p.get("pod_pitch_option") or {})
    if pod.get("enabled"):
        lines.append("Engagement options: " + pod.get("description", ""))
    return "\n".join(lines)


def signature() -> str:
    p = CANDIDATE_PROFILE
    parts = [p.get("name", "")]
    contact = " | ".join(x for x in (p.get("email"), p.get("phone")) if x)
    if contact:
        parts.append(contact)
    if p.get("location"):
        tz = re.sub(r"\s*\(.*\)", "", p.get("timezone", ""))
        parts.append(f"{p['location']} ({tz})" if tz else p["location"])
    return "\n".join(parts)


def _company_context(company: dict, research: dict) -> str:
    s = research.get("summary") or {}
    issues = research.get("issues") or []
    return json.dumps({
        "name": company["name"],
        "website": company.get("website"),
        "one_liner": company.get("one_liner"),
        "description": (company.get("description") or "")[:1200],
        "tags": json.loads(company.get("tags") or "[]")[:12] if isinstance(company.get("tags"), str) else company.get("tags"),
        "batch": company.get("batch"),
        "team_size": company.get("team_size"),
        "found_via": [x.get("source") for x in json.loads(company.get("sources") or "[]")] if isinstance(company.get("sources"), str) else [],
        "site_title": s.get("title"),
        "site_meta_description": s.get("meta_description"),
        "site_headlines": (s.get("h1") or []) + (s.get("headings") or [])[:8],
        "site_text_excerpt": (s.get("text_excerpt") or "")[:2200],
        "other_pages": [t[:900] for t in (s.get("extra_pages") or [])],
        "verified_site_issues": [{k: i[k] for k in ("id", "title", "evidence", "severity")} for i in issues],
    }, ensure_ascii=False, indent=1)


ANALYST_SCHEMA = """{
 "product_summary": "1-2 sentences, what they sell and to whom",
 "target_customers": "string",
 "stage_signals": "string (team size, batch, launch recency, hiring signals)",
 "likely_needs": [{"need": "engineering/product gap the candidate could help with", "evidence": "quote or fact from the input", "confidence": 0.0}],
 "site_issues_worth_mentioning": ["issue id from verified_site_issues that a founder would actually care about"],
 "best_angle": "the single most credible reason this candidate is useful to them",
 "fit_score": 0,
 "fit_reason": "string",
 "skip": false,
 "skip_reason": "string or empty"
}"""

PITCH_SCHEMA = """{
 "angle": "one line",
 "subject": "email subject, <= 70 chars, specific to the company, no hype",
 "body": "plain-text email body WITHOUT signature, 110-170 words",
 "claims_used": ["each factual claim the email makes, with where it comes from (candidate facts / company research)"],
 "changes_made": ["what you changed in response to the critic (empty on first draft)"]
}"""

CRITIC_SCHEMA = """{
 "score": 1,
 "would_reply": false,
 "problems": ["specific problems, most important first"],
 "unsupported_claims": ["any claim, number or name not backed by the facts given"],
 "must_fix": ["concrete instructions for the next revision"]
}"""


def analyst(company: dict, research: dict) -> dict:
    prompt = (
        f"ROLE: Startup analyst preparing a cold outreach from a job-seeking {_headline()}.\n"
        "Read the company data and verified website evidence below. Identify what this company most likely "
        "needs on the engineering side and whether this candidate is a credible fit. Ground every 'need' in "
        "evidence from the input. Set skip=true if the company is clearly not a fit (no plausible need for "
        "this candidate's skills, or a large enterprise).\n\n"
        f"CANDIDATE FACTS (the only true facts about the candidate):\n{candidate_facts()}\n\n"
        f"COMPANY DATA + VERIFIED WEBSITE EVIDENCE:\n{_company_context(company, research)}"
    )
    return complete_json(prompt, ANALYST_SCHEMA)


def pitcher(company: dict, research: dict, analysis: dict, prev: dict | None, critique: dict | None) -> dict:
    task = ("Write the FIRST draft." if prev is None else
            "REVISE the previous draft. Fix every point in the critic's must_fix and remove every unsupported claim.\n"
            f"PREVIOUS DRAFT:\n{json.dumps(prev, ensure_ascii=False)}\nCRITIC FEEDBACK:\n{json.dumps(critique, ensure_ascii=False)}")
    prompt = (
        "ROLE: You are the candidate's pitch writer. Write a short, honest, specific cold email from the candidate to "
        "the founders of the company.\nRules: open with something specific and true about THEIR product; offer one "
        "concrete way the candidate can help, tied to the analysis; mention at most one verified website issue and only "
        "if it is genuinely useful to them (phrase it helpfully, never as an insult); use ONLY numbers that appear in "
        "CANDIDATE FACTS or COMPANY DATA; never claim to have audited their code, bundles, repos or internal metrics; "
        "never invent founder names (greet 'Hi <Company> team' unless a founder name appears in the data); one clear, "
        "low-friction ask (15-minute call or a small scoped trial task). No buzzword stacks, no bold, no bullet "
        "overload (max 3 bullets).\n"
        f"{task}\n\nCANDIDATE FACTS:\n{candidate_facts()}\n\nANALYSIS:\n{json.dumps(analysis, ensure_ascii=False)}\n\n"
        f"COMPANY DATA:\n{_company_context(company, research)}"
    )
    return complete_json(prompt, PITCH_SCHEMA)


def critic(company: dict, research: dict, draft: dict) -> dict:
    prompt = (
        f"ROLE: You are a busy, skeptical founder of {company['name']}. You get 50 cold emails a day and reply to "
        "almost none. Read this cold email as that founder. Score 1-10 how likely you are to reply (8+ = you would "
        "reply). Be concrete: call out anything generic, anything wrong about your product, any claim or number that is "
        "not backed by the facts below, anything that sounds like a mass template, condescension about your website, "
        "or an unclear ask.\n\n"
        f"YOUR COMPANY (ground truth):\n{_company_context(company, research)}\n\n"
        f"WHAT IS TRUE ABOUT THE SENDER:\n{candidate_facts()}\n\nTHE EMAIL:\nSubject: {draft.get('subject')}\n\n{draft.get('body')}"
    )
    return complete_json(prompt, CRITIC_SCHEMA)


# ---------------------------------------------------------------- grounding check (deterministic)
_NUM_RE = re.compile(r"(?<![\w.])(?:[$£€])?\d[\d,.]*\s?(?:%|x|k|K|M|GB|MB|ms|s|/mo|/month)?")
_RISKY = re.compile(r"(audited your (code|repo|bundle|stack)|reverse[- ]engineer|your (codebase|source code|internal)|"
                    r"I (looked|dug) (into|through) your (code|repo)|guarantee|100% (accuracy|compliant)|0% hallucination)", re.I)


def grounding_flags(body: str, subject: str, company: dict, research: dict) -> list[str]:
    corpus = (candidate_facts() + "\n" + _company_context(company, research)).lower().replace(",", "")
    flags = []
    no_urls = re.sub(r"https?://\S+", " ", subject + "\n" + body)  # ids inside links are not claims
    for raw in set(_NUM_RE.findall(no_urls)):
        tok = raw.strip().lower().replace(",", "")
        core = re.sub(r"[^\d.]", "", tok).strip(".")  # "100." at sentence end -> "100"
        if not core:
            continue
        if core in {"1", "2", "3", "15", "30", "10", "20"} and "%" not in tok and "$" not in tok:
            continue  # small counts / durations ("15-minute call", "2 weeks") are fine
        if core not in corpus:
            flags.append(f"number not found in candidate facts or research: {raw.strip()}")
    m = _RISKY.search(body)
    if m:
        flags.append(f"risky claim: '{m.group(0)}'")
    words = len(body.split())
    if words > 230:
        flags.append(f"too long: {words} words (aim for <= 170)")
    greet = re.match(r"\s*(?i:hi|hello|dear)\s+([A-Z][a-z]+)\b", body)
    if greet and greet.group(1).lower() not in corpus and greet.group(1).lower() not in company["name"].lower():
        flags.append(f"greeting name '{greet.group(1)}' not found in research (possible invented founder)")
    return flags


# ---------------------------------------------------------------- heuristic fallback (no LLM)
def heuristic_draft(company: dict, research: dict) -> dict:
    issues = [i for i in (research.get("issues") or []) if i["severity"] in ("high", "medium")]
    exp = (CANDIDATE_PROFILE.get("verified_experience") or [{}])[0]
    highlights = exp.get("highlights", [])[:2]
    issue_line = (f"While looking at {company.get('website')}, I noticed one quick fix: {issues[0]['title'].lower()} "
                  f"({issues[0]['evidence']}).\n\n") if issues else ""
    body = (
        f"Hi {company['name']} team,\n\n"
        f"I came across {company['name']} ({company.get('one_liner') or 'your launch'}) and wanted to reach out.\n\n"
        f"{issue_line}I'm an AI systems engineer ({exp.get('role', '')} at {exp.get('company', '')}). Recent work:\n"
        + "".join(f"- {h}\n" for h in highlights)
        + "\nIf you need help shipping AI features or hardening your ML infrastructure, I'd be glad to take a small "
          "scoped task first so you can judge the work. Open to a 15-minute call?\n"
    )
    return {"subject": f"Engineering help for {company['name']}"[:70], "body": body, "angle": "heuristic", "claims_used": []}


def run_debate(company: dict, research: dict, on_turn: Callable[[int, str, dict], None]) -> dict[str, Any]:
    """Returns {analysis, draft, critic_score, backend}. Falls back to heuristics if the LLM is unavailable."""
    try:
        analysis = analyst(company, research)
    except LLMError as e:
        log.warning("analyst failed for %s: %s", company["name"], e)
        return {"analysis": {"error": str(e)[:300]}, "draft": heuristic_draft(company, research), "critic_score": None, "backend": "none"}
    on_turn(0, "analyst", analysis)
    if analysis.get("skip"):
        return {"analysis": analysis, "draft": None, "critic_score": None, "backend": "llm"}

    draft, critique, score = None, None, None
    for rnd in range(1, DEBATE_ROUNDS + 1):
        try:
            draft = pitcher(company, research, analysis, draft, critique)
            on_turn(rnd, "pitcher", draft)
            critique = critic(company, research, draft)
            on_turn(rnd, "critic", critique)
        except LLMError as e:
            log.warning("debate round %d failed for %s: %s", rnd, company["name"], e)
            break
        try:
            score = int(critique.get("score"))
        except (TypeError, ValueError):
            score = None
        if score is not None and score >= DEBATE_ACCEPT_SCORE and not critique.get("unsupported_claims"):
            break
    if draft is None:
        return {"analysis": analysis, "draft": heuristic_draft(company, research), "critic_score": None, "backend": "none"}
    return {"analysis": analysis, "draft": draft, "critic_score": score, "backend": "llm"}
