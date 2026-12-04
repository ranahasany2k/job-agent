# Job Hunter: install and run

Everything runs on your own PC. Nothing is sent or submitted until you approve it in the dashboard.

## 1. Requirements
- Windows 10/11, Python 3.12, Git
- A Gmail account with an App Password (to send approved emails)
- Optional: a Gemini API key (AI agent apply + reading LinkedIn post screenshots)

## 2. Install (once)
```powershell
cd "C:\path\to\Job Hunting"
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m playwright install chromium
copy .env.example .env      # then fill in GMAIL_SENDER, GMAIL_APP_PASSWORD, GEMINI_API_KEY
```
Copy `profile.example.yaml` to `profile.yaml` and fill in your details, target roles, regions and answers. Put your CV at `output/CV.pdf`.

Optional: run the pipeline once per day at logon:
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File setup_hunter.ps1
```

## 3. Run the dashboard
```powershell
.venv\Scripts\python -X utf8 -m outreach.launch
```
Open http://127.0.0.1:5057. **Today** shows what needs you.

## 4. What it does
- **Find jobs:** LinkedIn public job search (posted within 1h to 7 days, ranked for Gulf/PK time zones), LinkedIn alert emails, Greenhouse/Lever/Ashby boards, JobSpy.
- **Every job, any source, has the same options** (`/jobs/all`, `/job/<id>`):
  apply yourself, auto-apply after approval, cold email HR with your CV, or ask a connection for a referral.
- **HR emails:** found in the job text, your saved contacts and the company website; you pick one and a draft is written.
- **Apply from a LinkedIn post** (link, text or screenshot) → email draft with CV.
- **Startup cold pitches** and follow-ups.
- Approval queue → auto-apply (dry-run first) and Send for emails.

Full Roman-Urdu guide: `GUIDE.md` (also at `/guide` in the dashboard).


## 5. Tests
```powershell
.venv\Scripts\python -X utf8 -m pytest -q
```

Not included in this package (personal / generated): `.env`, `data/` (database, logs, CV outputs), `output/`, `.venv/`.
