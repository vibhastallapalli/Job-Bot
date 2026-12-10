"""Regression checks for review fixes to boards and discovery (offline, temp DB)."""

import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

from test_support import DB, WATCHLIST, assert_test_db, write_watchlist

assert_test_db()

from database.database_db import init_db
from modules.jobs.jobs_boards import BoardsSource, parse_job
from modules.jobs.jobs_discovery import discover_boards
from modules.jobs.jobs_watchlist import load_watchlist
from test_boards import POSTED, board, greenhouse
from test_freehire import response


def check_untrusted_urls():
    lever = parse_job(board("lever", "acme"), {"id": "1", "text": "Intern", "hostedUrl": "javascript:alert(1)"})
    assert lever["url"] == "https://jobs.lever.co/acme/1"
    evil = parse_job(board("lever", "acme"), {"id": "1", "text": "Intern", "hostedUrl": "https://lever.co.evil.com/x"})
    assert evil["url"] == "https://jobs.lever.co/acme/1"
    good = parse_job(board("lever", "acme"), {"id": "1", "text": "Intern", "hostedUrl": "https://jobs.lever.co/acme/1"})
    assert good["url"] == "https://jobs.lever.co/acme/1"
    ashby = parse_job(board("ashby", "acme"), {"id": "9", "title": "Intern", "jobUrl": "data:text/html,x"})
    assert ashby["url"] == "https://jobs.ashbyhq.com/acme/9"


def check_malformed_board_does_not_starve(db):
    # A poisoned SmartRecruiters page must not abort the run or lose round-robin progress.
    write_watchlist([board("smartrecruiters", "poison"), board("greenhouse", "good")])
    sr = "https://api.smartrecruiters.com/v1/companies/poison/postings"

    def get(url, *, params=None, **kwargs):
        if "smartrecruiters" in url:
            return response(data={"totalFound": 1, "content": ["not-a-dict"]})
        return response(data={"jobs": [greenhouse(5, "Data Intern")]})

    with patch("requests.get", side_effect=get), \
         patch("modules.jobs.jobs_common.score_job", side_effect=lambda c, r, res, d: r), \
         patch("modules.jobs.jobs_common.load_resume", return_value={}):
        jobs = BoardsSource({}).fetch(db)
    assert [job["external_id"] for job in jobs] == ["greenhouse:good:5"]
    boards = {entry["token"]: entry for entry in load_watchlist()["boards"]}
    assert boards["poison"]["last_status"] == "error" and boards["poison"]["last_fetched_at"]
    assert boards["good"]["last_status"] == "ok"


def check_discovery_keeps_partial_results(db):
    write_watchlist([])
    config = {"discovery": {"sources": ["exa"], "exa_queries": ["q"], "max_new_boards": 5}}

    def search(run, queries, key):
        yield "https://jobs.ashbyhq.com/found-before-error/1"
        raise ValueError("Exa MCP returned an RPC or tool error")

    with patch("modules.jobs.jobs_discovery.search_urls", side_effect=search), \
         patch("requests.get", return_value=response(data={"jobs": []})):
        counts = discover_boards(config, db)
    assert counts["discovery:exa"]["status"] == "error"
    assert [entry["token"] for entry in load_watchlist()["boards"]] == ["found-before-error"]


def check_import_shapes(db):
    write_watchlist([])
    path = WATCHLIST.with_name("employer-boards.json")
    path.write_text(json.dumps(["junk", None, {"platform": "greenhouse", "slug": "ok-board"},
                                {"platform": "lever", "slug": "../evil"}]), encoding="utf-8")
    config = {"discovery": {"sources": ["import"], "import_files": [str(path)]}}
    counts = discover_boards(config, db)
    assert counts["discovery:import"]["status"] == "ok"
    assert [entry["token"] for entry in load_watchlist()["boards"]] == ["ok-board"]
    path.write_text('{"platform": "greenhouse"}', encoding="utf-8")
    assert discover_boards(config, db)["discovery:import"]["status"] == "error"


if __name__ == "__main__":
    init_db()
    check_untrusted_urls()
    with closing(sqlite3.connect(DB)) as conn, patch("modules.jobs.jobs_health.time.sleep"):
        check_malformed_board_does_not_starve(conn)
        check_discovery_keeps_partial_results(conn)
        check_import_shapes(conn)
    print("Board review regression checks passed.")
