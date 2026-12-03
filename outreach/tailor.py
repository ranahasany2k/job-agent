"""Grounded CV tailoring (DOCX + LaTeX PDF) and cover letter. Never invents facts: skills are checked
against the CV/profile, numbers against the CV and candidate facts. Works without an LLM."""
from __future__ import annotations

import hashlib
import logging
import re
import shutil
import subprocess
from pathlib import Path

import jinja2

from .agents import _NUM_RE, candidate_facts
from .db import slugify
from .llm import LLMError, complete_json
from .profile import Profile
from .settings import CANDIDATE_PROFILE

log = logging.getLogger("outreach.tailor")
TEMPLATE_DIR = Path(__file__).parent / "templates_cv"
_SMALL = {"1", "2", "3", "10", "15", "20", "30"}
_UNICODE = {"–": "--", "—": "---", "‘": "'", "’": "'", "“": "``", "”": "''",
            "•": "-", " ": " "}

SCHEMA_HINT = ('{"summary": str, "skills": [str], "experience_bullets": {"<company name>": [str]}, '
               '"cover_letter": str}')


def _esc(text) -> str:
    """Escape special LaTeX characters."""
    text = str(text if text is not None else "")
    for k, v in _UNICODE.items():
        text = text.replace(k, v)
    text = text.replace("\\", "\x00BS\x00")
    for char, cmd in [("&", r"\&"), ("%", r"\%"), ("$", r"\$"), ("#", r"\#"), ("_", r"\_"),
                      ("{", r"\{"), ("}", r"\}"), ("~", r"\textasciitilde{}"), ("^", r"\textasciicircum{}")]:
        text = text.replace(char, cmd)
    return text.replace("\x00BS\x00", r"\textbackslash{}")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9+#]+", " ", (s or "").lower()).strip()


def ground_skills(skills: list[str], cv: str, profile: Profile) -> tuple[list[str], list[str]]:
    """Keep only skills present in the CV text or profile.skills; returns (kept, dropped)."""
    corpus = f" {_norm(cv)} "
    known = {_norm(s) for s in profile.skills}
    kept, dropped, seen = [], [], set()
    for s in skills or []:
        s = str(s).strip()
        n = _norm(s)
        if not n or n in seen:
            continue
        seen.add(n)
        (kept if (n in known or f" {n} " in corpus) else dropped).append(s)
    return kept, dropped


def _unbacked_numbers(text: str, allowed_text: str) -> list[str]:
    """Numbers/percentages in text that appear nowhere in allowed_text (agents.grounding_flags can only
    check against company research, not the candidate's CV, so this is the CV-side equivalent)."""
    corpus = (allowed_text or "").lower().replace(",", "")
    out = []
    no_urls = re.sub(r"https?://\S+", " ", text or "")
    for raw in dict.fromkeys(_NUM_RE.findall(no_urls)):
        tok = raw.strip().lower().replace(",", "")
        core = re.sub(r"[^\d.]", "", tok).strip(".")
        if not core:
            continue
        if core in _SMALL and "%" not in tok and "$" not in tok:
            continue
        if not re.search(rf"(?<![\d.]){re.escape(core)}(?![\d.])", corpus):
            out.append(raw.strip())
    return out


def _allowed_text(cv: str, profile: Profile) -> str:
    return "\n".join([cv or "", candidate_facts(), " ".join(map(str, profile.skills)),
                      " ".join(f"{k} {v}" for k, v in (profile.years_experience or {}).items())])


def _experience() -> list[dict]:
    return [{"role": e.get("role", ""), "company": e.get("company", ""), "period": e.get("period", ""),
             "bullets": list(e.get("highlights", []))} for e in CANDIDATE_PROFILE.get("verified_experience", [])]


def _education() -> list[dict]:
    return [{"degree": e.get("degree", ""), "institution": e.get("institution", ""),
             "period": e.get("period", ""), "gpa": e.get("gpa", "")} for e in CANDIDATE_PROFILE.get("education", [])]


