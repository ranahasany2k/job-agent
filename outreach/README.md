# Startup Outreach v2

Finds newly launched startups from several sources, researches each website, runs an analyst and a
pitcher-vs-founder debate, and writes grounded email drafts. **It never sends email by itself.** You review,
edit, approve, and send each email one at a time in the dashboard. Sending needs the draft to be approved
and you have to type `SEND`.

## Run

```powershell
# daily run (drafts only). Researches up to 8 new companies
python -X utf8 -m outreach.pipeline run --max-new 8

# choose sources / threshold
python -X utf8 -m outreach.pipeline run --sources yc,hn_launch --max-new 3 --min-fit 60

# only discover and store companies (no LLM)
python -X utf8 -m outreach.pipeline source-only

# dashboard -> http://127.0.0.1:5057
python -X utf8 -m outreach.dashboard
```

You can also double-click `run_outreach.bat` or `start_outreach_dashboard.bat`.

## Pipeline

1. **Sourcing** (`sources.py`). Each source is isolated, so one failure never stops the run:
   - YC directory (yc-oss open dataset): launches from the last 120 days, newest first
   - HN "Launch HN" and "Show HN" (official Algolia API)
   - Product Hunt Atom feed
   - TechCrunch startup and venture funding headlines

   Product Hunt and TechCrunch leads often have no website. The pipeline tries `name.com`, `.ai` and `.io`,
   and keeps a domain only if that page's `<title>` contains the product name. BetaList (no public feed)
   and Crunchbase (paid API) are not used.
2. **Dedup and state** (`db.py`, SQLite in `outreach_data/outreach.db`). One row per normalized domain.
   A company seen again only gets its sources merged. Statuses: new → researched → drafted / needs_contact
   → approved → sent. Other statuses are rejected, skipped and do_not_contact. Companies the legacy
   system already pitched are seeded as `do_not_contact`.
3. **Research** (`research.py`). Follows robots.txt and waits 1.5 s between requests to the same host.
   It reads the homepage plus the contact and about pages, and runs about 20 checks (HTTPS, speed, meta
   description, og:image, mobile viewport, H1, JS-only text, alt text, broken links, privacy and pricing
   links, security headers, stale copyright). It also collects public emails on the company's own domain.
   Every issue records the evidence behind it.
4. **Debate** (`agents.py`). Steps: analyst → pitcher draft → critic → pitcher revision → critic.
   - The critic plays the target company's skeptical founder and scores the email from 1 to 10.
   - The debate stops early once the score is 8 or higher and the critic finds no unsupported claims.
   - A deterministic grounding check then flags any number not found in the candidate profile or the
     research, risky claims (such as "audited your codebase"), invented founder names, and emails that
     are too long.
5. **Dashboard** (`dashboard.py`). It shows KPIs, filters, site issues, the analysis, the full debate,
   and an editable draft. Actions: approve, reject, un-approve, Send (you must type SEND), set a missing
   website, re-queue a company, or mark it do-not-contact. It is bound to 127.0.0.1, every POST needs a
   CSRF token, and there is a daily send cap (10).

## LLM

The default is Gemini through `agy -p`. It runs in `--mode plan --sandbox` from the empty folder
`outreach_data/llm_sandbox`, so the model cannot edit files or run commands. Set `OUTREACH_LLM` to
`claude` or `none` in `.env` to change it. With `none`, or if the LLM fails, you get a heuristic draft
built from the verified issues. Nothing crashes.

## Config (`.env`, see `.env.example`)

`GMAIL_SENDER`, `GMAIL_APP_PASSWORD`, `OUTREACH_LLM`, `OUTREACH_AGY_MODEL`, `OUTREACH_DAILY_SEND_CAP`,
`OUTREACH_DASHBOARD_PORT`, `OUTREACH_PER_HOST_DELAY`.
