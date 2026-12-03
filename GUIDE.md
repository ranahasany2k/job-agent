# Job Hunter — Istemal ki Guide

Yeh system aap ke liye roz jobs dhoondta hai, har job ke liye CV + cover letter banata hai, companies ko email drafts likhta hai, aur **sirf wohi cheez apply/send karta hai jo aap ne approve ki ho**.

---

## 1. Poora flow ek nazar mein

```
PC on + login
   │  (3 minute baad, din mein sirf 1 dafa)
   ▼
[1] Fetch      → LinkedIn alert emails, Greenhouse/Lever/Ashby boards, JobSpy, Wellfound
[2] Score      → har job ko aap ki profile se 1-10 score; 7 se kam = skip
[3] Tailor     → achi jobs ke liye CV (PDF/DOCX) + cover letter
[4] Drafts     → companies ko cold email + 7 din baad follow-up drafts
   │
   ▼
[5] AAP: dashboard /queue par approve / edit / reject
   │
   ▼
[6] Executor   → approved jobs par apply (form bharta hai)
    Mailer     → approved emails bhejta hai (max 10/din)
   │
   ▼
[7] Jahan atke → /needs_you (aap jawab dein, phir dobara try)
```

Step 1-4 khud chalte hain. Step 5 hamesha aap karte hain. Step 6 aap ke button dabane par chalta hai.

---

## 2. Rozana ka kaam (5-10 minute)

1. PC on karein. 3 minute baad system khud chal jata hai (kuch minute lagte hain).
2. Dashboard kholein:
   ```
   cd "<project folder>"
   .venv\Scripts\python -X utf8 -m outreach.launch
   ```
   Browser mein: **http://127.0.0.1:5057** — pehle **Today** page khulta hai (sab kuch jo aaj aap ka intezar kar raha hai).
3. **`/queue` par 5 tabs hain:**
   - **Job applications:** LinkedIn, Indeed, Wellfound, ATS boards se aayi jobs — har card par source, kya ho chuka hai, aur Approve par kya hoga likha hota hai → Approve / Reject.
   - **Job emails:** aap ki paste ki hui job posts ya hiring contacts ke liye application emails → Approve / Reject.
   - **Startup pitches:** bina job opening wali startups (YC, HN, Product Hunt waghera) ko cold emails → agar email missing ho to yahin daal kar **Add email & approve** karein.
   - **Follow-ups:** pehle bheji emails ke follow-up drafts → Approve / Reject.
   - **Approved – ready to send:** email approve karne se send nahi hoti; woh is tab mein aati hai jahan se **Send now** dabana alag step hai.
4. **Har job par ek jaisi buttons** (All jobs, LinkedIn Jobs, Today, Review queue, Needs you — har source ki job par):
   - **Apply yourself ↗** — posting khol kar khud apply karein, phir job page par **Mark as applied**.
   - **Email HR** — us job ka page khulta hai: recruiter/HR/careers emails (job ke text, aap ke saved contacts, company website se) — ek chunein ya khud likhein → **Draft cold email with CV** → draft **Review queue → Job emails** mein aata hai; Approve + **Send now** par CV ke saath jaata hai.
   - **Connections (n)** — us company mein aap ke saved LinkedIn log (HR pehle) + LinkedIn search links (1st-degree, Recruiters/HR, Hiring managers) + **Draft referral message**.
   - **All options** — job page jahan chaaron raste ek jagah: khud apply, auto-apply, cold email HR, connection se referral.
5. **LinkedIn Jobs** page par **Posted within** mein 1h / 3h / 5h / 12h / 24h / 3 din / 7 din chun sakte hain (taaza jobs = kam applicants). Neeche **Find HR emails & draft** button top 5/10/20 companies ke liye HR emails dhoond kar CV wali cold-email drafts bana deta hai (bhejta kuch nahi).
6. Pehli dafa **"dry-run" tick karke** "Start executor" dabayein — form bharega magar Submit nahi karega. Theek lage to dry-run hata kar dobara Start.
6. **/needs_you** check karein — jahan system atka hai (sawal, login, CAPTCHA, ya manual check), wahan action lein.
7. **/linkedin** check karein — message drafts approve karein, **"Open & Send"** se profile khol kar khud send karein, phir **"Mark sent"** dabayein.

