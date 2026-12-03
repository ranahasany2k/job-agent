from outreach import matching
from outreach.llm import LLMError
from outreach.matching import heuristic_score, score_job, cv_text
from tests.helpers import fake_profile


def test_heuristic_scores_relevant_higher():
    p = fake_profile(target_roles=["Machine Learning Engineer"], skills=["PyTorch", "LLM", "Docker"])
    good = {"title": "ML Engineer", "description": "PyTorch LLM Docker"}
    bad = {"title": "Accountant", "description": "IFRS ledgers"}
    g = heuristic_score(good, p, "PyTorch")
    assert g["score"] >= 7 > heuristic_score(bad, p, "")["score"]
    assert any("title matches" in r for r in g["reasons"])
    assert g["backend"] == "heuristic"


def test_heuristic_missing_and_clamp():
    p = fake_profile(skills=["Python"])
    r = heuristic_score({"title": "x", "description": "Python Kubernetes Spark"}, p, "")
    assert "Kubernetes" in r["missing"] and "Python" not in r["missing"]
    assert 1 <= r["score"] <= 10


def test_llm_junk_falls_back(monkeypatch):
    monkeypatch.setattr(matching, "complete_json", lambda *a, **k: (_ for _ in ()).throw(LLMError("x")))
    r = score_job({"title": "ML Engineer", "description": "PyTorch"}, fake_profile(), "PyTorch")
    assert r["backend"] == "heuristic" and 1 <= r["score"] <= 10


def test_llm_score_clamped(monkeypatch):
    monkeypatch.setattr(matching, "complete_json", lambda *a, **k: {"score": 42, "reasons": "x"})
    r = score_job({"title": "t", "description": "d"}, fake_profile(), "")
    assert r["score"] == 10 and isinstance(r["reasons"], list)
    assert r["backend"] != "heuristic"


def test_llm_bad_score_and_reasons_cut(monkeypatch):
    monkeypatch.setattr(matching, "complete_json",
                        lambda *a, **k: {"score": "8", "reasons": list("abcde"), "missing": ["Go"]})
    r = score_job({"title": "t", "description": "d"}, fake_profile(), "")
    assert r["score"] == 8 and r["reasons"] == ["a", "b", "c"] and r["missing"] == ["Go"]
    monkeypatch.setattr(matching, "complete_json", lambda *a, **k: {"score": "high"})
    assert score_job({"title": "t", "description": "d"}, fake_profile(), "")["backend"] == "heuristic"


def test_prompt_truncates_jd(monkeypatch):
    seen = {}
    monkeypatch.setattr(matching, "complete_json", lambda prompt, *a, **k: seen.setdefault("p", prompt) and {"score": 5})
    score_job({"title": "t", "description": "z" * 20000}, fake_profile(), "")
    assert seen["p"].count("z") <= 6000


def test_cv_text_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(matching, "load_profile", lambda: fake_profile(cv_path=tmp_path / "nope.pdf"))
    matching._read_pdf.cache_clear()
    assert cv_text() == ""


def test_score_job_non_llm_exception_falls_back_to_heuristic(monkeypatch):
    monkeypatch.setattr(matching, "complete_json", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    r = score_job({"title": "ML Engineer", "description": "PyTorch"}, fake_profile(), "PyTorch")
    assert r["backend"] == "heuristic" and 1 <= r["score"] <= 10

    monkeypatch.setattr(matching, "complete_json", lambda *a, **k: ["unexpected list"])
    r2 = score_job({"title": "ML Engineer", "description": "PyTorch"}, fake_profile(), "PyTorch")
    assert r2["backend"] == "heuristic" and 1 <= r2["score"] <= 10
