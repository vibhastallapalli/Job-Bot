"""Regression checks from review. Run: python test_review_fixes.py."""

from test_support import assert_test_db

assert_test_db()
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from database import database_db
from modules.ai import ai_client
from modules.match import fit
from modules.resume import resume_tailor as tailor
from web import web_routes


def check_ai_shapes():
    cfg = {"llm": {"api_key": "k"}}
    ok = {"choices": [{"message": {"content": "{}"}}]}
    for payload in ({"choices": [{"message": {"content": []}}]}, {"choices": ["x"]},
                    {"choices": {"0": {"message": {"content": "{}"}}}},
                    {**ok, "usage": []}, {**ok, "usage": "bad"},
                    {**ok, "usage": {"prompt_tokens": []}},
                    {**ok, "usage": {"completion_tokens": 2**63}},
                    {**ok, "usage": {"cost": {"total": 1}}},
                    {**ok, "model": {"name": "test"}}, {"choices": [{"message": {"content": "1" * 5000}}]}):
        reply = Mock(status_code=200)
        reply.json.return_value = payload
        usage = {}
        with patch.object(ai_client.requests, "post", return_value=reply):
            try:
                ai_client.chat_json("x", cfg, usage=usage)
            except ai_client.AIError:
                pass
            else:
                raise AssertionError(payload)
        assert usage["prompt_tokens"] == usage["completion_tokens"] == 0
    print("  ok  malformed provider payloads raise AIError (so fallbacks trigger)")


def check_variants_and_usage():
    resume = {"projects": [{"name": "P", "bullets": ["a b c", "d e f"], "bullet_variants": [
        {"text": "a b"}, "junk", {"source": None, "text": "d e"}, {"text": " "}]},
        {"name": "Q", "bullets": ["x"], "bullet_variants": None}]}
    _, bullets, *_ = tailor._catalog(resume)
    assert {bid for bid in bullets if ".v" in bid} == {"proj0.v0", "proj0.v2"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY)")
        from database.database_models import LLM_USAGE_SCHEMA
        db.execute(LLM_USAGE_SCHEMA)
        fit.record_usage(db, 1, "fit", {"model": "m", "prompt_tokens": None, "completion_tokens": None})
        assert db.execute("SELECT prompt_tokens, completion_tokens FROM llm_usage").fetchone() == (0, 0)
    print("  ok  variants without source and null token counts do not crash")


def check_late_low_fit_refunds_attempt():
    with TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "q.db")
        with (patch.object(database_db, "DB_PATH", path), patch.object(web_routes, "DB_PATH", path),
              closing(sqlite3.connect(path)) as conn):
            database_db.init_db()
            conn.execute("INSERT INTO jobs (id, url, status) VALUES (1, 'https://example.invalid/1', 'queued')")
            conn.commit()

            def build(config, job, db):
                db.execute("UPDATE jobs SET status='low_fit' WHERE id=?", (job["id"],))
                db.commit()
                return "x.pdf"

            with (patch("modules.resume.resume_tailor.build_for_job", side_effect=build),
                  patch("modules.browser.browser_automation.ApplicationBot") as bot):
                web_routes._automate_worker({"limits": {}}, {"id": 1, "status": "queued", "attempts": 0})
                bot.assert_not_called()
            assert conn.execute("SELECT status, attempts FROM jobs").fetchone() == ("low_fit", 0)
            assert conn.execute("SELECT COALESCE(SUM(attempts),0) FROM daily_stats").fetchone() == (0,)
    print("  ok  job that turns low_fit at build time does not burn an attempt")


def check_refund_respects_user_reset():
    with TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "q.db")
        with (patch.object(database_db, "DB_PATH", path), patch.object(web_routes, "DB_PATH", path),
              closing(sqlite3.connect(path)) as conn):
            database_db.init_db()
            conn.execute("INSERT INTO jobs (id, url, status, attempts) VALUES (1, 'https://example.invalid/1', 'queued', 1)")
            conn.commit()

            def build(config, job, db):
                # The user reset the retry budget while scoring ran.
                db.execute("UPDATE jobs SET status='low_fit', attempts=0 WHERE id=?", (job["id"],))
                db.commit()
                return None

            with (patch("modules.resume.resume_tailor.build_for_job", side_effect=build),
                  patch("modules.browser.browser_automation.ApplicationBot") as bot):
                web_routes._automate_worker({"limits": {}}, {"id": 1, "status": "queued", "attempts": 1})
                bot.assert_not_called()
            assert conn.execute("SELECT attempts FROM jobs").fetchone() == (0,)
            assert conn.execute("SELECT SUM(attempts) FROM daily_stats").fetchone() == (1,)
    print("  ok  refund never touches an attempt count the user already reset")


