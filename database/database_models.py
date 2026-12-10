"""
SQLite schema.  All CREATE TABLE statements use IF NOT EXISTS so init_db()
is safe to call on an already-populated database.

New columns added after initial release (description, applicant_count,
easy_apply) are handled by migrate_db() in db.py for existing installs.
"""

LLM_USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id            INTEGER NOT NULL REFERENCES jobs(id),
    task              TEXT NOT NULL,
    model             TEXT NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    cost              REAL,
    created_at        DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""

SOURCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    requested INTEGER NOT NULL,
    returned INTEGER NOT NULL,
    inserted INTEGER NOT NULL,
    capped INTEGER NOT NULL,
    http_errors INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ok', 'blocked', 'error')),
    note TEXT,
    est_cost REAL
);
CREATE INDEX IF NOT EXISTS source_runs_by_source ON source_runs(source, id);
CREATE TABLE IF NOT EXISTS source_pauses (
    source TEXT PRIMARY KEY,
    paused_at TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS freehire_board_urls (
    url TEXT PRIMARY KEY,
    priority INTEGER NOT NULL
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    url             TEXT    NOT NULL UNIQUE,
    title           TEXT,
    company         TEXT,
    location        TEXT,
    source          TEXT,
    status          TEXT    DEFAULT 'discovered',
    description     TEXT,
    applicant_count INTEGER,
    easy_apply      INTEGER DEFAULT 0,
    attempts        INTEGER DEFAULT 0,
    notes           TEXT,
    kw_score        REAL,
    fit_score       REAL,
    fit_reasons     TEXT,
    role_family     TEXT,
    resume_coverage REAL,
    posted_at       TEXT,
    posted_at_source TEXT NOT NULL DEFAULT 'unknown',
    discovered_at   DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS applications (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id       INTEGER NOT NULL REFERENCES jobs(id),
    resume_id    INTEGER REFERENCES resumes(id),
    submitted_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    notes        TEXT,
    outcome      TEXT DEFAULT 'pending'
);

CREATE TABLE IF NOT EXISTS resumes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    pdf_path      TEXT NOT NULL,
    template_path TEXT,
    compiled_at   DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    level      TEXT     DEFAULT 'INFO',
    module     TEXT,
    message    TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS daily_stats (
    date    TEXT    PRIMARY KEY,
    applied INTEGER DEFAULT 0,
    attempts INTEGER DEFAULT 0
);
""" + LLM_USAGE_SCHEMA
