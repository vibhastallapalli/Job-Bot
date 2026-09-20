"""Checks for the offsite (non-Easy-Apply) application path.

Run: py test_external_apply.py
No browser is launched — this covers the pure logic that decides *where*
an application is filled, which is what breaks silently when selectors or
hosts are edited.
"""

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


if __name__ == "__main__":
    test_ats_detection()
    test_scope_switching()
    print("ok")