---

## 3. Dashboard pages (http://127.0.0.1:5057)

| Page | Kya hai |
|---|---|
| `/today` | **Today:** Aaj ke kaam ek list mein (ready to send, needs you, review, top jobs) |
| `/jobs/all` | **All jobs:** Har source ki har job (search, source, status filter) aur har row par Apply yourself / Email HR / Connections |
| `/job/<id>` | **Job page:** Ek job ke saare raste: khud apply, auto-apply, HR ko cold email (emails dhoondna + draft), connections se referral |
| `/queue` | **Queue:** Rozana approval. Executor ka Start / Pause / Stop yahin hai |
| `/needs_you` | **Needs you:** Retryable rows (sawal ka jawab dein → job dobara queue mein) aur terminal rows (`"submitted? check manually"`, `"submission state unknown: ..."` → sirf **Mark applied** ya **Skip**) |
| `/jobs` | **Add job / post:** naya job link ya LinkedIn post paste karne ke forms |
| `/companies` | **Outreach:** Outreach wali companies, un ke emails aur drafts (`/company/<id>` par tafseel) |
| `/linkedin` | **LinkedIn:** Drafts → Approve → **"Open & Send"** (profile kholta + text copy karta hai, aap khud send karein) → **"Mark sent"**. Replies Gmail LinkedIn notification emails se detect hoti hain; jo match na hon woh unmatched list mein resolve karein |
| `/connections` | **Connections:** Tracked job companies ke liye 1-click LinkedIn people-search links (connections, recruiters, leaders), aur mile hue logon ka profile URL paste karke message/note draft banayein |
| `/stats` | **Stats:** Rozana applications, emails, aur LinkedIn replies ka hisab |
| `/setup` | **Setup:** `.env` keys (sirf naam), packages, browser, profile, logins aur daily caps ki halat |
| `/guide` | **Guide:** Yehi istemal ki guide |
| `/runs` | **Pipeline runs:** Pichli runs ka record (kitni fetch, kitni prepare) |

Dashboard sirf aap ke PC par chalta hai (127.0.0.1) — bahar se koi nahi khol sakta.

### LinkedIn Connections (Company-first Outreach)
1. LinkedIn ke Dec 2026 data export mein ab company aur job title nahi aate, is liye ab hum target companies se shuru karte hain.
2. Dashboard par **/connections** kholein — har target company card par 3 search buttons hain: **My connections here**, **Recruiters / HR**, aur **Leaders**.
3. Apne browser mein search khol kar sahi shakhs ka profile URL (`/in/...`) copy karein (koi scraping ya auto-fetch nahi hota).
4. Usi company card ke **Add a person you found** form mein URL, naam, position aur degree (1st ya 2nd–3rd) daal kar **Save & draft** dabayein.
5. 1st-degree ke liye message draft aur 2nd–3rd degree ke liye 300-char connection note draft **/linkedin** par save ho jata hai jahan se aap **Open & Send** se khud bhej sakte hain.
6. *(Optional)* Agar aap ke paas Dec 2026 se pehle ki `Connections.csv` export ho to page ke neeche collapsed section se import kar sakte hain.

---

## 4. Commands (Job Hunting folder se, `.venv` ke saath)

Project apne alag virtual environment `.venv` se chalta hai (`run_hunter_nightly.bat` bhi `.venv\Scripts\python.exe` use karta hai).

