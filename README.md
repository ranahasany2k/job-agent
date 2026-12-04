# Job Hunter

A local, approval-first job search assistant. It finds jobs, ranks them by how well the working hours overlap your time zone (`home_utc_offset`), and gives you
one dashboard with every way to go after each job: apply yourself, let it auto-fill the application, email
the company's recruiter with your tailored CV, or ask one of your LinkedIn connections for a referral.

**Nothing is submitted or sent until you approve it.** Everything runs on your own PC (`127.0.0.1`).

**Any field, not only tech.** The example profile is set up for AI / ML jobs. For electrical
engineering, finance, healthcare or anything else, set your own `target_roles`, `headline`, `skills`,
`skill_terms` and `company_keywords` in `profile.yaml`. An AI coding agent following
[AGENTS.md](AGENTS.md) asks you which jobs you want first and fills these in for you.

## What it does

- **Find jobs**: LinkedIn public job search (posted within 1 hour to 7 days), LinkedIn alert emails,
  Greenhouse / Lever / Ashby boards and JobSpy. Ranked by skills and time-zone overlap.
- **All jobs, one action strip**: every job, from any source, shows *Apply yourself*, *Email HR*,
  *Connections* and *All options*.
- **Email HR in one click**: finds the company website (job data, Clearbit, Wikidata, optional Gemini
  web search), finds a recruiter / HR / careers address (job text, your saved contacts, the company's own
  pages), tailors your CV for the job and writes the email. Job emails only go to HR / careers / recruiter
  addresses, never to `info@`, `hello@`, `support@`, `security@` or `noreply@`.
- **Connections**: opens LinkedIn people search for your 1st-degree connections at that company; you
  reach out yourself. The app never logs in to LinkedIn and never sends LinkedIn messages.
- **Apply from a hiring post**: paste a post link, text or screenshot and get an email draft.
- **Approval queue**: review, edit, approve; auto-apply runs in dry-run first; emails are sent only when
  you press *Send now*.

## Quick start (Windows)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m playwright install chromium
copy .env.example .env               # add your Gmail app password and optional Gemini key
copy profile.example.yaml profile.yaml   # your details, target roles, answers
copy config_example.py config.py         # your verified experience (drafts may only claim these facts)
# put your CV at output\CV.pdf
.venv\Scripts\python -X utf8 -m outreach.launch
```

Open http://127.0.0.1:5057. Full setup: [INSTALL.md](INSTALL.md). Setting it up with an AI coding agent (Claude Code, Cursor, Codex, ...): point it at [AGENTS.md](AGENTS.md); a ready Claude Code skill is in [skills/job-agent](skills/job-agent/SKILL.md). Daily use guide (Roman Urdu): [GUIDE.md](GUIDE.md).

## Privacy and safety

- Your secrets live only in `.env`; your details only in `profile.yaml`. Both are git-ignored, as are
  `data/` (database, logs) and `output/` (CVs).
- The dashboard listens on `127.0.0.1` only and checks the Host and Origin headers, plus a CSRF token on
  every POST.
- Outbound fetches refuse private / internal addresses (including through redirects) and respect
  `robots.txt`.
- Daily caps limit applications and emails. Use it responsibly and follow each site's terms.

## Security

Known risks you should understand before enabling optional features:

- **AI form-filling agent (off by default).** For sites without a built-in engine, an AI browser agent
  (browser-use + Gemini) fills the form; our own code clicks Submit after your approval. The agent reads
  untrusted job pages and runs with your Windows user's file access, so a malicious page could try to make
  it read files such as `.env`. Enable it only with `HUNTER_AGENT_ENABLED=1`, ideally in a separate,
  low-privilege Windows account or Windows Sandbox. While it runs, its browser debugging port is open on
  `127.0.0.1` to local processes.
- **Saved site sessions.** `setup_cli login <site>` stores browser sessions (cookies) under
  `%LOCALAPPDATA%\JobHunter\sessions`, outside the repo. Treat that folder like a password.
- **Drafts are written from web content.** Every draft is checked for unsupported claims, but read it
  before you approve; nothing is sent without your click.
- `outreach/static/htmx.min.js` is htmx 2.0.4, SHA-256
  `e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447`.

Found a vulnerability? Please open a confidential issue instead of a public one.

## Tests

```powershell
.venv\Scripts\python -X utf8 -m pytest -q
```

## License

MIT, see [LICENSE](LICENSE). `outreach/static/htmx.min.js` is htmx (BSD 2-Clause, © Big Sky Software).
