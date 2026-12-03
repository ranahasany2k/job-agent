import shutil
from pathlib import Path

import pytest

from outreach import tailor as tailor_mod
from outreach.llm import LLMError
from outreach.tailor import _esc, ground_skills, tailor
from tests.helpers import fake_profile

JOB = {"company": "Acme", "title": "ML Engineer", "description": "PyTorch"}


def raise_llm_error(*a, **k):
    raise LLMError("down")


def no_pdf(monkeypatch):
    monkeypatch.setattr(tailor_mod, "compile_latex", lambda tex, out: None)


def test_invented_skill_dropped():
    kept, dropped = ground_skills(["PyTorch", "Kubernetes"], "PyTorch Docker", fake_profile(skills=["Docker"]))
    assert kept == ["PyTorch"] and dropped == ["Kubernetes"]


def test_tailor_never_empty_when_llm_down(monkeypatch, tmp_path):
    monkeypatch.setattr(tailor_mod, "complete_json", raise_llm_error)
    no_pdf(monkeypatch)
    r = tailor(JOB, fake_profile(), "PyTorch", tmp_path)
    assert Path(r["cv_docx"]).exists() and len(r["cover_letter"]) > 200 and "Acme" in r["cover_letter"]
    assert "ML Engineer" in r["cover_letter"]
    assert "llm_fallback" in r["flags"] and "pdf_not_built" in r["flags"] and r["cv_pdf"] is None
    assert Path(r["cv_docx"]).parent.name.startswith("acme_ml-engineer_")
    assert Path(r["cv_docx"]).name == "CV_Test_User_Acme.docx"


def test_cover_letter_numbers_grounded(monkeypatch, tmp_path):
    no_pdf(monkeypatch)
    monkeypatch.setattr(tailor_mod, "complete_json", lambda *a, **k: {
        "summary": "s", "skills": ["PyTorch"], "cover_letter": "I improved accuracy by 37% at Acme."})
    r = tailor({"company": "Acme", "title": "t", "description": ""}, fake_profile(), "PyTorch", tmp_path)
    assert any("37%" in f for f in r["flags"])


def test_backed_numbers_not_flagged_and_unbacked_bullet_flagged(monkeypatch, tmp_path):
    no_pdf(monkeypatch)
    monkeypatch.setattr(tailor_mod, "complete_json", lambda *a, **k: {
        "summary": "Cut costs by $4,000/month", "skills": ["PyTorch", "Kubernetes"],
        "experience_bullets": {"Example AI Co": ["Grew revenue 450%"]},
        "cover_letter": "I shrank an image from 70GB to 4.8GB. " + "x" * 10})
    r = tailor(JOB, fake_profile(), "PyTorch 99%", tmp_path)
    assert "dropped skill: Kubernetes" in r["flags"]
    assert any("450%" in f for f in r["flags"])
    assert not any("4,000" in f or "70GB" in f for f in r["flags"])
    assert "llm_fallback" not in r["flags"]


def test_empty_profile_fields_omitted(monkeypatch, tmp_path):
    monkeypatch.setattr(tailor_mod, "complete_json", raise_llm_error)
    seen = {}

    def fake_compile(tex, out):
        seen["tex"] = tex.read_text("utf-8")
        return None

    monkeypatch.setattr(tailor_mod, "compile_latex", fake_compile)
    tailor(JOB, fake_profile(email="", phone=""), "PyTorch", tmp_path)
    assert "None" not in seen["tex"] and "@" not in seen["tex"]


def test_esc_and_jinja_injection_safe():
    assert _esc("50% & a_b #1 {x} \\") == r"50\% \& a\_b \#1 \{x\} \textbackslash{}"
    out = tailor_mod.render_latex({"name": "A & B", "contact": "", "summary": "\\VAR{x} 100%", "skills": ["C#"],
                                   "experience": [], "education": []})
    assert r"A \& B" in out and r"100\%" in out and r"C\#" in out


