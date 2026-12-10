"""Checks for the offsite (non-Easy-Apply) application path.

Run: py test_external_apply.py
No browser is launched — this covers the pure logic that decides *where*
an application is filled, which is what breaks silently when selectors or
hosts are edited.
"""

from test_support import assert_test_db

assert_test_db()

from modules.browser.browser_automation import ApplicationBot, _ats_for, _MODAL


def test_ats_detection():
    assert _ats_for("https://boards.greenhouse.io/acme/jobs/123") == "greenhouse"
    assert _ats_for("https://job-boards.greenhouse.io/acme/jobs/1") == "greenhouse"
    assert _ats_for("https://jobs.lever.co/acme/abc-def") == "lever"
    assert _ats_for("https://jobs.ashbyhq.com/acme/uuid") == "ashby"

    # Unsupported hosts must return None so the bot parks the job instead of
    # half-filling a wizard it does not understand.
    assert _ats_for("https://acme.wd1.myworkdayjobs.com/en-US/careers") is None
    assert _ats_for("https://www.linkedin.com/jobs/view/123") is None
    assert _ats_for("") is None

    # Suffix matching must respect the dot — a lookalike domain is not the ATS.
    assert _ats_for("https://notgreenhouse.io/apply") is None
    assert _ats_for("https://greenhouse.io.evil.com/apply") is None


def test_scope_switching():
    bot = ApplicationBot({"browser": {"headless": True}})

    # Easy Apply: every field query stays inside the LinkedIn modal.
    assert bot._scope == _MODAL
    assert bot._file_input == f"{_MODAL} input[type='file']"

    # External: queries follow the ATS <form>, so they must not carry any
    # artdeco selector along with them.
    bot._scope = "form"
    assert bot._file_input == "form input[type='file']"
    assert "artdeco" not in bot._file_input


def test_easy_apply_needs_no_model():
    bot = ApplicationBot({
        "browser":   {"headless": True},
        "applicant": {"name": "Ada Lovelace", "email": "ada@example.com"},
        "answers":   {"years_experience": "3"},
    })

    # Mapped labels keep winning.
    assert bot._resolve("Email address", "text") == "ada@example.com"

    # The count questions LinkedIn pads Easy Apply with have to resolve
    # locally, or every one of them turns into a paid model call.
    assert bot._resolve("How many people have you managed?", "text") == "3"
    assert bot._resolve("Rate your skill", "number") == "3"

    # Genuinely open-ended prompts stay empty — only the offsite path is
    # allowed to hand those to the model.
    assert bot._resolve("Why do you want to work here?", "textarea") == ""


if __name__ == "__main__":
    test_ats_detection()
    test_scope_switching()
    test_easy_apply_needs_no_model()
    print("ok")
