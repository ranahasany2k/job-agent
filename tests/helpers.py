"""Plain test helpers (import with `from tests.helpers import fake_profile`)."""
from pathlib import Path

from outreach.profile import Profile


def fake_profile(**overrides) -> Profile:
    base = dict(
        name="Test User", email="", phone="", location="Lahore, Pakistan",
        target_roles=["AI Engineer"], regions=["Remote"], skills=["Python"],
        years_experience={}, salary={}, notice_period="", visa={},
        relocation=None, answers={}, cv_path=Path("cv.pdf"),
    )
    base.update(overrides)
    return Profile(**base)