@pytest.mark.skipif(shutil.which("pdflatex") is None, reason="pdflatex not installed")
def test_real_pdf_built(monkeypatch, tmp_path):
    monkeypatch.setattr(tailor_mod, "complete_json", raise_llm_error)
    r = tailor(JOB, fake_profile(email="a@b.co"), "PyTorch", tmp_path)
    assert r["cv_pdf"] and Path(r["cv_pdf"]).read_bytes()[:4] == b"%PDF"
    assert "pdf_not_built" not in r["flags"]
    assert not list(Path(r["cv_pdf"]).parent.glob("*.aux")) and not list(Path(r["cv_pdf"]).parent.glob("*.log"))


def test_oserror_from_llm_falls_back(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise FileNotFoundError("agy missing")
    monkeypatch.setattr(tailor_mod, "complete_json", boom)
    no_pdf(monkeypatch)
    r = tailor(JOB, fake_profile(), "PyTorch", tmp_path)
    assert Path(r["cv_docx"]).exists() and len(r["cover_letter"]) > 200 and "llm_fallback" in r["flags"]


def test_stale_pdf_removed_when_build_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(tailor_mod, "complete_json", raise_llm_error)
    r1 = tailor(JOB, fake_profile(), "PyTorch", tmp_path)
    pdf = Path(r1["cv_docx"]).with_suffix(".pdf")
    pdf.write_bytes(b"%PDF-stale")
    monkeypatch.setattr(tailor_mod.shutil, "which", lambda n: "fake")

    def fail(*a, **k):
        raise OSError("nope")
    monkeypatch.setattr(tailor_mod.subprocess, "run", fail)
    r = tailor(JOB, fake_profile(), "PyTorch", tmp_path)
    assert r["cv_pdf"] is None and "pdf_not_built" in r["flags"] and not pdf.exists()


def test_same_company_title_different_jobs_get_different_folders(monkeypatch, tmp_path):
    monkeypatch.setattr(tailor_mod, "complete_json", raise_llm_error)
    no_pdf(monkeypatch)
    a = tailor({**JOB, "location": "Dubai"}, fake_profile(), "x", tmp_path)
    b = tailor({**JOB, "location": "Riyadh"}, fake_profile(), "x", tmp_path)
    c = tailor({**JOB, "id": 7}, fake_profile(), "x", tmp_path)
    d = tailor({**JOB, "id": 8}, fake_profile(), "x", tmp_path)
    folders = {Path(r["cv_docx"]).parent for r in (a, b, c, d)}
    assert len(folders) == 4


class _Boom(dict):
    def get(self, *a, **k):
        raise RuntimeError("bad dict")


@pytest.mark.parametrize("bad,expect_flag", [
    ({"skills": 5, "experience_bullets": "x", "cover_letter": None, "summary": object()}, "cover_letter_template"),
    ({"skills": ["PyTorch"], "experience_bullets": {1: ["a"]}, "cover_letter": "z", "summary": "s"}, "llm_fallback"),
    (_Boom(a=1), "llm_fallback"),
])
def test_malformed_llm_fields_fall_back(monkeypatch, tmp_path, bad, expect_flag):
    monkeypatch.setattr(tailor_mod, "complete_json", lambda *a, **k: bad)
    no_pdf(monkeypatch)
    r = tailor(JOB, fake_profile(), "PyTorch", tmp_path)
    assert Path(r["cv_docx"]).exists() and len(r["cover_letter"]) > 200
    assert expect_flag in r["flags"]


def test_unsanitizable_id_uses_hash_suffix(monkeypatch, tmp_path):
    monkeypatch.setattr(tailor_mod, "complete_json", raise_llm_error)
    no_pdf(monkeypatch)
    r = tailor({**JOB, "id": "///"}, fake_profile(), "x", tmp_path)
    assert not Path(r["cv_docx"]).parent.name.endswith("_x")
    assert len(Path(r["cv_docx"]).parent.name.rsplit("_", 1)[1]) == 8


def test_unbacked_numbers_word_boundary():
    assert tailor_mod._unbacked_numbers("Improved latency by 45%", "Grew revenue 450%") == ["45%"]
    assert tailor_mod._unbacked_numbers("Improved latency by 450%", "Grew revenue 450%") == []
    assert tailor_mod._unbacked_numbers("Reduced image by 8GB", "from 70GB to 4.8GB") == ["8GB"]
