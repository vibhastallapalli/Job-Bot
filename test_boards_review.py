"""Regression checks for review fixes to boards and discovery (offline, temp DB)."""

import json
import logging
import sqlite3
from contextlib import closing
from unittest.mock import patch

from test_support import DB, WATCHLIST, assert_test_db, write_watchlist

assert_test_db()

from database.database_db import init_db
from modules.jobs.jobs_boards import BoardsSource, parse_job
from modules.jobs.jobs_discovery import discover_boards
from modules.jobs.jobs_watchlist import load_watchlist
from test_boards import board, greenhouse, mcp_event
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
    for url in ("https://evil.example\\@jobs.lever.co/x", "https://jobs.lever.co:bad/x", 7):
        job = parse_job(board("lever", "acme"), {"id": "1", "text": "Intern", "hostedUrl": url})
        assert job["url"] == "https://jobs.lever.co/acme/1"


def check_malformed_board_does_not_starve(db):
    # A poisoned SmartRecruiters page must not abort the run or lose round-robin progress.
    write_watchlist([board("smartrecruiters", "poison"), board("greenhouse", "good")])
    def get(url, *, params=None, **kwargs):
        if "smartrecruiters" in url:
            return response(data={"totalFound": 1, "content": ["not-a-dict"]})
        return response(data={"jobs": [greenhouse(5, "Data Intern")]})

    resume = WATCHLIST.with_name("resume.json")
    resume.write_text("{}", encoding="utf-8")
    with patch("requests.get", side_effect=get), \
         patch("modules.jobs.jobs_common.score_job", side_effect=lambda c, r, res, d: r):
        jobs = BoardsSource({"resume": {"data": str(resume)}}).fetch(db)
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
    path.write_text(json.dumps(["junk", None, {"platform": 7, "slug": "bad-platform"},
                                {"platform": "greenhouse", "slug": "ok-board"},
                                {"platform": "lever", "slug": "../evil"}]), encoding="utf-8")
    config = {"discovery": {"sources": ["import"], "import_files": [str(path)]}}
    counts = discover_boards(config, db)
    assert counts["discovery:import"]["status"] == "ok"
    assert [entry["token"] for entry in load_watchlist()["boards"]] == ["ok-board"]
    path.write_text('{"platform": "greenhouse"}', encoding="utf-8")
    assert discover_boards(config, db)["discovery:import"]["status"] == "error"


def check_board_block_scope(db):
    write_watchlist([board("greenhouse", token) for token in ("first", "peer", "second", "later")])
    with patch("requests.get", side_effect=[response(403), response(data={"jobs": []}), response(401)]) as get:
        source = BoardsSource({})
        source.fetch(db)
    assert get.call_count == 3
    assert source.counts["board:greenhouse:peer"]["status"] == "ok"
    assert source.counts["board:greenhouse:later"]["status"] == "paused"
    saved = {row["token"]: row for row in load_watchlist()["boards"]}
    assert all(saved[token]["active"] and saved[token]["last_status"] == "blocked" for token in ("first", "second"))
    assert {row[0] for row in db.execute("SELECT source FROM source_pauses")} == {
        "board:greenhouse:first", "board:greenhouse:second", "ats:greenhouse"}
    with db:
        db.execute("DELETE FROM source_pauses")


def check_soft_blocks(db):
    for text, status in ((b"Rate-limit exceeded", "blocked"), (b"<html>Access denied</html>", "blocked"),
                         (b"Too many requests", "blocked"), (b"Unexpected response", "error")):
        write_watchlist([board("greenhouse", "soft")])
        reply = response()
        reply._content = text
        with patch("requests.get", return_value=reply):
            BoardsSource({}).fetch(db)
        assert load_watchlist()["boards"][0]["last_status"] == status
        assert db.execute("SELECT source FROM source_pauses").fetchall() == (
            [("ats:greenhouse",)] if status == "blocked" else [])
        with db:
            db.execute("DELETE FROM source_pauses")


