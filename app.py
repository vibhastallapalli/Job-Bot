import atexit
import os
import sqlite3
import threading
from contextlib import closing

from flask import Flask
from web.web_routes import main_bp, _automate_worker, _AUTOMATION_IN_PROGRESS
from database.database_db import init_db, close_db, DB_PATH
from utils.utils_helpers import load_config


def create_app():
    app = Flask(__name__, template_folder="web/templates", static_folder="web/static")

    app.config["JOB_BOT"] = load_config()

    app.secret_key = app.config["JOB_BOT"].get("secret_key", "dev-secret-change-me")

    # An ingest batch is at most 200 jobs of 20k description each. Nothing
    # legitimate is bigger, and a cap means a hostile local page cannot make
    # Flask buffer hundreds of megabytes before the route ever rejects it.
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024

    init_db()
    app.teardown_appcontext(close_db)
    app.register_blueprint(main_bp)

    @app.context_processor
    def nav_counts():
        from database.database_db import get_db
        from datetime import datetime, timedelta
        try:
            db = get_db()
            discovered = db.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='discovered'"
            ).fetchone()[0]
            cutoff = (datetime.utcnow() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
            log_errors = db.execute(
                "SELECT COUNT(*) FROM logs WHERE level='ERROR' AND created_at >= ?", (cutoff,)
            ).fetchone()[0]
        except Exception:
            discovered = 0
            log_errors = 0
        return {"nav_discovered": discovered, "nav_log_errors": log_errors}

    @app.errorhandler(404)
    def page_not_found(e):
        from flask import render_template
        return render_template("templates_404.html"), 404

    @app.template_filter("fmtdt")
    def fmtdt(s):
        if not s:
            return "—"
        return str(s)[:16].replace("T", " ")

    # Start queue scheduler — only in the child process when debug reloader is active
    if not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        _start_scheduler(app)

    return app


def _queue_tick(app):
    """Scheduler tick: pick the oldest queued job and run auto-apply, enforcing the daily cap."""
    from datetime import date

    if _AUTOMATION_IN_PROGRESS:
        return

    config = app.config["JOB_BOT"]
    limits = config.get("limits", {})
    daily_cap = limits.get("daily_cap", 12)
    attempts_cap = limits.get("daily_attempts_cap", 3 * daily_cap)

    today = date.today().isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT applied, attempts FROM daily_stats WHERE date=?", (today,)).fetchone()
        applied, attempts = row if row else (0, 0)
        if applied >= daily_cap or attempts >= attempts_cap:
            return

        job = conn.execute(
            "SELECT * FROM jobs WHERE status='queued' AND attempts < ? "
            "ORDER BY updated_at, attempts, id LIMIT 1",
            (limits.get("max_attempts", 3),),
        ).fetchone()
        if not job:
            return

        _AUTOMATION_IN_PROGRESS.add(job["id"])
        t = threading.Thread(
            target=_automate_worker,
            args=(config, dict(job)),
            daemon=True,
        )
        t.start()
    finally:
        conn.close()


def _start_scheduler(app):
    from apscheduler.schedulers.background import BackgroundScheduler
    from modules.jobs.jobs_freehire import DEFAULTS, FreehireSource
    from modules.jobs.jobs_boards import BoardsSource
    from modules.jobs.jobs_discovery import DEFAULTS as DISCOVERY_DEFAULTS, discover_boards
    from modules.jobs.jobs_watchlist import load_watchlist
    import web.web_routes as _routes

    scheduler = BackgroundScheduler()
    # Fire every ~6.5 min ±2.5 min, giving a 4–9 min random window
    scheduler.add_job(
        lambda: _queue_tick(app),
        "interval",
        seconds=390,
        jitter=150,
    )
    config = app.config["JOB_BOT"]
    freehire = {**DEFAULTS, **config.get("freehire", {})}
    if freehire["enabled"]:
        def fetch_freehire():
            with closing(sqlite3.connect(DB_PATH, timeout=60)) as conn:
                FreehireSource(config).fetch(conn)

        scheduler.add_job(fetch_freehire, "interval", hours=freehire["interval_hours"],
                          id="freehire", max_instances=1, coalesce=True)
    watchlist = load_watchlist()
    if watchlist["enabled"]:
        def fetch_boards():
            with closing(sqlite3.connect(DB_PATH, timeout=60)) as conn:
                BoardsSource(config).fetch(conn)

        scheduler.add_job(fetch_boards, "interval", hours=watchlist["interval_hours"],
                          id="watchlist", max_instances=1, coalesce=True)
    discovery = {**DISCOVERY_DEFAULTS, **config.get("discovery", {})}
    if discovery["enabled"]:
        def run_discovery():
            with closing(sqlite3.connect(DB_PATH, timeout=60)) as conn:
                discover_boards(config, conn)

        scheduler.add_job(run_discovery, "interval", days=discovery["interval_days"],
                          id="board-discovery", max_instances=1, coalesce=True)
    scheduler.start()
    _routes._SCHEDULER_ACTIVE = True
    atexit.register(scheduler.shutdown)
    return scheduler


if __name__ == "__main__":
    app = create_app()
    server = app.config["JOB_BOT"].get("server", {})
    host = server.get("host", "127.0.0.1")
    port = int(server.get("port", 5000))
    # Loopback only, never 0.0.0.0. The ingest route writes to the database
    # and holds a token that is only a barrier inside this browser; exposing
    # it to the LAN would make it a barrier against nothing. Refuse to start
    # rather than silently bind wide.
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit(f"refusing to bind JobBot to {host!r}: loopback only")
    # The Store build of Python serves its stdlib from a virtual filesystem
    # whose stat results keep shifting, which the reloader reads as constant
    # edits and restarts on forever. Watch our own files only.
    app.run(debug=True, host=host, port=port, exclude_patterns=["*WindowsApps*"])