def check_low_fit_and_fallbacks():
    job = {"id": 7, "title": "Geologist", "description": "Sediment shale strata", "status": "discovered"}
    resume = {"name": "N", "contact": [], "experience": [], "projects": [], "skills": {"T": "a, b, c"}}
    with TemporaryDirectory() as tmp, patch.object(tailor, "load_resume", return_value=resume), \
            patch.object(tailor, "ResumeCompiler") as compiler:
        compiler.return_value.output_dir = tmp
        assert tailor.build_for_job({}, job) is None
        compiler.return_value.compile.assert_not_called()
        Path(tmp, "resume_job_7.pdf").touch()
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, status TEXT)")
            db.execute("INSERT INTO jobs VALUES (7, 'low_fit')")
            assert tailor.build_for_job({}, dict(job, kw_score=0, resume_coverage=0), db) is None
        assert tailor.build_for_job({}, dict(job, status="low_fit")) is None
    catalog = tailor._catalog(resume)
    with patch.object(tailor, "chat_json", side_effect=ai_client.AIError("bad")):
        assert tailor._select(resume, {"id": 1, "kw_score": 90}, {}, catalog, {}, {}) == \
            tailor._fallback(resume, catalog, {})
    from modules.jobs.jobs_common import score_jobs
    jobs = [{"external_id": "x"}, {"external_id": "y"}]
    with patch("modules.jobs.jobs_common.score_job",
               side_effect=[sqlite3.OperationalError("locked"), {"external_id": "y", "kw_score": 30}]):
        result = score_jobs({}, jobs.copy(), None, resume_loader=lambda _: resume)
    assert result == [jobs[0], {"external_id": "y", "kw_score": 30}]
    print("  ok  low-fit jobs get no PDF; odd model or DB errors fall back instead of aborting")


def check_worker_build_outcomes():
    for outcome, expected_status, daily in (
        ("deleted", None, 0), ("low_fit_error", "low_fit", 0),
        ("error", "failed", 1), ("none", "queued", 1),
    ):
        with TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "q.db")
            with (patch.object(database_db, "DB_PATH", path), patch.object(web_routes, "DB_PATH", path),
                  closing(sqlite3.connect(path)) as conn):
                database_db.init_db()
                conn.execute("INSERT INTO jobs (id, url, status) VALUES (1, 'https://example.invalid/1', 'queued')")
                conn.commit()

                def build(config, job, db):
                    if outcome == "deleted":
                        db.execute("DELETE FROM jobs WHERE id=1")
                        db.commit()
                    if outcome == "low_fit_error":
                        db.execute("UPDATE jobs SET status='low_fit' WHERE id=1")
                        db.commit()
                    if outcome in {"low_fit_error", "error"}:
                        raise RuntimeError("test build failure")
                    return None

                with (patch.object(tailor, "build_for_job", side_effect=build),
                      patch("modules.browser.browser_automation.ApplicationBot") as bot):
                    bot.return_value.apply_job.return_value = SimpleNamespace(success=True)
                    web_routes._automate_worker({"limits": {"max_attempts": 1}}, {"id": 1, "status": "queued"})
                    if outcome == "none":
                        assert bot.return_value.apply_job.call_args.kwargs["resume_path"] is None
                    else:
                        bot.assert_not_called()
                row = conn.execute("SELECT status, attempts FROM jobs").fetchone()
                assert row == (None if expected_status is None else (expected_status, daily)), outcome
                assert conn.execute("SELECT SUM(attempts) FROM daily_stats").fetchone() == (daily,)
    print("  ok  deleted and late-low-fit jobs refund; eligible jobs keep their attempt")


def check_validator_errors_surface():
    from unittest import TestCase

    case = TestCase()
    job = {"id": 1, "kw_score": 90}
    for module, validator, run in (
        (fit, "_valid", lambda: fit.score_job({}, job, {})),
        (tailor, "_validate", lambda: tailor._select({}, job, {}, tailor._catalog({}), {}, {})),
    ):
        with patch.object(module, "chat_json", return_value={}), patch.object(
            module, validator, side_effect=TypeError("internal validator error")
        ), case.assertRaisesRegex(TypeError, "internal validator error"):
            run()
        with patch.object(module, "chat_json", side_effect=ai_client.AIError("bad response")), \
                case.assertLogs(module.__name__, level="WARNING") as logs:
            run()
        assert len(logs.records) == 1 and "AIError" in logs.records[0].getMessage()
    print("  ok  model fallbacks warn once; internal validator errors surface")


if __name__ == "__main__":
    check_ai_shapes()
    check_variants_and_usage()
    check_late_low_fit_refunds_attempt()
    check_refund_respects_user_reset()
    check_low_fit_and_fallbacks()
    check_worker_build_outcomes()
    check_validator_errors_surface()
    print("review fixes OK")
