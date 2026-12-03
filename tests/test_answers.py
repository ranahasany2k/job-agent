from outreach.apply.answers import answer_for, classify
from outreach.profile import load_profile, save_answer
from tests.helpers import fake_profile


def test_contact_from_profile():
    assert answer_for("Mobile phone number", "text", None, fake_profile(phone="+92300"), "") == "+92300"


def test_unknown_factual_returns_none():
    assert answer_for("How many years of Rust experience?", "number", None, fake_profile(years_experience={}), "") is None


def test_years_known():
    assert answer_for("Years of experience with Python", "number", None, fake_profile(years_experience={"python": 4}), "") == "4"


def test_freetext_uses_cover_letter():
    cl = "Dear team, " + "x" * 900
    a = answer_for("Why do you want to work here?", "textarea", None, fake_profile(), cl)
    assert a and a.startswith("Dear team") and len(a) <= 1000


def test_option_must_match():
    assert answer_for("Are you willing to relocate?", "select", ["Yes", "No"], fake_profile(relocation=True), "") == "Yes"
    assert answer_for("Pick a shift", "select", ["Night", "Day"], fake_profile(), "") is None


def test_saved_answer_wins(tmp_profile):
    save_answer("Expected salary (SAR)?", "15000")
    assert answer_for("Expected salary (SAR)", "text", None, load_profile(), "") == "15000"


def test_classify():
    assert classify("Email address") == "contact"
    assert classify("Tell us about yourself") == "freetext"
    assert classify("Do you need sponsorship?") == "factual"


def test_empty_fields_none():
    p = fake_profile()
    for q in ("Email", "Phone number", "Notice period", "Expected salary", "Do you require visa sponsorship?", "Willing to relocate?"):
        assert answer_for(q, "text", None, p, "") is None


def test_name_split():
    p = fake_profile(name="Aisha Noor Khan")
    assert answer_for("First name", "text", None, p, "") == "Aisha"
    assert answer_for("Last name", "text", None, p, "") == "Khan"
    assert answer_for("Full name", "text", None, p, "") == "Aisha Noor Khan"


def test_years_alias_and_case():
    p = fake_profile(years_experience={"Machine Learning": 3})
    assert answer_for("How many years of ML experience do you have?", "number", None, p, "") == "3"


def test_salary_currency():
    p = fake_profile(salary={"USD": "3000"})
    assert answer_for("Expected salary in SAR", "text", None, p, "") is None
    assert answer_for("Expected salary in USD", "text", None, p, "") == "3000"


def test_notice_visa_reloc():
    p = fake_profile(notice_period="30 days", visa={"sponsorship_required": False}, relocation=False)
    assert answer_for("What is your notice period?", "text", None, p, "") == "30 days"
    assert answer_for("Will you now or in the future require visa sponsorship?", "radio", ["Yes", "No"], p, "") is None
    assert answer_for("Willing to relocate?", "radio", ["Yes, I am willing", "No"], fake_profile(relocation=True), "") == "Yes, I am willing"


def test_option_exact_text_and_number_digits():
    assert answer_for("Email", "select", ["Foo@x.com", "b"], fake_profile(email="foo@x.com"), "") == "Foo@x.com"
    assert answer_for("Years of experience with Python", "number", None, fake_profile(years_experience={"python": "4 years"}), "") == "4"


def test_freetext_empty_cover_letter_none():
    assert answer_for("Why do you want to work here?", "textarea", None, fake_profile(), "") is None


def test_freetext_sentence_cut():
    cl = ("A sentence here. " * 100).strip()
    a = answer_for("Tell us about yourself", "textarea", None, fake_profile(), cl)
    assert len(a) <= 1000 and a.endswith(".")


def test_salary_no_currency_or_current_none():
    p = fake_profile(salary={"SAR": "15000"})
    assert answer_for("Expected salary", "text", None, p, "") is None
    assert answer_for("Expected salary in Riyal", "text", None, p, "") is None
    assert answer_for("Expected salary in JOD", "text", None, p, "") is None
    assert answer_for("Current salary (SAR)", "text", None, p, "") is None
    assert answer_for("Last drawn salary (SAR)", "text", None, p, "") is None
    assert answer_for("Expected salary (SAR)", "text", None, p, "") == "15000"


