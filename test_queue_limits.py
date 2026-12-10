"""Offline queue and daily limit checks. Run: python test_queue_limits.py."""

from test_support import assert_test_db

assert_test_db()

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

import app
from database import database_db
from modules.browser import browser_automation as browser
from web import web_routes


def check_limits():
    with TemporaryDirectory() as tmp:
        db_path = str(Path(tmp) / "queue.db")
        limits = {"max_attempts": 3, "daily_cap": 1, "daily_attempts_cap": 4}
        flask_app = SimpleNamespace(config={"JOB_BOT": {"limits": limits}})

        def tick():
            app._queue_tick(flask_app)

        def run_now(target, args, daemon):
            return SimpleNamespace(start=lambda: target(*args, resume_path="test.pdf"))

        with (
            patch.object(database_db, "DB_PATH", db_path),
            patch.object(app, "DB_PATH", db_path),
            patch.object(web_routes, "DB_PATH", db_path),
            patch.object(app.threading, "Thread", side_effect=run_now),
            patch.object(browser.ApplicationBot, "apply_job") as apply_job,
            closing(sqlite3.connect(db_path)) as conn,
        ):
            database_db.init_db()
            database_db.init_db()

            def enqueue(name):
                cur = conn.execute(
                    "INSERT INTO jobs (url, status, notes, updated_at) "
                    "VALUES (?, 'queued', 'existing note', '2000-01-01 00:00:00')",
                    (f"https://example.invalid/{name}",),
                )
                conn.commit()
                return cur.lastrowid

            def job(job_id):
                return conn.execute(
                    "SELECT status, attempts, notes FROM jobs WHERE id=?", (job_id,)
                ).fetchone()

            def fail(row, db, **kwargs):
                if row["id"] == first:
                    raise RuntimeError("test automation error")
                return SimpleNamespace(success=False, error="form_incomplete", notes="test failure")

            first, second = enqueue("first"), enqueue("second")
            apply_job.side_effect = fail
            tick()
            assert job(first)[:2] == ("queued", 1)
            assert job(second)[:2] == ("queued", 0)
            tick()
            assert job(second)[:2] == ("queued", 1)
            print("  ok  first failure goes behind the next queued job")

            conn.execute("UPDATE jobs SET status='ignored' WHERE id=?", (second,))
            conn.commit()
            tick()
            tick()
            assert job(first) == ("failed", 3, "existing note\ntest automation error")
            limits["daily_attempts_cap"] = 5
            tick()
            assert apply_job.call_count == 4
            print("  ok  exhausted job keeps its notes and is never picked again")

            third = enqueue("third")
            limits["daily_attempts_cap"] = 4
            tick()
            assert job(third)[:2] == ("queued", 0)
            assert conn.execute("SELECT applied, attempts FROM daily_stats").fetchone() == (0, 4)
            print("  ok  daily attempts cap blocks further attempts")

            def submit(row, db, **kwargs):
                browser._update_db_applied(db, row["id"], None, "submitted")
                return SimpleNamespace(success=True)

            apply_job.side_effect = submit
            limits["daily_attempts_cap"] = 20
            tick()
            assert job(third)[:2] == ("applied", 1)
            fourth = enqueue("fourth")
            tick()
            assert job(fourth)[:2] == ("queued", 0)
            assert conn.execute("SELECT applied, attempts FROM daily_stats").fetchone() == (1, 5)
            assert conn.execute("SELECT COUNT(*) FROM applications").fetchone() == (1,)
            print("  ok  daily submit cap counts only recorded submissions")

            routes = Flask(__name__)
            routes.secret_key = "test"
            routes.register_blueprint(web_routes.main_bp)
            routes.teardown_appcontext(database_db.close_db)
            client = routes.test_client()

            def bulk_status(status):
                response = client.post("/jobs/bulk/status", data={"status": status, "job_ids": first})
                assert response.status_code == 302

            bulk_status("failed")
            assert job(first)[:2] == ("failed", 3)
            bulk_status("queued")
            assert job(first)[:2] == ("queued", 0)
            print("  ok  bulk requeue resets exhausted attempts")

            conn.execute("UPDATE jobs SET status='ignored' WHERE id=?", (fourth,))
            conn.execute("UPDATE jobs SET attempts=2 WHERE id=?", (first,))
            conn.commit()
            limits["daily_cap"] = 2

            def requeue_during_attempt(row, db, **kwargs):
                assert job(first)[:2] == ("queued", 3)
                response = client.post(f"/jobs/{first}/status", data={"status": "queued"})
                assert response.status_code == 302
                return SimpleNamespace(success=False, error="form_incomplete", notes="test failure")

            apply_job.side_effect = requeue_during_attempt
            tick()
            assert job(first)[:2] == ("queued", 0)
            assert conn.execute("SELECT applied, attempts FROM daily_stats").fetchone() == (1, 6)
            print("  ok  an in-flight failure keeps the user's fresh retry budget")


if __name__ == "__main__":
    check_limits()
    print("queue limits OK")
