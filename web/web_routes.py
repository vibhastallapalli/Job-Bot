import hmac
import json
import os
import re
import secrets
import threading
import sqlite3

from flask import (
    Blueprint, render_template, request, redirect,
    url_for, current_app, flash, jsonify,
)
from database.database_db import get_db, DB_PATH
from utils.utils_helpers import log_event

main_bp = Blueprint("main", __name__)

_VALID_STATUSES    = {"discovered", "applied", "interview", "offer", "rejected", "ignored",
                      "queued", "needs_review", "failed", "low_fit"}
_SCRAPE_IN_PROGRESS = False   # guarded by GIL; single scrape at a time
_SCHEDULER_ACTIVE   = False   # set to True once APScheduler is started


def _calc_match_score(title: str, description: str, keywords: list) -> int:
    if not keywords:
        return 0
    text = ((title or "") + " " + (description or "")).lower()
    matched = sum(1 for kw in keywords if kw.lower() in text)
    return round(matched / len(keywords) * 100)


# ── Dashboard ──────────────────────────────────────────────────────────────

@main_bp.route("/")
def dashboard():
    from datetime import datetime, timedelta
    db = get_db()
    applied    = db.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('applied','interview','offer','rejected')").fetchone()[0]
    interviews = db.execute("SELECT COUNT(*) FROM jobs WHERE status='interview'").fetchone()[0]
    offers     = db.execute("SELECT COUNT(*) FROM jobs WHERE status='offer'").fetchone()[0]
    stats = {
        "total":        db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
        "applied":      applied,
        "interviews":   interviews,
        "rejected":     db.execute("SELECT COUNT(*) FROM jobs WHERE status='rejected'").fetchone()[0],
        "success_rate": round((interviews + offers) / applied * 100) if applied else 0,
    }
    recent_job_rows = db.execute("SELECT * FROM jobs ORDER BY discovered_at DESC LIMIT 8").fetchall()
    _kws = current_app.config["JOB_BOT"].get("job_search", {}).get("keywords", [])
    recent_jobs = []
    for _row in recent_job_rows:
        _j = dict(_row)
        _j["score"] = _calc_match_score(_j.get("title", ""), _j.get("description", ""), _kws)
        recent_jobs.append(_j)
    recent_logs = db.execute("SELECT * FROM logs ORDER BY created_at DESC LIMIT 6").fetchall()
    scrape_history = db.execute(
        "SELECT level, module, message, created_at FROM logs "
        "WHERE module = 'scraper' "
        "ORDER BY created_at DESC LIMIT 10"
    ).fetchall()

    from modules.email.email_outlook import TOKEN_CACHE_PATH
    outlook_connected = os.path.exists(TOKEN_CACHE_PATH)
    cutoff_24h = (datetime.utcnow() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")

    from datetime import date
    import math as _math
    daily_goal = 10
    today = date.today()
    ds_row = db.execute("SELECT applied FROM daily_stats WHERE date=?", (today.isoformat(),)).fetchone()
    applied_today = ds_row["applied"] if ds_row else 0
    goal_pct = min(round(applied_today / daily_goal * 100), 100)

    _trend_days = []
    for _i in range(6, -1, -1):
        _d = today - timedelta(days=_i)
        _dr = db.execute("SELECT applied FROM daily_stats WHERE date=?", (_d.isoformat(),)).fetchone()
        _trend_days.append({"label": _d.strftime("%a"), "count": _dr["applied"] if _dr else 0, "is_today": _i == 0})

    _categories = [
        ("Mechanical",    "%mechanical%"),
        ("Mechatronics",  "%mechatronics%"),
        ("Controls",      "%control%"),
        ("Automation",    "%automat%"),
        ("Robotics",      "%robot%"),
        ("Manufacturing", "%manufactur%"),
    ]
    _cat_counts = []
    for _label, _pat in _categories:
        _cnt = db.execute(
            "SELECT COUNT(*) FROM applications a JOIN jobs j ON j.id=a.job_id "
            "WHERE j.title LIKE ? OR j.description LIKE ?", (_pat, _pat)
        ).fetchone()[0]
        _cat_counts.append({"label": _label, "count": _cnt})

    _max_cat = max((c["count"] for c in _cat_counts), default=1) or 1
    _n = len(_cat_counts)
    _cx, _cy, _r = 120, 120, 85
    for _i, _c in enumerate(_cat_counts):
        _angle = _math.radians(90 + _i * 360 / _n)
        _pct   = _c["count"] / _max_cat
        _c["x"]  = round(_cx + _r * _math.cos(_angle) * _pct, 1)
        _c["y"]  = round(_cy - _r * _math.sin(_angle) * _pct, 1)
        _c["ax"] = round(_cx + (_r + 22) * _math.cos(_angle), 1)
        _c["ay"] = round(_cy - (_r + 22) * _math.sin(_angle), 1)
        _c["gx"] = round(_cx + _r * _math.cos(_angle), 1)
        _c["gy"] = round(_cy - _r * _math.sin(_angle), 1)
        if _c["ax"] > _cx + 2:
            _c["anchor"] = "start"
        elif _c["ax"] < _cx - 2:
            _c["anchor"] = "end"
        else:
            _c["anchor"] = "middle"
        if _c["ay"] > _cy + 2:
            _c["baseline"] = "hanging"
        elif _c["ay"] < _cy - 2:
            _c["baseline"] = "auto"
        else:
            _c["baseline"] = "middle"

    _rings = []
    for _frac in (0.25, 0.5, 0.75, 1.0):
        _pts = " ".join(
            f"{round(_cx + _r * _frac * _math.cos(_math.radians(90 + _i * 360 / _n)), 1)},"
            f"{round(_cy - _r * _frac * _math.sin(_math.radians(90 + _i * 360 / _n)), 1)}"
            for _i in range(_n)
        )
        _rings.append(_pts)

    _funnel_stages = [
        {"label": "Discovered", "count": db.execute("SELECT COUNT(*) FROM jobs WHERE status='discovered'").fetchone()[0],  "color": "var(--accent)"},
        {"label": "Queued",     "count": db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0],      "color": "var(--c-blue)"},
        {"label": "Applied",    "count": db.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('applied','interview','offer','rejected')").fetchone()[0], "color": "var(--c-amber)"},
        {"label": "Interview",  "count": db.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('interview','offer')").fetchone()[0], "color": "var(--c-green)"},
        {"label": "Offer",      "count": db.execute("SELECT COUNT(*) FROM jobs WHERE status='offer'").fetchone()[0],       "color": "#f59e0b"},
    ]
    _max_funnel = max(s["count"] for s in _funnel_stages) or 1
    _fstage_h, _fgap = 50, 8
    for _fs in _funnel_stages:
        _fs["hw"] = round(20 + 100 * (_fs["count"] / _max_funnel))
    for _fi, _fs in enumerate(_funnel_stages):
        _top_y        = _fi * (_fstage_h + _fgap)
        _bot_y        = _top_y + _fstage_h
        _bot_hw       = _funnel_stages[_fi + 1]["hw"] if _fi < len(_funnel_stages) - 1 else max(10, _fs["hw"] - 10)
        _fs["path"]   = (f"M {140 - _fs['hw']},{_top_y} L {140 + _fs['hw']},{_top_y} "
                         f"L {140 + _bot_hw},{_bot_y} L {140 - _bot_hw},{_bot_y} Z")
        _fs["text_y"] = _top_y + 27

    llm_totals = {}
    for period, start in (("today", today), ("month", today.replace(day=1))):
        llm_totals[period] = db.execute(
            "SELECT COALESCE(SUM(prompt_tokens+completion_tokens), 0), COALESCE(SUM(cost), 0) "
            "FROM llm_usage WHERE date(created_at, 'localtime') >= ?", (start.isoformat(),)
        ).fetchone()

    source_runs = db.execute("""
        WITH latest AS (SELECT source, MAX(id) AS id FROM source_runs GROUP BY source),
        sources AS (SELECT source FROM latest UNION SELECT source FROM source_pauses)
        SELECT s.source, r.finished_at, r.status, r.requested, r.returned, r.inserted,
               r.http_errors, r.capped, r.note, r.est_cost, p.reason AS pause_reason
        FROM sources s
        LEFT JOIN latest l ON l.source=s.source
        LEFT JOIN source_runs r ON r.id=l.id
        LEFT JOIN source_pauses p ON p.source=s.source
        ORDER BY (p.source IS NULL), s.source
    """).fetchall()
    return render_template(
        "templates_index.html",
        source_runs=source_runs,
        llm_totals=llm_totals,
        stats=stats,
        recent_jobs=recent_jobs,
        recent_logs=recent_logs,
        scrape_history=scrape_history,
        outlook_connected=outlook_connected,
        cutoff_24h=cutoff_24h,
        applied_today=applied_today,
        daily_goal=daily_goal,
        goal_pct=goal_pct,
        scheduler_running=_SCHEDULER_ACTIVE,
        radar_cats=_cat_counts,
        radar_max=_max_cat,
        radar_rings=_rings,
        funnel_stages=_funnel_stages,
        trend_days=_trend_days,
    )


@main_bp.post("/sources/clear-pause")
def clear_source_pause():
    origin = request.headers.get("Origin")
    if origin and origin != request.host_url.rstrip("/"):
        return "", 403
    db = get_db()
    with db:
        db.execute("DELETE FROM source_pauses WHERE source=?", (request.form.get("source"),))
    return redirect(url_for("main.dashboard"))


# ── Jobs list ──────────────────────────────────────────────────────────────

_PAGE_SIZE = 25


@main_bp.route("/jobs")
def jobs():
    import math as _math
    from datetime import datetime, timedelta
    status_filter = request.args.get("status", "all")
    source_filter = request.args.get("source", "all")
    fit_sort = request.args.get("sort") == "fit"
    sort = "fit" if fit_sort else ""
    fit_order = "COALESCE(fit_score, kw_score) DESC, " if fit_sort else ""
    db = get_db()

    try:
        page = max(1, int(request.args.get("page", 1) or 1))
    except (ValueError, TypeError):
        page = 1

    source_where, source_params = ("source=?", [source_filter]) if source_filter != "all" else ("1", [])
    where, params = source_where, source_params.copy()
    if status_filter != "all":
        where += " AND status=?"
        params.append(status_filter)
    total_count = db.execute(f"SELECT COUNT(*) FROM jobs WHERE {where}", params).fetchone()[0]
    total_pages = max(1, _math.ceil(total_count / _PAGE_SIZE))
    page = min(page, total_pages)
    job_rows = db.execute(
        f"SELECT * FROM jobs WHERE {where} "
        f"ORDER BY {fit_order}COALESCE(starred,0) DESC, discovered_at DESC LIMIT ? OFFSET ?",
        (*params, _PAGE_SIZE, (page - 1) * _PAGE_SIZE),
    ).fetchall()

    counts = {s: db.execute(f"SELECT COUNT(*) FROM jobs WHERE {source_where} AND status=?",
                            (*source_params, s)).fetchone()[0]
              for s in ("discovered", "applied", "interview", "rejected", "queued",
                        "needs_review", "failed", "low_fit")}
    counts["all"] = db.execute(f"SELECT COUNT(*) FROM jobs WHERE {source_where}", source_params).fetchone()[0]
    sources = [row[0] for row in db.execute(
        "SELECT DISTINCT source FROM jobs WHERE source IS NOT NULL AND source != '' ORDER BY source"
    )]

    dow_rows = db.execute(
        "SELECT CAST(strftime('%w', submitted_at) AS INTEGER) AS dow, COUNT(*) AS cnt "
        "FROM applications GROUP BY dow"
    ).fetchall()
    dow_map = {r["dow"]: r["cnt"] for r in dow_rows}
    # strftime('%w'): 0=Sun, 1=Mon … 6=Sat — display Mon through Sun
    _dow_order  = [1, 2, 3, 4, 5, 6, 0]
    _dow_labels = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    _max = max((dow_map.get(d, 0) for d in _dow_order), default=0) or 1
    heatmap = [
        {"label": lbl, "count": dow_map.get(d, 0), "weight": round(dow_map.get(d, 0) / _max, 3)}
        for d, lbl in zip(_dow_order, _dow_labels)
    ]

    easy_apply_count = db.execute(
        f"SELECT COUNT(*) FROM jobs WHERE {source_where} AND easy_apply=1", source_params
    ).fetchone()[0]
    queueable_count = db.execute(
        f"SELECT COUNT(*) FROM jobs WHERE {where} AND {_QUEUEABLE}", params
    ).fetchone()[0]
    cutoff_24h = (datetime.utcnow() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_3d  = (datetime.utcnow() - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

    keywords = current_app.config["JOB_BOT"].get("job_search", {}).get("keywords", [])
    jobs_list = []
    for row in job_rows:
        j = dict(row)
        j["reasons"] = json.loads(j["fit_reasons"] or "[]")
        jobs_list.append(j)

    all_jobs_kb = db.execute(
        f"SELECT * FROM jobs WHERE {source_where} ORDER BY discovered_at DESC", source_params
    ).fetchall()
    kanban_cols = {"discovered": [], "applied": [], "interview": [], "offer": []}
    for row in all_jobs_kb:
        j = dict(row)
        j["score"] = _calc_match_score(j.get("title", ""), j.get("description", ""), keywords)
        if j["status"] in kanban_cols:
            kanban_cols[j["status"]].append(j)

    return render_template("templates_jobs.html", jobs=jobs_list, status=status_filter,
                           source=source_filter, sources=sources, sort=sort,
                           counts=counts, heatmap=heatmap, cutoff_24h=cutoff_24h,
                           cutoff_3d=cutoff_3d, easy_apply_count=easy_apply_count,
                           kanban_cols=kanban_cols, page=page, total_pages=total_pages,
                           total_count=total_count, page_size=_PAGE_SIZE,
                           queueable_count=queueable_count)


@main_bp.route("/jobs/search")
def jobs_search():
    q  = request.args.get("q", "").strip()
    db = get_db()
    if q:
        pattern = f"%{q}%"
        rows = db.execute(
            "SELECT id, title, company, status FROM jobs "
            "WHERE title LIKE ? OR company LIKE ? "
            "ORDER BY discovered_at DESC LIMIT 20",
            (pattern, pattern),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, title, company, status FROM jobs "
            "ORDER BY discovered_at DESC LIMIT 20"
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@main_bp.route("/jobs/<int:job_id>/move", methods=["POST"])
def move_job(job_id):
    _kb_statuses = {"discovered", "applied", "interview", "offer"}
    data = request.get_json(silent=True) or {}
    new_status = data.get("status", "").strip()
    if new_status not in _kb_statuses:
        return jsonify({"ok": False, "error": "invalid status"}), 400
    db = get_db()
    if not db.execute("SELECT id FROM jobs WHERE id=?", (job_id,)).fetchone():
        return jsonify({"ok": False, "error": "not found"}), 404
    # A user-driven change off 'failed' must reset the retry budget, or a job
    # later re-queued with attempts >= max_attempts is never picked and never fails.
    db.execute("UPDATE jobs SET status=?, attempts=CASE WHEN ?='failed' THEN attempts ELSE 0 END, "
               "updated_at=CURRENT_TIMESTAMP WHERE id=?", (new_status, new_status, job_id))
    db.commit()
    return jsonify({"ok": True})


@main_bp.route("/jobs/export")
def export_jobs_csv():
    import csv, io
    from flask import Response

    status_filter = request.args.get("status", "all")
    source_filter = request.args.get("source", "all")
    q = request.args.get("q", "").strip().lower()
    db = get_db()
    keywords = current_app.config["JOB_BOT"].get("job_search", {}).get("keywords", [])

    where, params = [], []
    for column, value in (("status", status_filter), ("source", source_filter)):
        if value != "all":
            where.append(f"{column}=?")
            params.append(value)
    rows = db.execute(
        f"SELECT * FROM jobs WHERE {' AND '.join(where) or '1'} ORDER BY discovered_at DESC", params
    ).fetchall()

    if q:
        rows = [r for r in rows
                if q in (r["title"] or "").lower() or q in (r["company"] or "").lower()]

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["title", "company", "location", "source", "status", "score", "url", "discovered_at"])
    for row in rows:
        score = _calc_match_score(row["title"], row["description"], keywords)
        writer.writerow([
            row["title"], row["company"], row["location"], row["source"],
            row["status"], score, row["url"],
            str(row["discovered_at"])[:16],
        ])

    filename = f"jobs_{status_filter}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@main_bp.route("/jobs/scrape", methods=["POST"])
def scrape_jobs():
    from modules.jobs.jobs_freehire import DEFAULTS
    from modules.jobs.jobs_watchlist import load_watchlist

    global _SCRAPE_IN_PROGRESS
    if _SCRAPE_IN_PROGRESS:
        flash("A scrape is already running — check the live log below for progress.", "warning")
        return redirect(url_for("main.jobs"))

    config = current_app.config["JOB_BOT"]
    li_cfg = config.get("linkedin", {})
    freehire_enabled = config.get("freehire", {}).get("enabled", DEFAULTS["enabled"])

    api_enabled = freehire_enabled or load_watchlist()["enabled"]

    # Browser automation got the LinkedIn account flagged.
    linkedin_enabled = li_cfg.get("automation_enabled", False)
    if not linkedin_enabled and not api_enabled:
        message = "LinkedIn scraping is disabled (linkedin.automation_enabled is false)."
        log_event(get_db(), "WARNING", "scraper", message)
        flash(message, "warning")
        return redirect(url_for("main.jobs"))

    include_linkedin = linkedin_enabled and "linkedin" in config.get("job_search", {}).get("sources", [])
    if include_linkedin and (not li_cfg.get("email") or not li_cfg.get("password")):
        flash(
            "LinkedIn credentials are not configured. "
            "Enter your email and password in Settings first.",
            "warning",
        )
        if not api_enabled:
            return redirect(url_for("main.settings"))
        include_linkedin = False

    # Warn if this is the first run (no saved session yet)
    state_file = os.path.join(
        os.path.dirname(DB_PATH),
        li_cfg.get("state_file", "linkedin_state.json"),
    )
    if include_linkedin and not os.path.exists(state_file):
        flash(
            "No LinkedIn session found — a browser window will open so you can log in. "
            "Complete sign-in and any 2FA in that window; scraping starts automatically afterwards.",
            "warning",
        )

    t = threading.Thread(target=_scrape_worker, args=(config, include_linkedin), daemon=True)
    t.start()

    flash("Scrape started — watch the live log below for progress.", "info")
    return redirect(url_for("main.jobs"))


def _scrape_worker(config: dict, include_linkedin: bool = True) -> None:
    """Background thread: open own DB connection, run scraper, log result."""
    global _SCRAPE_IN_PROGRESS
    _SCRAPE_IN_PROGRESS = True
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        from modules.jobs.jobs_scraper import JobScraper
        scraper  = JobScraper(config, conn)
        new_jobs = scraper.fetch_all(include_linkedin=include_linkedin)
        conn.execute(
            "INSERT INTO logs (level, module, message) VALUES ('INFO', 'scraper', ?)",
            (f"Scrape complete — {len(new_jobs)} new jobs saved",),
        )
        conn.commit()
    except Exception as exc:
        conn.execute(
            "INSERT INTO logs (level, module, message) VALUES ('ERROR', 'scraper', ?)",
            (f"Scrape failed: {exc}",),
        )
        conn.commit()
    finally:
        _SCRAPE_IN_PROGRESS = False
        conn.close()


@main_bp.route("/jobs/scrape/status")
def scrape_status():
    db   = get_db()
    rows = db.execute(
        "SELECT level, message, created_at FROM logs "
        "WHERE module IN ('scraper', 'linkedin') "
        "ORDER BY created_at DESC LIMIT 10"
    ).fetchall()
    return jsonify({
        "in_progress": _SCRAPE_IN_PROGRESS,
        "logs": [
            {"level": r["level"], "message": r["message"], "time": str(r["created_at"])}
            for r in rows
        ],
    })


# ── Queue ──────────────────────────────────────────────────────────────────

_QUEUEABLE = "status NOT IN ('applied','interview','offer','queued','needs_review','failed','low_fit')"


@main_bp.route("/jobs/queue", methods=["POST"])
def queue_jobs():
    db = get_db()

    if request.form.get("all"):
        where, params = _QUEUEABLE, []
        status = request.form.get("status", "all")
        source = request.form.get("source", "all")
        if status != "all":
            where += " AND status=?"
            params.append(status)
        if source != "all":
            where += " AND source=?"
            params.append(source)
        n = db.execute(
            f"UPDATE jobs SET status='queued', attempts=0, updated_at=CURRENT_TIMESTAMP WHERE {where}",
            params,
        ).rowcount
        db.commit()
        flash(f"{n} job(s) added to the queue.", "success")
        return redirect(url_for("main.jobs", status=status, source=source))

    job_ids = request.form.getlist("job_ids")
    if not job_ids:
        flash("No jobs selected.", "warning")
        return redirect(url_for("main.jobs"))

    queued_count = 0
    for raw_id in job_ids:
        try:
            job_id = int(raw_id)
        except ValueError:
            continue
        job = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job and job["status"] not in ("applied", "interview", "offer", "queued", "failed", "low_fit"):
            db.execute(
                "UPDATE jobs SET status='queued', attempts=0, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (job_id,),
            )
            queued_count += 1

    db.commit()
    flash(f"{queued_count} job(s) added to the queue.", "success")
    return redirect(url_for("main.jobs"))


@main_bp.route("/jobs/queue/stats")
def queue_stats():
    from datetime import date
    db = get_db()
    queued = db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
    today = date.today().isoformat()
    row = db.execute("SELECT applied FROM daily_stats WHERE date=?", (today,)).fetchone()
    applied_today = row["applied"] if row else 0
    cap = current_app.config["JOB_BOT"].get("limits", {}).get("daily_cap", 12)
    return jsonify({
        "queued": queued,
        "applied_today": applied_today,
        "remaining_today": max(0, cap - applied_today),
        "cap": cap,
    })


# ── Bulk actions ───────────────────────────────────────────────────────────

@main_bp.route("/jobs/bulk/status", methods=["POST"])
def bulk_status():
    status = request.form.get("status", "")
    if status not in _VALID_STATUSES:
        flash("Invalid status.", "error")
        return redirect(url_for("main.jobs"))
    job_ids = request.form.getlist("job_ids")
    if not job_ids:
        flash("No jobs selected.", "warning")
        return redirect(url_for("main.jobs"))
    db = get_db()
    updated = 0
    for raw_id in job_ids:
        try:
            job_id = int(raw_id)
        except ValueError:
            continue
        db.execute(
            "UPDATE jobs SET status=?, attempts=CASE WHEN ?='failed' THEN attempts ELSE 0 END, "
            "updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, status, job_id),
        )
        updated += 1
    db.commit()
    db.execute(
        "INSERT INTO logs (level, module, message) VALUES ('INFO', 'bulk', ?)",
        (f"Bulk status update: {updated} jobs set to '{status}'",),
    )
    db.commit()
    flash(f"{updated} job(s) marked as {status}.", "success")
    return redirect(url_for("main.jobs"))


@main_bp.route("/jobs/bulk/delete", methods=["POST"])
def bulk_delete():
    job_ids = request.form.getlist("job_ids")
    if not job_ids:
        flash("No jobs selected.", "warning")
        return redirect(url_for("main.jobs"))
    db = get_db()
    deleted = 0
    for raw_id in job_ids:
        try:
            job_id = int(raw_id)
        except ValueError:
            continue
        db.execute("DELETE FROM applications WHERE job_id=?", (job_id,))
        db.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        deleted += 1
    db.commit()
    db.execute(
        "INSERT INTO logs (level, module, message) VALUES ('WARNING', 'bulk', ?)",
        (f"Bulk delete: {deleted} jobs removed",),
    )
    db.commit()
    flash(f"{deleted} job(s) deleted.", "success")
    return redirect(url_for("main.jobs"))


# ── Job detail ─────────────────────────────────────────────────────────────

@main_bp.route("/jobs/<int:job_id>")
def job_detail(job_id):
    db = get_db()
    job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job:
        flash("Job not found.", "error")
        return redirect(url_for("main.jobs"))

    earliest_app = db.execute(
        "SELECT submitted_at FROM applications WHERE job_id=? ORDER BY submitted_at ASC LIMIT 1",
        (job_id,),
    ).fetchone()

    status = job["status"]
    _applied_s   = {"applied", "interview", "offer", "rejected"}
    _responded_s = {"interview", "offer", "rejected"}
    _interview_s = {"interview", "offer"}

    applied_ts    = (earliest_app["submitted_at"] if earliest_app
                     else (job["updated_at"] if status in _applied_s else None))
    responded_ts  = job["updated_at"] if status in _responded_s  else None
    interview_ts  = job["updated_at"] if status in _interview_s  else None
    offer_ts      = job["updated_at"] if status == "offer"        else None

    timeline = [
        {"stage": "Discovered",  "done": True,                    "ts": job["discovered_at"]},
        {"stage": "Applied",     "done": status in _applied_s,    "ts": applied_ts},
        {"stage": "Responded",   "done": status in _responded_s,  "ts": responded_ts},
        {"stage": "Interviewing","done": status in _interview_s,  "ts": interview_ts},
        {"stage": "Offer",       "done": status == "offer",        "ts": offer_ts},
    ]
    # Mark the furthest completed step so CSS can add a pulse ring
    last_done = max((i for i, s in enumerate(timeline) if s["done"]), default=0)
    for i, step in enumerate(timeline):
        step["current"] = (i == last_done)

    _kws = current_app.config["JOB_BOT"].get("job_search", {}).get("keywords", [])
    match_score = _calc_match_score(job["title"], job["description"], _kws)

    interview_countdown = None
    if job["interview_date"]:
        from datetime import datetime as _dt
        try:
            _idt = _dt.strptime(job["interview_date"][:16], "%Y-%m-%dT%H:%M")
            _delta = _idt - _dt.now()
            _days = _delta.days
            if _days > 0:
                interview_countdown = f"in {_days} day{'s' if _days != 1 else ''}"
            elif _days < 0:
                interview_countdown = f"{abs(_days)} day{'s' if abs(_days) != 1 else ''} ago"
            else:
                interview_countdown = "today"
        except ValueError:
            pass

    return render_template("templates_job_detail.html", job=job, timeline=timeline,
                           match_score=match_score, fit_reasons=json.loads(job["fit_reasons"] or "[]"),
                           interview_countdown=interview_countdown)


@main_bp.route("/jobs/<int:job_id>/status", methods=["POST"])
def update_job_status(job_id):
    new_status = request.form.get("status", "").strip()
    if new_status not in _VALID_STATUSES:
        flash("Invalid status.", "error")
        return redirect(url_for("main.job_detail", job_id=job_id))
    db = get_db()
    job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job:
        flash("Job not found.", "error")
        return redirect(url_for("main.jobs"))
    # A user-driven change off 'failed' must reset the retry budget, or a job
    # later re-queued with attempts >= max_attempts is never picked and never fails.
    db.execute("UPDATE jobs SET status=?, attempts=CASE WHEN ?='failed' THEN attempts ELSE 0 END, "
               "updated_at=CURRENT_TIMESTAMP WHERE id=?", (new_status, new_status, job_id))
    db.execute("INSERT INTO logs (level,module,message) VALUES ('INFO','ui',?)",
               (f"Status → '{new_status}': {job['title']} at {job['company']}",))
    db.commit()
    flash(f"Status updated to '{new_status}'.", "success")
    return redirect(url_for("main.job_detail", job_id=job_id))


@main_bp.route("/jobs/<int:job_id>/notes", methods=["POST"])
def save_job_notes(job_id):
    note = request.form.get("notes", "").strip()
    db = get_db()
    if not db.execute("SELECT id FROM jobs WHERE id=?", (job_id,)).fetchone():
        flash("Job not found.", "error")
        return redirect(url_for("main.jobs"))
    db.execute("UPDATE jobs SET notes=? WHERE id=?", (note, job_id))
    db.commit()
    flash("Notes saved.", "success")
    return redirect(url_for("main.job_detail", job_id=job_id))


@main_bp.route("/jobs/<int:job_id>/interview-date", methods=["POST"])
def save_interview_date(job_id):
    date_val = request.form.get("interview_date", "").strip()
    db = get_db()
    if not db.execute("SELECT id FROM jobs WHERE id=?", (job_id,)).fetchone():
        flash("Job not found.", "error")
        return redirect(url_for("main.jobs"))
    db.execute("UPDATE jobs SET interview_date=? WHERE id=?", (date_val or None, job_id))
    db.commit()
    flash("Interview date saved." if date_val else "Interview date cleared.", "success")
    return redirect(url_for("main.job_detail", job_id=job_id))


@main_bp.route("/jobs/<int:job_id>/star", methods=["POST"])
def star_job(job_id):
    db = get_db()
    row = db.execute("SELECT starred FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "not found"}), 404
    new_val = 0 if row["starred"] else 1
    db.execute("UPDATE jobs SET starred=? WHERE id=?", (new_val, job_id))
    db.commit()
    return jsonify({"ok": True, "starred": bool(new_val)})


@main_bp.route("/jobs/<int:job_id>/apply", methods=["POST"])
def apply_job(job_id):
    db = get_db()
    job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job:
        flash("Job not found.", "error")
        return redirect(url_for("main.jobs"))
    db.execute("UPDATE jobs SET status='applied', updated_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,))
    db.execute("INSERT INTO logs (level,module,message) VALUES ('INFO','ui',?)",
               (f"Marked as applied: {job['title']} at {job['company']}",))
    db.commit()
    flash(f"'{job['title']}' marked as applied.", "success")
    next_url = request.form.get("next") or url_for("main.jobs")
    return redirect(next_url)


# ── Auto-apply ─────────────────────────────────────────────────────────────

_AUTOMATION_IN_PROGRESS: set = set()   # job IDs currently being automated
_AUTOMATION_LOCK = threading.Lock()


@main_bp.route("/jobs/<int:job_id>/automate", methods=["POST"])
def automate_job(job_id):
    db = get_db()
    job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job:
        flash("Job not found.", "error")
        return redirect(url_for("main.jobs"))

    if job["status"] == "failed":
        flash("This job has exhausted its automatic attempts.", "warning")
        return redirect(url_for("main.job_detail", job_id=job_id))
    if job["status"] == "low_fit":
        flash("This job fell below the resume keyword threshold.", "warning")
        return redirect(url_for("main.job_detail", job_id=job_id))

    if job_id in _AUTOMATION_IN_PROGRESS:
        flash("Automation already running for this job.", "warning")
        return redirect(url_for("main.job_detail", job_id=job_id))

    config = current_app.config["JOB_BOT"]
    _AUTOMATION_IN_PROGRESS.add(job_id)
    t = threading.Thread(
        target=_automate_worker,
        args=(config, dict(job)),
        daemon=True,
    )
    t.start()

    flash(
        "Application automation started in the background. "
        "Watch the Logs page for progress.",
        "info",
    )
    return redirect(url_for("main.job_detail", job_id=job_id))


def _automate_worker(config: dict, job: dict, resume_path=None) -> None:
    """Count and run one automation attempt, retrying failures up to the limit."""
    from datetime import date

    job_id = job["id"]
    limits = config.get("limits", {})
    daily_cap = limits.get("daily_cap", 12)
    attempts_cap = limits.get("daily_attempts_cap", 3 * daily_cap)
    max_attempts = limits.get("max_attempts", 3)

    # Serialize manual and scheduled submissions so both respect the daily cap.
    try:
        with _AUTOMATION_LOCK:
            conn = sqlite3.connect(DB_PATH)
            conn.row_factory = sqlite3.Row
            try:
                today = date.today().isoformat()
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT applied, attempts FROM daily_stats WHERE date=?", (today,)
                ).fetchone()
                applied, attempts_today = row if row else (0, 0)
                current = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                if (not current or current["status"] != job.get("status", current["status"])
                        or current["attempts"] != job.get("attempts", current["attempts"])
                        or current["status"] in {"failed", "low_fit"} or current["attempts"] >= max_attempts
                        or applied >= daily_cap or attempts_today >= attempts_cap):
                    return

                attempts = current["attempts"] + 1
                conn.execute("UPDATE jobs SET attempts=? WHERE id=?", (attempts, job_id))
                conn.execute(
                    "INSERT INTO daily_stats (date, attempts) VALUES (?, 1) "
                    "ON CONFLICT(date) DO UPDATE SET attempts=attempts+1",
                    (today,),
                )
                conn.commit()

                terminal_failure = False
                try:
                    if resume_path is None:
                        from modules.resume.resume_tailor import build_for_job
                        build_error = None
                        try:
                            resume_path = build_for_job(config, dict(current), conn)
                        except Exception as exc:
                            conn.rollback()
                            build_error = exc
                        conn.execute("BEGIN IMMEDIATE")
                        latest = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
                        if not latest or latest["status"] == "low_fit":
                            # A deleted job has no retry counter to refund.
                            refunded = not latest or conn.execute(
                                "UPDATE jobs SET attempts=attempts-1 WHERE id=? AND attempts=?",
                                (job_id, attempts),
                            ).rowcount
                            if refunded:
                                conn.execute("UPDATE daily_stats SET attempts=MAX(attempts-1, 0) WHERE date=?",
                                             (today,))
                            conn.commit()
                            if build_error is not None:
                                log_event(conn, "ERROR", "automation",
                                          f"Resume build failed for job {job_id}: {build_error}")
                            return
                        conn.commit()
                        if build_error is not None:
                            raise build_error

                    from modules.browser.browser_automation import ApplicationBot
                    result = ApplicationBot(config).apply_job(dict(current), conn, resume_path=resume_path)
                    if result.success or result.error == "needs_review":
                        return
                    error = ": ".join(str(part) for part in (result.error, result.notes) if part) or "Application failed"
                    level = "WARNING"
                    # Retrying can't help: no ATS URL and LinkedIn automation is off.
                    terminal_failure = result.error == "linkedin_automation_disabled"
                except Exception as exc:
                    conn.rollback()
                    error = str(exc) or type(exc).__name__
                    level = "ERROR"

                # A user can reset the retry budget while this attempt is running.
                if terminal_failure or attempts >= max_attempts:
                    conn.execute(
                        "UPDATE jobs SET status='failed', "
                        "notes=COALESCE(NULLIF(notes, '') || char(10), '') || ?, "
                        "updated_at=CURRENT_TIMESTAMP WHERE id=? AND status=? AND attempts=?",
                        (error, job_id, current["status"], attempts),
                    )
                else:
                    conn.execute(
                        "UPDATE jobs SET status='queued', "
                        "updated_at=strftime('%Y-%m-%d %H:%M:%f', 'now') "
                        "WHERE id=? AND status=? AND attempts=?",
                        (job_id, current["status"], attempts),
                    )
                log_event(conn, level, "automation", f"Auto-apply failed for job {job_id}: {error}")
            finally:
                conn.close()
    finally:
        _AUTOMATION_IN_PROGRESS.discard(job_id)


# ── Resume ─────────────────────────────────────────────────────────────────

@main_bp.route("/resume")
def resume():
    return render_template("templates_resume.html")


@main_bp.route("/resume/compile", methods=["POST"])
def compile_resume():
    from modules.resume.resume_compiler import ResumeCompiler, load_resume

    config = current_app.config["JOB_BOT"]
    db = get_db()
    try:
        pdf = ResumeCompiler(config.get("resume", {})).compile(load_resume())
        db.execute(
            "INSERT INTO logs (level, module, message) VALUES ('INFO', 'resume', ?)",
            (f"Compiled resume: {os.path.basename(pdf)}",),
        )
        db.commit()
        flash(f"Compiled {os.path.basename(pdf)}.", "success")
    except Exception as exc:
        db.execute(
            "INSERT INTO logs (level, module, message) VALUES ('ERROR', 'resume', ?)",
            (f"Resume compilation failed: {exc}",),
        )
        db.commit()
        flash(f"Resume compilation failed: {exc}", "error")
    return redirect(url_for("main.resume"))


# ── Settings ───────────────────────────────────────────────────────────────

@main_bp.route("/settings", methods=["GET", "POST"])
def settings():
    from utils.utils_helpers import load_config, save_config

    if request.method == "POST":
        cfg = load_config(use_env=False)

        # Guarantee every top-level section exists before writing into it
        cfg.setdefault("applicant", {})
        cfg.setdefault("job_search", {})
        cfg.setdefault("linkedin", {})
        cfg.setdefault("microsoft", {})
        cfg.setdefault("browser", {})
        cfg.setdefault("answers", {})
        ai = cfg.setdefault("openrouter" if "openrouter" in cfg and "llm" not in cfg else "llm", {})

        # AI — one key covers both form answering and resume tailoring
        ai["answer_questions"] = "ai_enabled" in request.form
        ai["tailor_resume"] = "ai_tailor_resume" in request.form
        ai_key = request.form.get("ai_api_key", "").strip()
        if ai_key:
            ai["api_key"] = ai_key

        # Applicant info
        cfg["applicant"]["name"]     = request.form.get("applicant_name", "").strip()
        cfg["applicant"]["email"]    = request.form.get("applicant_email", "").strip()
        cfg["applicant"]["phone"]    = request.form.get("applicant_phone", "").strip()
        cfg["applicant"]["linkedin"] = request.form.get("applicant_linkedin", "").strip()
        cfg["applicant"]["github"]   = request.form.get("applicant_github", "").strip()
        cfg["applicant"]["city"]     = request.form.get("applicant_city", "").strip()
        cfg["applicant"]["state"]    = request.form.get("applicant_state", "").strip()
        cfg["applicant"]["country"]  = request.form.get("applicant_country", "United States").strip()
        cfg["applicant"]["bio"]      = request.form.get("applicant_bio", "").strip()

        # Job search
        raw_kw  = request.form.get("keywords", "")
        raw_loc = request.form.get("locations", "")
        cfg["job_search"]["keywords"]             = [k.strip() for k in raw_kw.split(",")  if k.strip()]
        cfg["job_search"]["locations"]            = [l.strip() for l in raw_loc.split(",") if l.strip()]
        cfg["job_search"]["blacklisted_companies"] = [
            c.strip() for c in request.form.get("blacklist", "").split(",") if c.strip()
        ]
        cfg["job_search"]["job_types"]  = request.form.getlist("job_types")
        cfg["job_search"]["work_types"] = request.form.getlist("work_types")

        # LinkedIn
        cfg["linkedin"]["email"] = request.form.get("li_email", "").strip()
        li_pw = request.form.get("li_password", "").strip()
        if li_pw:
            cfg["linkedin"]["password"] = li_pw
        cfg["linkedin"]["applicant_filter"] = request.form.get("li_applicant_filter", "no_filter")
        raw_pages = request.form.get("li_max_pages", "3").strip()
        cfg["linkedin"]["max_pages"]   = int(raw_pages) if raw_pages.isdigit() else 3
        cfg["linkedin"]["date_posted"] = request.form.get("li_date_posted", "past_week")

        # Microsoft / Outlook
        cfg["microsoft"]["client_id"]    = request.form.get("ms_client_id", "").strip()
        ms_secret = request.form.get("ms_client_secret", "").strip()
        if ms_secret:
            cfg["microsoft"]["client_secret"] = ms_secret
        cfg["microsoft"]["tenant_id"]    = request.form.get("ms_tenant_id", "common").strip()
        cfg["microsoft"]["redirect_uri"] = request.form.get(
            "ms_redirect_uri", "http://localhost:5000/email/auth/callback"
        ).strip()

        # Application answers
        cfg["answers"]["work_authorization"]   = request.form.get("ans_work_authorization", "Yes")
        cfg["answers"]["requires_sponsorship"] = request.form.get("ans_requires_sponsorship", "No")
        cfg["answers"]["willing_to_relocate"]  = request.form.get("ans_willing_to_relocate", "No")
        cfg["answers"]["years_experience"]     = request.form.get("ans_years_experience", "").strip()
        cfg["answers"]["desired_salary"]       = request.form.get("ans_desired_salary", "").strip()
        cfg["answers"]["earliest_start_date"]  = request.form.get("ans_earliest_start_date", "2 weeks").strip()
        cfg["answers"]["cover_letter"]         = request.form.get("ans_cover_letter", "").strip()

        # Browser
        cfg["browser"]["headless"] = "headless" in request.form

        save_config(cfg)
        current_app.config["JOB_BOT"] = load_config()
        flash("Settings saved.", "success")
        return redirect(url_for("main.settings"))

    # Always read from disk so the form reflects the true persisted state
    return render_template("templates_settings.html", config=load_config(use_env=False))


# ── Applications history ───────────────────────────────────────────────────

@main_bp.route("/applications")
def applications():
    db = get_db()
    rows = db.execute("""
        SELECT a.id, a.submitted_at, a.notes, a.outcome,
               j.title, j.company, j.url, j.id AS job_id
        FROM applications a
        JOIN jobs j ON j.id = a.job_id
        ORDER BY a.submitted_at DESC
    """).fetchall()
    return render_template("templates_applications.html", applications=rows)


# ── Logs ───────────────────────────────────────────────────────────────────

@main_bp.route("/logs")
def logs():
    db = get_db()
    log_rows = db.execute("SELECT * FROM logs ORDER BY created_at DESC LIMIT 200").fetchall()
    return render_template("templates_logs.html", logs=log_rows)


# ── Outlook email sync ─────────────────────────────────────────────────────

@main_bp.route("/email/auth")
def email_auth():
    config = current_app.config["JOB_BOT"]
    ms = config.get("microsoft", {})
    if not ms.get("client_id") or not ms.get("client_secret"):
        flash(
            "Microsoft credentials not configured. "
            "Fill in client_id, client_secret, and tenant_id in Settings first.",
            "warning",
        )
        return redirect(url_for("main.settings"))

    from modules.email.email_outlook import OutlookMonitor
    auth_url = OutlookMonitor(config).get_auth_url()
    return redirect(auth_url)


@main_bp.route("/email/auth/callback")
def email_auth_callback():
    error = request.args.get("error")
    if error:
        flash(
            f"Microsoft auth error: {request.args.get('error_description', error)}",
            "error",
        )
        return redirect(url_for("main.dashboard"))

    code = request.args.get("code")
    if not code:
        flash("No authorization code received from Microsoft.", "error")
        return redirect(url_for("main.dashboard"))

    config = current_app.config["JOB_BOT"]
    from modules.email.email_outlook import OutlookMonitor
    result = OutlookMonitor(config).exchange_code(code)

    if "access_token" in result:
        flash("Outlook connected. You can now sync your inbox from the dashboard.", "success")
    else:
        flash(
            f"Outlook auth failed: {result.get('error_description', result.get('error', 'unknown error'))}",
            "error",
        )
    return redirect(url_for("main.dashboard"))


@main_bp.route("/email/disconnect", methods=["POST"])
def email_disconnect():
    from modules.email.email_outlook import TOKEN_CACHE_PATH
    if os.path.exists(TOKEN_CACHE_PATH):
        os.remove(TOKEN_CACHE_PATH)
    flash("Outlook disconnected.", "success")
    return redirect(url_for("main.dashboard"))


@main_bp.route("/email/sync", methods=["POST"])
def email_sync():
    config = current_app.config["JOB_BOT"]
    from modules.email.email_outlook import OutlookMonitor
    if not OutlookMonitor(config).is_authenticated():
        flash("Outlook not connected — click Connect Outlook first.", "warning")
        return redirect(url_for("main.dashboard"))

    t = threading.Thread(target=_email_sync_worker, args=(config,), daemon=True)
    t.start()
    flash("Email sync started. Check the Logs page for results.", "info")
    return redirect(url_for("main.dashboard"))


def _email_sync_worker(config: dict) -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        from modules.email.email_outlook import OutlookMonitor
        result = OutlookMonitor(config).sync(conn)
        conn.execute(
            "INSERT INTO logs (level, module, message) VALUES ('INFO', 'email', ?)",
            (
                f"Sync complete — {result['processed']} emails scanned, "
                f"{result['updated']} job(s) updated",
            ),
        )
        conn.commit()
    except Exception as exc:
        conn.execute(
            "INSERT INTO logs (level, module, message) VALUES ('ERROR', 'email', ?)",
            (f"Email sync failed: {exc}",),
        )
        conn.commit()
    finally:
        conn.close()


# ── Live stats API ─────────────────────────────────────────────────────────

@main_bp.route("/api/recent-applications")
def api_recent_applications():
    from datetime import datetime, timezone
    db = get_db()
    rows = db.execute("""
        SELECT a.submitted_at, j.title, j.company
        FROM applications a
        JOIN jobs j ON j.id = a.job_id
        ORDER BY a.submitted_at DESC LIMIT 10
    """).fetchall()

    def time_ago(ts_str):
        if not ts_str:
            return "a while ago"
        try:
            ts = datetime.strptime(str(ts_str)[:19], "%Y-%m-%d %H:%M:%S")
            delta = int((datetime.utcnow() - ts).total_seconds())
            if delta < 60:
                return f"{delta}s ago"
            if delta < 3600:
                return f"{delta // 60}m ago"
            if delta < 86400:
                return f"{delta // 3600}h ago"
            return f"{delta // 86400}d ago"
        except Exception:
            return "recently"

    items = [
        {"label": f"Applied to {r['title']} at {r['company']} {time_ago(r['submitted_at'])}"}
        for r in rows
    ]
    return jsonify(items)


@main_bp.route("/api/last-scrape")
def api_last_scrape():
    db = get_db()
    row = db.execute(
        "SELECT created_at FROM logs WHERE module='scraper' ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    return jsonify({"ts": str(row["created_at"]) if row else None})


@main_bp.route("/api/stats")
def api_stats():
    db = get_db()
    total      = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    applied    = db.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('applied','interview','offer','rejected')").fetchone()[0]
    interviews = db.execute("SELECT COUNT(*) FROM jobs WHERE status='interview'").fetchone()[0]
    offers     = db.execute("SELECT COUNT(*) FROM jobs WHERE status='offer'").fetchone()[0]
    rate       = round((interviews + offers) / applied * 100) if applied else 0
    return jsonify({"total": total, "applied": applied, "success_rate": rate})


# ── Extension ingest ────────────────────────────────────

# The Chrome extension POSTs whatever LinkedIn loaded into the browser while
# you browse normally. Cards give title/company/location; opening a job sends
# a second payload with description/applicants/apply_url. Both hit this route,
# so every field is optional and COALESCE keeps the richer value.
#
# updated_at is deliberately NOT bumped here: it means "JobBot workflow state
# changed", and the queue scheduler (app.py) pops queued jobs by it while the
# detail timeline reads it as the applied/interview date. Passive capture is
# not a state change, so re-seeing a card must not touch it.
_LI_JOB_URL = re.compile(r"^https://www\.linkedin\.com/jobs/view/\d+/$")

# The extension chunks to this size and retries until it gets a 200, so an
# oversized batch is a client bug. Rejecting it keeps the contract the retry
# loop depends on: a 200 means every submitted job was processed.
_MAX_BATCH = 200


# ── The localhost trust boundary ───────────────────────────────────────────
# Binding to 127.0.0.1 keeps the network out. It does not keep the *browser*
# out: any page you visit can POST to 127.0.0.1 from your own machine, and
# CORS only stops the attacker reading the reply — the write still lands. So
# an ingest request has to prove three things:
#   * its Host is loopback, which is what stops a hostile name resolving to
#     127.0.0.1 (DNS rebinding) from reaching this route;
#   * its Origin is not a web page — the extension sends none, or its own
#     chrome-extension:// origin;
#   * it carries the shared token, which is served over a route whose reply no
#     web page can read, because JobBot never sends a CORS header. The
#     extension reads it because host_permissions exempt it from CORS.
# Requiring application/json does the rest: a cross-site fetch with that
# content type must preflight, and there is no OPTIONS handler to satisfy it.
#
# This is a boundary against other pages in your browser, and nothing more.
# Malware already running as you reads the token file and walks straight
# through it, and so would anything that can read this repository.
_TOKEN_ENV = "JOB_BOT_INGEST_TOKEN"
_TOKEN_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           ".jobbot_ingest_token")
_LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}
_EXT_ORIGINS = ("chrome-extension://", "moz-extension://", "safari-web-extension://")


def _ingest_token():
    """The shared secret: from the environment, else a 0600 file made on first use."""
    env = os.environ.get(_TOKEN_ENV)
    if env:
        return env
    try:
        with open(_TOKEN_FILE) as fh:
            token = fh.read().strip()
        if token:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    fd = os.open(_TOKEN_FILE, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(token)
    return token


def _reject_foreign_caller():
    """A (body, status) tuple if this request is not the local extension, else None."""
    if request.host.split(":")[0] not in _LOOPBACK:
        return jsonify({"error": "ingest is loopback-only"}), 403
    origin = request.headers.get("Origin")
    if origin and not origin.startswith(_EXT_ORIGINS):
        return jsonify({"error": "cross-origin ingest is refused"}), 403
    return None


@main_bp.route("/api/ingest/token", methods=["GET"])
def ingest_token():
    """
    Hands the extension its token. Deliberately without any CORS header: a web
    page may send this request but can never read the answer, while the
    extension reads it fine. That asymmetry is the whole bootstrap — it saves
    copying a secret by hand, and gives a hostile page nothing.
    """
    return _reject_foreign_caller() or jsonify({"token": _ingest_token()})


# ── Payload schema ─────────────────────────────────────────────────────────
# Every field the extension may send, and the length kept for it. Anything
# else in a job object is ignored — a newer extension adding a field must not
# silently wipe out capture — but anything listed here with the wrong type
# skips the whole job instead of being coerced. str({"a": 1}) is not a title,
# and a half-written row is worse than a visible `skipped` count.
_TEXT_LIMITS = {"url": 300, "title": 300, "company": 200, "location": 200,
                "description": 20000, "apply_url": 1000}
_MAX_APPLICANTS = 1_000_000
# apply_url is rendered into an href on the job detail page, so a javascript:
# or data: scheme here is script execution in JobBot's own origin later on.
_SAFE_SCHEMES = ("http://", "https://")


def _identity(val):
    """
    First meaningful segment of a name, normalised for comparison, so that
    "AMD · 10,001+ employees", "AMD\nFollow" and " amd " all reduce to "amd".
    """
    if not val:
        return ""
    head = re.split(r"[·•\n]", val, maxsplit=1)[0]
    return " ".join(head.split()).casefold()


def _clean(val, limit=500):
    if val is None:
        return None
    return val.strip()[:limit] or None


def _validated(raw):
    """One job as it may be stored, or None if the client sent something it shouldn't."""
    if not isinstance(raw, dict):
        return None
    for key in _TEXT_LIMITS:
        if raw.get(key) is not None and not isinstance(raw[key], str):
            return None

    url = _clean(raw.get("url"), _TEXT_LIMITS["url"])
    if not url or not _LI_JOB_URL.match(url):
        return None

    apply_url = _clean(raw.get("apply_url"), _TEXT_LIMITS["apply_url"])
    if apply_url and not apply_url.lower().startswith(_SAFE_SCHEMES):
        return None

    count = raw.get("applicant_count")
    # bool is an int in Python, and True is not an applicant count.
    if count is not None and (isinstance(count, bool) or not isinstance(count, int)
                              or not 0 <= count <= _MAX_APPLICANTS):
        return None

    easy = raw.get("easy_apply")
    if easy is not None and not isinstance(easy, bool):
        return None

    company = _clean(raw.get("company"), _TEXT_LIMITS["company"])
    location = _clean(raw.get("location"), _TEXT_LIMITS["location"])
    # A company name is not a location. LinkedIn renders both in one strip, so
    # a client that picks the wrong segment would otherwise overwrite a good
    # location with "AMD". Degrade to None and let COALESCE keep what is
    # already stored. ponytail: compares within the payload only — a client
    # that sends a bad location and no company slips through.
    if location and _identity(location) == _identity(company):
        location = None

    return (url, _clean(raw.get("title"), _TEXT_LIMITS["title"]), company, location,
            _clean(raw.get("description"), _TEXT_LIMITS["description"]),
            count, None if easy is None else int(easy), apply_url)


@main_bp.route("/api/ingest/linkedin", methods=["POST"])
def ingest_linkedin():
    denied = _reject_foreign_caller()
    if denied:
        return denied
    if not hmac.compare_digest(request.headers.get("X-JobBot-Token", ""), _ingest_token()):
        return jsonify({"error": "bad or missing X-JobBot-Token"}), 401
    if not request.is_json:
        return jsonify({"error": "expected Content-Type: application/json"}), 415

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        return jsonify({"error": "expected {'jobs': [...]}"}), 400
    jobs = payload["jobs"]
    if len(jobs) > _MAX_BATCH:
        return jsonify({"error": f"batch of {len(jobs)} exceeds the {_MAX_BATCH} limit"}), 413

    db = get_db()
    saved = skipped = 0
    for raw in jobs:
        row = _validated(raw)
        if row is None:
            skipped += 1
            continue
        # status is a literal here and absent from the UPDATE on purpose: a
        # captured job lands as 'discovered', and nothing the extension sends
        # can move it to 'queued' — the only status the auto-apply scheduler
        # in app.py picks up. Passive capture can never start a Playwright
        # session, however the payload is crafted.
        db.execute(
            """INSERT INTO jobs
                   (url, title, company, location, source, status,
                    description, applicant_count, easy_apply, apply_url)
               VALUES (?, ?, ?, ?, 'linkedin', 'discovered', ?, ?, ?, ?)
               ON CONFLICT(url) DO UPDATE SET
                   title           = COALESCE(excluded.title,           jobs.title),
                   company         = COALESCE(excluded.company,         jobs.company),
                   location        = COALESCE(excluded.location,        jobs.location),
                   description     = COALESCE(excluded.description,     jobs.description),
                   applicant_count = COALESCE(excluded.applicant_count, jobs.applicant_count),
                   easy_apply      = COALESCE(excluded.easy_apply,      jobs.easy_apply),
                   apply_url       = COALESCE(excluded.apply_url,       jobs.apply_url)""",
            row,
        )
        saved += 1

    db.commit()
    # saved + skipped == received is the whole contract: nothing was dropped.
    return jsonify({"received": len(jobs), "saved": saved, "skipped": skipped,
                    "total": db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]})


# ── Demo seed ──────────────────────────────────────────────────────────────

@main_bp.route("/demo/seed", methods=["POST"])
def seed_demo():
    from database.database_db import seed_demo_data
    count = seed_demo_data()
    flash(f"Demo data loaded ({count} jobs added).", "success")
    return redirect(url_for("main.dashboard"))