def test_contact_misrouting_none():
    p = fake_profile(name="Aisha Noor Khan", location="Lahore")
    for q in ("Company name", "Reference name", "University name", "Manager name"):
        assert answer_for(q, "text", None, p, "") is None
    assert answer_for("Full name", "text", None, p, "") == "Aisha Noor Khan"
    assert answer_for("Are you willing to work in this location?", "radio", ["Yes", "No"], p, "") is None
    assert answer_for("Current location", "text", None, p, "") == "Lahore"
    assert answer_for("Where are you based?", "text", None, p, "") == "Lahore"


def test_no_freetext_for_factual():
    p = fake_profile(notice_period="", years_experience={})
    cl = "Dear team, hello."
    assert answer_for("Tell us your notice period", "text", None, p, cl) is None
    assert answer_for("Please describe your years of Python experience", "number", None, p, cl) is None
    assert answer_for("Tell us about yourself", "number", None, p, cl) is None
    assert answer_for("Why do you want to work here?", "select", ["a"], p, cl) is None
    assert answer_for("Why do you want to work here?", "textarea", None, p, cl) == cl
    p2 = fake_profile(notice_period="30 days")
    assert answer_for("Tell us your notice period", "text", None, p2, cl) == "30 days"
    p3 = fake_profile(years_experience={"python": 4})
    assert answer_for("Please describe your years of Python experience", "number", None, p3, cl) == "4"


def test_visa_country():
    p = fake_profile(visa={"authorized_us": True})
    assert answer_for("Do you have a valid Saudi work permit?", "text", None, p, "") is None
    assert answer_for("Are you authorized to work in the US?", "text", None, p, "") == "Yes"
    assert answer_for("Are you authorized to work in this country?", "text", None, p, "") is None
    p2 = fake_profile(visa={"authorized_saudi": False})
    assert answer_for("Do you have a valid Saudi work permit?", "text", None, p2, "") == "No"
    p3 = fake_profile(visa={"authorized": True})
    assert answer_for("Are you legally authorized to work?", "text", None, p3, "") is None
    assert answer_for("Are you authorized to work in Saudi Arabia?", "text", None, p3, "") is None


def test_number_field_strict():
    assert answer_for("Mobile phone number", "number", None, fake_profile(phone="+92300"), "") is None
    p = fake_profile(notice_period="2 months")
    assert answer_for("Notice period in days", "number", None, p, "") is None
    assert answer_for("Notice period in months", "number", None, p, "") == "2"
    assert answer_for("Years of Python", "number", None, fake_profile(years_experience={"python": "3-5"}), "") is None


def test_alias_whole_skill_only():
    p = fake_profile(years_experience={"machine learning": 3})
    assert answer_for("Years of experience with Python and ML", "number", None, p, "") is None
    assert answer_for("Years of experience with ML", "number", None, p, "") == "3"


def test_textarea_factual_no_cover_letter():
    cl = "Dear team, I am excited to apply."
    assert answer_for("Tell us your notice period", "textarea", None, fake_profile(notice_period=""), cl) is None
    assert answer_for("Tell us your notice period", "textarea", None, fake_profile(notice_period="1 month"), cl) == "1 month"
    assert answer_for("Describe your visa status", "textarea", None, fake_profile(visa={}), cl) is None
    assert answer_for("Tell us your availability", "textarea", None, fake_profile(), cl) is None
    for q in (
        "Tell us your compensation expectations",
        "Tell us your pay rate",
        "Tell us your hourly rate",
        "Tell us your day rate",
        "Describe your residency status",
        "Tell us if you are a citizen",
        "Tell us where you are based in",
        "Tell us if you are legally eligible to work",
    ):
        assert answer_for(q, "textarea", None, fake_profile(), cl) is None
    assert answer_for("Why do you want to work here?", "textarea", None, fake_profile(), cl) == cl


def test_visa_unlisted_country_none():
    p_gen = fake_profile(visa={"authorized": True})
    assert answer_for("Are you authorized to work in India?", "text", None, p_gen, "") is None
    assert answer_for("Are you authorized to work in Japan?", "text", None, p_gen, "") is None
    assert answer_for("Are you authorized to work?", "text", None, p_gen, "") is None
    p_sa = fake_profile(visa={"authorized_saudi": True})
    assert answer_for("Are you authorized to work in Saudi Arabia?", "text", None, p_sa, "") == "Yes"


