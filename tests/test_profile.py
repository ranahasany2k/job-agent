import pytest
from pathlib import Path

from outreach.profile import find_answer, load_profile, normalize_question, save_answer
from tests.helpers import fake_profile

ROOT = Path(__file__).resolve().parent.parent


def test_find_answer_fuzzy(tmp_profile):
    save_answer("Do you require visa sponsorship?", "Yes")
    assert find_answer("do you require VISA sponsorship ?") == "Yes"
    assert find_answer("What is your favourite colour?") is None


def test_save_answer_persists(tmp_profile):
    save_answer("Notice period?", "1 month")
    assert load_profile().answers[normalize_question("Notice period?")] == "1 month"


def test_save_answer_preserves_other_keys(tmp_profile):
    before = load_profile()
    save_answer("Notice period?", "1 month")
    after = load_profile()
    assert after.name == before.name and after.skills == before.skills


def test_profile_has_no_secrets():
    for name in ("profile.yaml", "profile.example.yaml"):
        f = ROOT / name
        if f.is_file():
            text = f.read_text(encoding="utf-8").lower()
            assert "password" not in text and "api_key" not in text
    text = ""
    assert "password" not in text and "api_key" not in text


def test_fake_profile_overrides():
    p = fake_profile(phone="+92300", relocation=True)
    assert p.phone == "+92300" and p.relocation is True


def test_fuzzy_rejects_different_country(tmp_profile):
    save_answer("Are you authorized to work in the US?", "Yes")
    assert find_answer("Are you authorized to work in the UK?") is None


def test_fuzzy_rejects_negation(tmp_profile):
    save_answer("Do you require sponsorship?", "Yes")
    assert find_answer("Do you not require sponsorship?") is None


def test_fuzzy_rejects_digit_difference(tmp_profile):
    save_answer("Do you have 5 years of Python experience?", "Yes")
    assert find_answer("Do you have 8 years of Python experience?") is None


def test_fuzzy_allows_stopword_difference(tmp_profile):
    save_answer("Do you require visa sponsorship?", "Yes")
    assert find_answer("Do you require a visa sponsorship") == "Yes"
    assert find_answer("DO YOU REQUIRE  VISA SPONSORSHIP!!") == "Yes"


def test_empty_fields_load_as_unknown(tmp_profile):
    tmp_profile.write_text(
        "name: X\nemail: ''\nphone: ''\nyears_experience: {}\nsalary: {}\nnotice_period: ''\nvisa: {}\nrelocation:\n",
        encoding="utf-8",
    )
    p = load_profile()
    assert p.email == "" and p.phone == "" and p.notice_period == ""
    assert p.salary == {} and p.visa == {} and p.years_experience == {}
    assert p.relocation is None
    assert fake_profile().relocation is None


def test_answers_normalized_and_stringified_on_load(tmp_profile):
    tmp_profile.write_text(
        "name: X\nanswers:\n  'Notice Period?': 30\n  Relocate?: Yes\n  Remote?: no\n  Sure: 'Maybe'\n",
        encoding="utf-8",
    )
    a = load_profile().answers
    assert a == {"notice period": "30", "relocate": "Yes", "remote": "No", "sure": "Maybe"}
    assert find_answer("relocate") == "Yes"


def test_save_answer_atomic(tmp_profile, monkeypatch):
    import outreach.profile as prof
    before = tmp_profile.read_text(encoding="utf-8")

    def boom(*a, **k):
        raise OSError("replace failed")

    monkeypatch.setattr(prof.os, "replace", boom)
    with pytest.raises(OSError):
        save_answer("Q?", "A")
    assert tmp_profile.read_text(encoding="utf-8") == before
    assert [f.name for f in tmp_profile.parent.iterdir()] == ["profile.yaml"]