def check_exa_rpc_errors(db):
    write_watchlist([])
    config = {"discovery": {"sources": ["exa"], "exa_queries": ["one", "two"]}}
    initial = mcp_event(1, {})
    initial.headers["mcp-session-id"] = "test-session"
    results = mcp_event(2, {"content": [{"text": "URL: https://jobs.ashbyhq.com/before-limit/1"}]})
    for reply, status in (
        (response(data={"id": 3, "error": {"message": "Unknown method"}}), "error"),
        (response(data={"id": 3, "error": {"message": "Upstream HTTP 429"}}), "blocked"),
        (mcp_event(3, {"isError": True, "content": [{"text": "Quota exceeded"}]}), "blocked"),
    ):
        write_watchlist([])
        with (patch("requests.post", side_effect=[initial, response(202), results, reply]),
              patch("requests.get", return_value=response(data={"jobs": []}))):
            assert discover_boards(config, db)["discovery:exa"]["status"] == status
        assert load_watchlist()["boards"][0]["token"] == "before-limit"
        assert db.execute("SELECT source FROM source_pauses").fetchall() == (
            [("discovery:exa",)] if status == "blocked" else [])
        with db:
            db.execute("DELETE FROM source_pauses")

    write_watchlist([])
    limited = mcp_event(3, {"isError": True, "content": [{"text": "Too many requests"}]})
    with (patch("requests.post", side_effect=[initial, response(202), results, limited]),
          patch("requests.get", return_value=response(429))):
        assert discover_boards(config, db)["discovery:exa"]["status"] == "blocked"
    assert {row[0] for row in db.execute("SELECT source FROM source_pauses")} == {"discovery:exa", "ats:ashby"}
    with db:
        db.execute("DELETE FROM source_pauses")


def check_empty_smartrecruiters_discovery(db):
    write_watchlist([])
    config = {"discovery": {"sources": ["exa"], "exa_queries": ["q"]}}
    with (patch("modules.jobs.jobs_discovery.search_urls", return_value=["https://jobs.smartrecruiters.com/empty/1"]),
          patch("requests.get", return_value=response(data={"totalFound": 0, "content": []})) as get):
        assert discover_boards(config, db)["discovery:exa"]["inserted"] == 1
        assert load_watchlist()["boards"][0]["last_status"] == "unverified"
        BoardsSource({}).fetch(db)
        BoardsSource({}).fetch(db)
        assert get.call_count == 3
        saved = load_watchlist()["boards"][0]
        assert saved["active"] and saved["last_status"] == "empty"
        # An already verified board can also return zero on all search terms.
        write_watchlist([{**saved, "last_status": "ok"}])
        BoardsSource({}).fetch(db)
        assert get.call_count == 6 and load_watchlist()["boards"][0]["last_status"] == "empty"


def check_watchlist_defaults():
    WATCHLIST.write_text("{}", encoding="utf-8")
    assert load_watchlist()["boards"] == []
    WATCHLIST.write_text(json.dumps({"boards": [{"ats": "lever"}, {"token": "missing-ats"},
                                                {"ats": "ashby", "token": "valid"}]}), encoding="utf-8")
    with patch.object(logging.getLogger("modules.jobs.jobs_watchlist"), "warning") as warning:
        saved = load_watchlist()
    assert warning.call_count == 2 and saved["max_boards_per_run"] == 120
    assert saved["boards"] == [dict(ats="ashby", token="valid", name="valid", active=True,
                                    last_fetched_at=None, last_status="unverified")]


def check_token_shapes():
    from modules.jobs.jobs_watchlist import valid_board
    # Live Ashby/Lever tokens seen in nana-jobs' board list.
    for ats, token in (("ashby", "rivianvw.tech"), ("ashby", "forward%20financing"),
                       ("lever", "arcteryx.com"), ("ashby", "Mistral.AI"), ("greenhouse", "stripe")):
        assert valid_board(ats, token), token
    for token in ("..", "a/../b", "../x", ".hidden", "a/b", "a b", "", "a?x=1", ".", "%2e%2e", "%2e", "a%2Fb", "a%5Cb", "a%3Fb", "a%23b", "a%", "a%zz", "a%25b", "a\\b", "a#b", "é", "a\n"):
        assert not valid_board("ashby", token), token


def check_month_terms_ignore_deadlines():
    from datetime import datetime, timezone
    from modules.jobs.jobs_common import _filter_reason
    cutoff = datetime(2020, 1, 1, tzinfo=timezone.utc)
    job = dict(title="Software Engineer Intern", external_id="x")
    for text in ("Graduating May 2028 or later", "Applications close December 2026.",
                 "Must graduate by April 2027", "Founded in March 2015", "Fall 2026 application deadline",
                 "Apply by January 2027 for Summer 2027", "8-month co-op May-Dec 2027"):
        assert _filter_reason(job, text, cutoff, set()) is None, text
    for text in ("Starts January 2027", "Start date: Sept. 2026"):
        assert _filter_reason(job, text, cutoff, set()) == "wrong_term", text


if __name__ == "__main__":
    init_db()
    check_month_terms_ignore_deadlines()
    check_token_shapes()
    check_untrusted_urls()
    with closing(sqlite3.connect(DB)) as conn, patch("modules.jobs.jobs_health.time.sleep"):
        check_malformed_board_does_not_starve(conn)
        check_discovery_keeps_partial_results(conn)
        check_import_shapes(conn)
        check_board_block_scope(conn)
        check_soft_blocks(conn)
        check_exa_rpc_errors(conn)
        check_empty_smartrecruiters_discovery(conn)
        check_watchlist_defaults()
    print("Board review regression checks passed.")
