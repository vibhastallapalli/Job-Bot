"""Regression checks from review. Run: python test_review_fixes.py."""
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app
from database import database_db
from modules.ai import ai_client
from modules.match import fit
from modules.resume import resume_tailor as tailor
from web import web_routes


def check_ai_shapes():
    cfg = {"llm": {"api_key": "k"}}
    for payload in ({"choices": [{"message": {"content": ["x"]}}]}, {"choices": ["x"]},
                    {"choices": [{"message": {"content": "{}"}}], "usage": "bad"}):
        reply = Mock(status_code=200)
        reply.json.return_value = payload
        with patch.object(ai_client.requests, "post", return_value=reply):
            try:
                ai_client.chat_json("x", cfg, usage={})
            except ai_client.AIError:
                pass
            else:
                raise AssertionError(payload)
    print("  ok  malformed provider payloads raise AIError (so fallbacks trigger)")


def check_variants_and_usage():
    resume = {"projects": [{"name": "P", "bullets": ["a b c", "d e f"], "bullet_variants": [
        {"text": "a b"}, "junk", {"source": None, "text": "d e"}]}]}
    tailor._catalog(resume)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("CREATE TABLE jobs (id INTEGER PRIMARY KEY);" + database_db.__dict__.get("X", ""))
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
    catalog = tailor._catalog(resume)
    with patch.object(tailor, "chat_json", side_effect=TypeError("bad")):
        assert tailor._select(resume, {"id": 1, "kw_score": 90}, {}, catalog, {}, {}) == \
            tailor._fallback(resume, catalog, {})
    from modules.jobs.jobs_freehire import FreehireSource
    with patch("modules.jobs.jobs_freehire.score_job", side_effect=sqlite3.OperationalError("locked")):
        assert FreehireSource({})._score({"external_id": "x"}, resume, None) == {"external_id": "x"}
    print("  ok  low-fit jobs get no PDF; odd model or DB errors fall back instead of aborting")


if __name__ == "__main__":
    check_ai_shapes()
    check_variants_and_usage()
    check_late_low_fit_refunds_attempt()
    check_refund_respects_user_reset()
    check_low_fit_and_fallbacks()
    print("review fixes OK")