def fallback_cover_letter(job: dict, profile: Profile) -> str:
    company, title = job.get("company") or "your company", job.get("title") or "open"
    parts = [f"Dear Hiring Team at {company},", "",
             f"I am writing to apply for the {title} position at {company}."]
    bio = []
    if profile.location:
        bio.append(f"I am based in {profile.location}")
    if profile.target_roles:
        bio.append(f"my work focuses on {', '.join(profile.target_roles[:3])}")
    if bio:
        parts.append(" and ".join(bio) + ".")
    if profile.skills:
        parts.append(f"My core technical skills include {', '.join(map(str, profile.skills[:8]))}.")
    parts += [f"I would welcome the opportunity to discuss how my background fits what {company} needs "
              f"for the {title} role, and I am happy to share my CV and any further details you require.",
              "", "Sincerely,", profile.name]
    return "\n".join(parts)


def _prompt(job: dict, profile: Profile, cv: str, role_keys: list[str]) -> str:
    return (
        "Tailor this candidate's CV and write a cover letter for the job. STRICT RULES: use ONLY facts in the CV "
        "and candidate facts below; never invent employers, skills, tools, numbers or achievements; the summary "
        "and bullets may only rephrase existing CV content; skills must be chosen from the CV/profile skills.\n\n"
        f"JOB: {job.get('title')} at {job.get('company')}\n{(job.get('description') or '')[:3000]}\n\n"
        f"CANDIDATE FACTS:\n{candidate_facts()}\n\nPROFILE SKILLS: {', '.join(map(str, profile.skills))}\n\n"
        f"CV TEXT:\n{(cv or '')[:6000]}\n\n"
        f"experience_bullets keys must be exactly these company names: {role_keys}.")


def build_docx(ctx: dict, path: Path) -> Path:
    import docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt, RGBColor

    blue = RGBColor(26, 60, 107)
    doc = docx.Document()
    for s in doc.sections:
        s.top_margin = s.bottom_margin = Inches(0.6)
        s.left_margin = s.right_margin = Inches(0.75)
    doc.styles["Normal"].font.name = "Arial"
    doc.styles["Normal"].font.size = Pt(10.5)

    hp = doc.add_paragraph()
    hp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = hp.add_run(ctx["name"])
    r.bold, r.font.size, r.font.color.rgb = True, Pt(16), blue
    if ctx["contact"]:
        hp.add_run("\n" + ctx["contact"]).font.size = Pt(9.5)

    def header(title):
        p = doc.add_paragraph()
        p.paragraph_format.space_before, p.paragraph_format.space_after = Pt(10), Pt(3)
        p.paragraph_format.keep_with_next = True
        run = p.add_run(title)
        run.bold, run.font.size, run.font.color.rgb = True, Pt(11.5), blue

    def row(left, right, bold=True, italic=False):
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(1)
        p.paragraph_format.tab_stops.add_tab_stop(Inches(6.9))
        a = p.add_run(left)
        a.bold, a.italic = bold, italic
        if right:
            p.add_run("\t" + right).italic = True

    if ctx["summary"]:
        header("Professional Summary")
        doc.add_paragraph(ctx["summary"])
    if ctx["skills"]:
        header("Technical Skills")
        doc.add_paragraph(", ".join(ctx["skills"]))
    if ctx["experience"]:
        header("Work Experience")
        for e in ctx["experience"]:
            row(e["role"], e["period"])
            row(e["company"], "", bold=False, italic=True)
            for b in e["bullets"]:
                doc.add_paragraph(b, style="List Bullet")
    if ctx["education"]:
        header("Education")
        for ed in ctx["education"]:
            row(ed["degree"], ed["period"])
            row(ed["institution"] + (f"  |  GPA: {ed['gpa']}" if ed["gpa"] else ""), "", bold=False)
    doc.save(str(path))
    return path


def render_latex(ctx: dict) -> str:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATE_DIR)),
        block_start_string=r"\BLOCK{", block_end_string="}",
        variable_start_string=r"\VAR{", variable_end_string="}",
        comment_start_string=r"\#{", comment_end_string="}",
        trim_blocks=True, lstrip_blocks=True, autoescape=False, keep_trailing_newline=True)
    env.filters["esc"] = _esc
    return env.get_template("cv.tex.j2").render(**ctx)