def test_visa_country_strict_ruling():
    p_gen = fake_profile(visa={"authorized": True})
    assert answer_for("Are you authorized to work in india?", "text", None, p_gen, "") is None
    assert answer_for("Are you authorized to work from India?", "text", None, p_gen, "") is None
    assert answer_for("Are you authorized to work?", "text", None, p_gen, "") is None

    assert answer_for("Are you authorized to work in Saudi Arabia and India?", "text", None, fake_profile(visa={"authorized_saudi": True}), "") is None
    assert answer_for("Are you authorized to work in Saudi Arabia and India?", "text", None, fake_profile(visa={"authorized_saudi": True, "authorized_india": True}), "") == "Yes"
    assert answer_for("Are you authorized to work in Saudi Arabia and India?", "text", None, fake_profile(visa={"authorized_saudi": True, "authorized_india": False}), "") is None

    assert answer_for("Do you need sponsorship to work in India?", "text", None, fake_profile(visa={"sponsorship_india": False}), "") == "No"
    assert answer_for("Can you work in the UK?", "text", None, fake_profile(visa={"right_to_work_uk": True}), "") is None
    assert answer_for("Do you require a visa for Ukraine?", "text", None, fake_profile(visa={"visa_uk": True}), "") is None

    cl = "Dear team, I am excited to apply."
    assert answer_for("Tell us about your right to work in the UK", "textarea", None, fake_profile(visa={}), cl) is None
    assert answer_for("Tell us about your right to work in the UK", "textarea", None, fake_profile(visa={"right_to_work_us": True}), cl) is None
    assert answer_for("Are you authorized to work in the us?", "text", None, fake_profile(visa={"authorized_us": True}), "") == "Yes"
    assert answer_for("Are you authorized to work in Saudi Arabia?", "text", None, fake_profile(visa={"authorized_saudi_arabia": True}), "") == "Yes"
    assert answer_for("Can you work in the UK?", "text", None, fake_profile(visa={"right_to_work_uk": "Settled status"}), "") is None


def test_number_field_no_phone_and_thousands():
    assert answer_for("Phone number", "number", None, fake_profile(phone="03001234567"), "") is None
    assert answer_for("Years of Python experience", "number", None, fake_profile(years_experience={}), "") is None
    assert answer_for("Years of Python experience", "number", None, fake_profile(years_experience={"python": 4}), "") == "4"
    assert answer_for("Expected salary (SAR)", "number", None, fake_profile(salary={"SAR": "15,000"}), "") == "15000"
    assert answer_for("Expected salary (SAR)", "number", None, fake_profile(salary={"SAR": "15,00"}), "") is None
    assert answer_for("Expected salary (PKR)", "number", None, fake_profile(salary={"PKR": "1,500,000"}), "") is None


def test_visa_requires_explicit_authorization_and_drops_america_alias():
    p_uae = fake_profile(visa={"uae_authorized": False})
    assert answer_for("Can you work from our Dubai office 5 days a week?", "radio", ["Yes", "No"], p_uae, "") is None
    p_pk = fake_profile(visa={"pakistan_authorized": True})
    assert answer_for("Can you work night shifts in Pakistan?", "radio", ["Yes", "No"], p_pk, "") is None
    p_uk = fake_profile(visa={"right_to_work_uk": True})
    assert answer_for("Can you work in the UK?", "text", None, p_uk, "") is None

    p_us = fake_profile(visa={"authorized_us": True})
    assert answer_for("Are you authorized to work in Latin America?", "radio", ["Yes", "No"], p_us, "") is None
    assert answer_for("Are you authorized to work in South America?", "radio", ["Yes", "No"], p_us, "") is None

    # Explicit authorization/eligibility/right/permit/sponsorship phrasings still work
    assert answer_for("Are you legally allowed to work in the UAE?", "radio", ["Yes", "No"], p_uae, "") == "No"
    assert answer_for("Are you eligible to work in the UK?", "radio", ["Yes", "No"], p_uk, "") == "Yes"
    assert answer_for("Are you authorized to work in the US?", "radio", ["Yes", "No"], p_us, "") == "Yes"


def test_phone_country_code_picks_dial_option():
    from dataclasses import replace
    from outreach.apply.answers import answer_for
    from outreach.profile import Profile
    p = replace(Profile(), phone="+92 334 0000000")
    opts = ["United States (+1)", "Pakistan (+92)", "India (+91)", "Bahrain (+973)"]
    assert answer_for("Phone country code", "select", opts, p, "") == "Pakistan (+92)"
    assert answer_for("Mobile phone number", "text", [], p, "") == "+92 334 0000000"
    assert answer_for("Phone country code", "select", opts, replace(Profile(), phone=""), "") is None
