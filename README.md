# Job Hunter

A local, approval-first job search assistant. It finds jobs, ranks them for your time zone, and gives you
one dashboard with every way to go after each job: apply yourself, let it auto-fill the application, email
the company's recruiter with your tailored CV, or ask one of your LinkedIn connections for a referral.

**Nothing is submitted or sent until you approve it.** Everything runs on your own PC (`127.0.0.1`).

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
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m playwright install chromium
copy .env.example .env               # add your Gmail app password and optional Gemini key
copy profile.example.yaml profile.yaml   # your details, target roles, answers
copy config_example.py config.py         # your verified experience (drafts may only claim these facts)
# put your CV at output\CV.pdf
.venv\Scripts\python -X utf8 -m outreach.launch
```

Open http://127.0.0.1:5057. Full setup: [INSTALL.md](INSTALL.md). Daily use guide (Roman Urdu): [GUIDE.md](GUIDE.md).

## Privacy and safety

- Your secrets live only in `.env`; your details only in `profile.yaml`. Both are git-ignored, as are
  `data/` (database, logs) and `output/` (CVs).
- The dashboard listens on `127.0.0.1` only and checks the Host and Origin headers, plus a CSRF token on
  every POST.
- Outbound fetches refuse private / internal addresses (including through redirects) and respect
  `robots.txt`.
- Daily caps limit applications and emails. Use it responsibly and follow each site's terms.

## Tests

```powershell
.venv\Scripts\python -X utf8 -m pytest -q
```

## License

MIT, see [LICENSE](LICENSE). `outreach/static/htmx.min.js` is htmx (BSD 2-Clause, © Big Sky Software).