def compile_latex(tex_path: Path, out_dir: Path) -> Path | None:
    """Compile with pdflatex (lualatex as fallback). Returns the PDF path or None; never raises."""
    pdf = out_dir / (tex_path.stem + ".pdf")
    pdf.unlink(missing_ok=True)  # never return a stale build
    for compiler in ("pdflatex", "lualatex"):
        exe = shutil.which(compiler)
        if not exe:
            continue
        try:
            subprocess.run([exe, "-interaction=nonstopmode", "-halt-on-error", tex_path.name],
                           cwd=str(out_dir), capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
        except (subprocess.TimeoutExpired, OSError):
            continue
        finally:
            for ext in (".aux", ".log", ".out"):
                (out_dir / (tex_path.stem + ext)).unlink(missing_ok=True)
        if pdf.exists() and pdf.stat().st_size > 0:
            return pdf
        pdf.unlink(missing_ok=True)
    return None


def _fname(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s or "").strip("_")[:40] or "x"


def tailor(job: dict, profile: Profile, cv: str, out_dir: Path) -> dict:
    flags: list[str] = []
    experience = _experience()
    role_keys = [e["company"] for e in experience]
    summary, letter = "", ""
    skills, _ = ground_skills(list(profile.skills), cv, profile)

    try:
        data = complete_json(_prompt(job, profile, cv, role_keys), SCHEMA_HINT)
        if not isinstance(data, dict):
            raise LLMError("LLM returned non-object")
        # Extract everything into locals first; commit only if the whole dict was readable.
        allowed = _allowed_text(cv, profile)
        l_summary = data.get("summary") if isinstance(data.get("summary"), str) else ""
        raw = data.get("skills")
        raw_skills = [s for s in raw if isinstance(s, str)] if isinstance(raw, list) else []
        l_skills, l_flags = skills, []
        if raw_skills:
            l_skills, dropped = ground_skills(raw_skills, cv, profile)
            l_flags += [f"dropped skill: {d}" for d in dropped]
        bullets = data.get("experience_bullets") if isinstance(data.get("experience_bullets"), dict) else {}
        by_key = {_norm(k): v for k, v in bullets.items() if isinstance(v, list)}
        l_exp = [dict(e) for e in experience]
        for e in l_exp:
            new = [b for b in by_key.get(_norm(e["company"]), []) if isinstance(b, str) and b.strip()]
            if new:
                e["bullets"] = new
        texts = [l_summary] + [b for e in l_exp for b in e["bullets"]]
        for n in dict.fromkeys(n for t in texts for n in _unbacked_numbers(t, allowed)):
            l_flags.append(f"unbacked number in CV: {n}")
        l_letter = data.get("cover_letter") if isinstance(data.get("cover_letter"), str) else ""
        if l_letter.strip():
            for n in _unbacked_numbers(l_letter, allowed):
                l_flags.append(f"unbacked number in cover letter: {n}")
        summary, skills, experience, letter = l_summary, l_skills, l_exp, l_letter
        flags += l_flags
    except Exception as e:  # LLMError, missing binary (OSError), malformed fields: never block a CV
        log.warning("LLM tailoring failed, using fallback: %s", e)
        flags.append("llm_fallback")
        summary, letter = "", ""
    if not letter.strip():
        letter = fallback_cover_letter(job, profile)
        if "llm_fallback" not in flags:
            flags.append("cover_letter_template")

    contact = " | ".join(x for x in (profile.email, profile.phone, profile.location) if x)
    ctx = {"name": profile.name, "contact": contact, "summary": summary.strip(), "skills": skills,
           "experience": experience, "education": _education()}

    company, title = job.get("company") or "company", job.get("title") or "role"
    uniq = _fname(str(job["id"])) if job.get("id") not in (None, "") else ""
    if uniq in ("", "x"):
        basis = job.get("url") or f"{title}|{job.get('location') or ''}"
        uniq = hashlib.sha1(str(basis).encode("utf-8")).hexdigest()[:8]
    folder = Path(out_dir) / f"{slugify(company)[:40] or 'job'}_{slugify(title)[:40] or 'role'}_{uniq}"
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"CV_{_fname(profile.name)}_{_fname(company)}"
    docx_path = build_docx(ctx, folder / f"{stem}.docx")
    tex_path = folder / f"{stem}.tex"
    tex_path.write_text(render_latex(ctx), encoding="utf-8")
    try:
        pdf = compile_latex(tex_path, folder)
    except Exception:  # never let PDF problems break tailoring
        pdf = None
    tex_path.unlink(missing_ok=True)
    if pdf is None:
        flags.append("pdf_not_built")
    return {"cv_pdf": str(pdf) if pdf else None, "cv_docx": str(docx_path),
            "cover_letter": letter, "flags": flags}