| Command | Kaam |
|---|---|
| `.venv\Scripts\python -X utf8 -m outreach.launch` | Dashboard start |
| `.venv\Scripts\python -X utf8 -m outreach.hunter run` | Abhi fetch + tailor + drafts (kuch apply/send nahi hota) |
| `.venv\Scripts\python -X utf8 -m outreach.hunter run --max-prepare 5` | Sirf 5 jobs tailor karo (jaldi test ke liye) |
| `.venv\Scripts\python -X utf8 -m outreach.hunter status` | Kitni jobs/emails pending, aaj kitni sent/apply |
| `.venv\Scripts\python -X utf8 -m outreach.hunter executor --dry-run` | Approved jobs ke form bharo, Submit se pehle ruko |
| `.venv\Scripts\python -X utf8 -m outreach.hunter executor` | Approved jobs par asal apply |
| `.venv\Scripts\python -X utf8 -m outreach.setup_cli check` | Setup theek hai ya nahi (packages, profile, logins) |
| `.venv\Scripts\python -X utf8 -m outreach.setup_cli login linkedin` | LinkedIn login save karna (aap khud login karte hain) |
| `.venv\Scripts\python -X utf8 -m outreach.setup_cli login wellfound` | Wellfound login save karna |

**Venv dobara banana / reinstall karna:**
```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

---

## 5. Limits, engines aur rules (aap ki hifazat ke liye)

- **Apply engines:**
  - **LinkedIn Easy Apply:** `easy_apply` engine. (LinkedIn external jobs → `/needs_you`)
  - **Wellfound:** `wellfound` engine.
  - **Greenhouse / Lever / Ashby:** deterministic `ats_apply` engine (agar form samajh na aaye to bina Submit dabaye AI agent par fallback).
  - **Workday:** khud apply nahi karta → `/needs_you` (`account_required`).
  - **Baqi saari sites:** AI agent (`browser-use` + Gemini) sirf form bharta hai; Submit hamara code approval re-check kar ke khud click karta hai.
- **Apply limit:** LinkedIn 15/din, baqi sites 25/din. Har apply ke beech 25-90 second ka waqfa (insaan jaisa).
- **AI Agent limit aur Gemini key:** Agent ki rozana limit **15/din** (`HUNTER_AGENT_CAP`) hai. Agar Gemini quota error aaye to agent us din ke liye pause ho jata hai. Mashwara hai ke alag low-quota `GEMINI_API_KEY` use karein. Agar `.env` mein `GEMINI_API_KEY` na ho to agent jobs `/needs_you` (`"agent_unavailable"`) mein chali jati hain.
- **Email limit:** 10/din (sab qism ki emails mila kar).
- **Ek company ko:** 30 din mein max 1 pitch + 1 follow-up. Job application email pitch ke kam az kam 14 din baad. Follow-up 7 din baad, sirf ek.
- **Score:** 7/10 se kam wali job skip.
- **Regions:** Saudi Arabia, UAE, Remote, Pakistan.
- System **kabhi nahi**: account banata hai, password type karta hai, CAPTCHA solve karta hai, linkedin.com scrape karta hai, bina approval kuch bhejta/submit karta hai, ya koi fact apni taraf se banata hai.
- Form ke sawalon ke jawab **sirf `profile.yaml`** se. Jo wahan nahi → `/needs_you`.

---

## 6. Aap ki settings kahan hain

| File | Kya hai |
|---|---|
| `profile.yaml` | Aap ki maloomat: phone, skills, saal ka tajurba, salary, notice period, visa, target roles, regions, ATS companies list. **Yeh jitni poori, utne kam sawal atkenge.** |
| `profile.yaml` → `answers:` | Aam form sawalon ke pehle se tay jawab (jaise "Are you willing to relocate?") |
| `profile.yaml` → `ats_companies:` | Kin companies ke Greenhouse/Lever/Ashby board roz check hon |
| `.env` | Gmail sender + app password, aur `GEMINI_API_KEY` (agent apply ke liye; user khud add kare) — secret, kabhi share na karein |
| `output/CV.pdf` (ya `output/` mein koi bhi `*CV*.pdf`) | Base CV |

Abhi khaali hain: **phone, email, salary, notice_period, years_experience, visa, answers** — inhein bharna sab se zaroori hai.

---

## 7. Data kahan jata hai

| Jagah | Kya |
|---|---|
| `data/hunter.db` | Saara record (jobs, applications, drafts, companies) — SQLite |
| `data/logs/nightly.log` | Roz ki run ka log |
| `data/logs/last_run.txt` | Aaj run ho chuki ya nahi (isay delete karein to aaj dobara chalegi) |
| `data/screenshots/` | Har apply attempt ki tasveer |
| `%LOCALAPPDATA%\JobHunter\sessions\` | LinkedIn/Wellfound login sessions |

---

## 8. Code ka naqsha (study ke liye)

| File | Kaam |
|---|---|
| `outreach/hunter.py` | Main command — `run`, `status`, `executor`, `migrate` |
| `outreach/discovery/linkedin_alerts.py` | Gmail (read-only) se LinkedIn job alerts parhna |
| `outreach/discovery/ats_boards.py` | Greenhouse / Lever / Ashby public boards |
| `outreach/discovery/jobspy_source.py` | JobSpy (Indeed etc.) |
| `outreach/discovery/wellfound.py` | Wellfound jobs |
| `outreach/matching.py` | Job ko profile se score karna |
| `outreach/tailor.py` + `templates_cv/` | CV + cover letter banana (LaTeX → PDF) |
| `outreach/queue.py` | Approval queue ka logic |
| `outreach/dashboard.py` + `templates/` | Website (Flask) |
| `outreach/executor.py` | Approved jobs ko ek ek kar ke apply karna |
| `outreach/apply/easy_apply.py` | LinkedIn Easy Apply form |
| `outreach/apply/wellfound_apply.py` | Wellfound apply |
| `outreach/apply/ats_apply.py` | Greenhouse / Lever / Ashby deterministic engine |
| `outreach/apply/agent_apply.py` + `agent_worker.py` | Baqi sites ke liye AI agent (`browser-use` + Gemini; sirf form bharta hai, Submit hamara code click karta hai) |
| `outreach/apply/answers.py` | Form sawal → profile se jawab (ya stop) |
| `outreach/apply/caps.py` | Rozana limits, agent daily cap, aur waqfa |
| `outreach/linkedin_msgs.py` | LinkedIn message drafts aur Gmail notifications se reply matching (manual send) |
| `outreach/research.py`, `pipeline.py`, `agents.py` | Company research + cold email likhna (critic debate ke saath) |
| `outreach/followups.py` | Follow-ups + "kis company ko kab email ho sakti hai" rules |
| `outreach/mailer.py` | Gmail SMTP se sirf approved email bhejna |
| `outreach/setup_cli.py` | Setup check + login save |
| `run_hunter_nightly.bat` / `setup_hunter.ps1` | Roz ki auto run / scheduler register |
| `tests/` | Tests — `.venv\Scripts\python -X utf8 -m pytest -q` |
| `docs/specs/2026-11-29-job-hunter-design.md` | Poora design document |

---

## 9. Masle aur hal

| Masla | Hal |
|---|---|
| Queue khaali | `nightly.log` dekhein; ya `.venv\Scripts\python -X utf8 -m outreach.hunter run` khud chalayein |
| Dashboard nahi khulta | `.venv\Scripts\python -X utf8 -m outreach.launch` |
| LinkedIn jobs "login" mein atak rahi | Session expire — `.venv\Scripts\python -X utf8 -m outreach.setup_cli login linkedin` dobara |
| Agent jobs `agent_unavailable` mein ja rahi | `.env` mein `GEMINI_API_KEY` add karein (alag low-quota key behtar hai) |
| Agent aaj ke liye ruk gaya (`agent_quota`) | Gemini quota limit poori ho gayi — agle din khud chalega |
| Bohat sawal `/needs_you` mein | `profile.yaml` ke khaali fields aur `answers:` bharein |
| `/needs_you` par terminal row (`submitted? check manually` / `submission state unknown: ...`) | Requeue nahi hogi — site par check karke **Mark applied** ya **Skip** dabayein |
| Aaj dobara run karna hai | `data/logs/last_run.txt` delete karein ya `.venv\Scripts\python -X utf8 -m outreach.hunter run` chalayein |
| Auto run band karna | Task Scheduler → `JobHunterNightly` → Disable |
| Email nahi ja rahi | `.venv\Scripts\python -X utf8 -m outreach.setup_cli check` — Gmail keys; daily 10 ki limit; company 30-din rule |
