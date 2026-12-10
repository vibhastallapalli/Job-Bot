"""Offline employer-board and discovery self-checks."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import requests

from test_support import DB, WATCHLIST, assert_test_db, write_watchlist

assert_test_db()

from app import create_app
from database.database_db import init_db
from modules.jobs.jobs_boards import BoardsSource, _board_locations
from modules.jobs.jobs_common import _filter_reason, is_placement, title_reason
from modules.jobs.jobs_discovery import discover_boards
from modules.jobs.jobs_freehire import FreehireSource
from modules.jobs.jobs_watchlist import extract_board, load_watchlist
from test_freehire import job, response

TODAY = datetime.now(timezone.utc)
POSTED = TODAY.isoformat()
CONFIG = {"freehire": {"queries": ["intern"], "max_pages": 2}}


def board(ats, token="acme"):
    return {"ats": ats, "token": token}


def greenhouse(job_id, title, **fields):
    return {"id": job_id, "title": title, "first_published": POSTED,
            "company_name": "Acme", "location": {"name": "Toronto"}, **fields}


def check_ats(db):
    write_watchlist([board(ats) for ats in ("greenhouse", "lever", "lever_eu", "ashby", "smartrecruiters")]
                    + [board("greenhouse", "ACME")])
    sr = "https://api.smartrecruiters.com/v1/companies/acme/postings"
    detail = sr + "/smart"
    raw = dict(id="smart", name="Research Student", ref=detail, releasedDate=POSTED,
               location={"city": "Toronto", "country": "CA"}, company={"name": "SR Acme"})
    sr_calls = []

    def get(url, *, params=None, **kwargs):
        assert kwargs == {"timeout": 20, "allow_redirects": False, "headers": {"User-Agent": "job-bot/0.1"}}
        if "greenhouse" in url:
            assert params == {"content": "true"}
            return response(data={"jobs": [
                greenhouse(1, "Software Intern", absolute_url="https://acme.example/jobs?gh_jid=1",
                           content="&lt;p&gt;C++ &amp;amp; Python&lt;/p&gt;"),
                greenhouse(2, "Security Co-op", absolute_url="https://boards.greenhouse.io/acme/jobs/2"),
            ]})
        if "lever" in url:
            assert params == {"mode": "json"}
            eu = "api.eu." in url
            return response(data=[{"id": "lev", "text": "EU Intern" if eu else "US Intern",
                                   "createdAt": int(TODAY.timestamp() * 1000),
                                   "categories": {"location": "Boston" if eu else "Toronto"}}])
        if "ashby" in url:
            assert params == {"includeCompensation": "true"}
            return response(data={"jobs": [
                {"id": "listed", "title": "ML Intern", "publishedAt": POSTED, "isListed": True},
                {"id": "unlisted", "title": "QA Intern", "publishedAt": POSTED, "isListed": False},
            ]})
        if url == detail:
            return response(data={"jobAd": {"sections": {"jobDescription": {"text": "<p>Learn SQL</p>"}}}})
        if url == sr and "q" not in params:
            assert params == {"limit": 1, "offset": 0}
            return response(data={"totalFound": 2, "content": []})
        assert url == sr and params["limit"] == 100
        args = params["q"], params["offset"]
        sr_calls.append(args)
        if args == ("intern", 0):
            return response(data={"content": [{"id": "skip", "name": "Manager Intern"}], "totalFound": 2})
        if args == ("intern", 1) or args == ("student", 0):
            return response(data={"content": [raw], "totalFound": 1 if args[1] == 0 else 2})
        return response(data={"content": [], "totalFound": 0})

    source = BoardsSource(CONFIG)
    with patch("requests.get", side_effect=get) as mocked:
        inserted = {row["external_id"]: row for row in source.fetch(db)}
    assert sr_calls == [("intern", 0), ("intern", 1), ("co-op", 0), ("student", 0)]
    assert sum(call.args[0] == detail for call in mocked.call_args_list) == 1
    assert len(inserted) == 6 and len(source.counts) == 5
    assert inserted["greenhouse:acme:1"]["description"] == "C++ & Python"
    assert inserted["greenhouse:acme:1"]["url"] == "https://job-boards.greenhouse.io/acme/jobs/1"
    assert inserted["greenhouse:acme:2"]["url"] == "https://boards.greenhouse.io/acme/jobs/2"
    assert inserted["lever:acme:lev"]["url"] == "https://jobs.lever.co/acme/lev"
    assert inserted["lever_eu:acme:lev"]["url"] == "https://jobs.eu.lever.co/acme/lev"
    assert inserted["ashby:acme:listed"]["url"] == "https://jobs.ashbyhq.com/acme/listed"
    assert inserted["smartrecruiters:acme:smart"]["description"] == "Learn SQL"
    assert inserted["smartrecruiters:acme:smart"]["apply_url"] == "https://jobs.smartrecruiters.com/acme/smart"
    assert all(row["source"] == "watchlist" and row["posted_at_source"] == "employer"
               for row in inserted.values())
    print("ATS parsing, EU Lever, unlisted Ashby, and SmartRecruiters queries/detail/pagination passed.")


def check_location_shapes():
    # Live Ashby data had "address" as a plain string; it must not crash the run.
    assert _board_locations("ashby", {"location": "Toronto", "address": "Toronto, ON"})[0][0] == "Toronto"
    assert _board_locations("greenhouse", {"location": "Remote", "offices": ["x", None]})


def check_locations(db):
    write_watchlist([board(ats, "locations") for ats in
                     ("greenhouse", "lever", "ashby", "smartrecruiters")])
    places = {
        "toronto": ("Toronto", True),
        "singapore": ("Singapore", False),
        "london": ("London", False),
        "bucharest": ("Bucharest", False),
        "us-multi": ("New York, Seattle, South San Francisco HQ", True),
        "us-multi-two": ("San Francisco, New York City, Seattle", True),
        "region-code": ("Research Triangle Park, NC", True),
        "province-code": ("London, ON", True),
        "us-dotted": ("Remote - U.S.", True),
        "us-remote": ("Remote - US", True),
        "uk-remote": ("Remote - UK", False),
        "remote": ("Remote", True),
        "unknown": ("", True),
    }
    greenhouse_jobs = [
        greenhouse(job_id, f"{job_id} Location Intern", location={"name": label})
        for job_id, (label, _) in places.items()
    ]
    greenhouse_jobs.append(greenhouse("office", "Office Location Intern", location={"name": "London"},
                                      offices=[{"name": "Singapore"}, {"name": "Palo Alto"}]))
    lever_jobs = [
        {"id": "multi", "text": "Lever Multi Location Intern", "country": "gb",
         "categories": {"location": "London", "allLocations": ["London", "Seattle"]}},
        {"id": "country", "text": "Lever Structured Country Intern", "country": "us",
         "categories": {"location": "Somewhere"}},
        {"id": "duplicate", "text": "Lever Structured Duplicate Intern", "country": "gb",
         "categories": {"location": "Remote", "allLocations": ["Remote"]}},
        {"id": "structured-alt", "text": "Lever Structured Alternative Intern", "country": "gb",
         "categories": {"location": "London", "allLocations": [{"name": "Somewhere", "country": "CA"}]}},
    ]

    def address(country):
        return {"postalAddress": {"addressCountry": country}}

    ashby_jobs = [
        {"id": "primary", "title": "Ashby Primary Location Intern",
         "location": "Somewhere", "address": address("CAN")},
        {"id": "secondary", "title": "Ashby Secondary Location Intern", "location": "London",
         "address": address("GB"),
         "secondaryLocations": [{"location": "Somewhere", "address": address("United States")}]},
        {"id": "text-secondary", "title": "Ashby Text Alternative Intern",
         "location": "London", "secondaryLocations": [{"location": "San Jose"}]},
        {"id": "foreign", "title": "Ashby Foreign Location Intern",
         "location": "Austin", "address": address("GB")},
    ]

    sr_locations = {
        "ro": "Bucharest", "us": "Somewhere", "vn": "Hanoi", "th": "Bangkok",
        "gb": "London", "cz": "Prague", "de": "Berlin",
    }

    def get(url, *, params=None, **kwargs):
        if "greenhouse" in url:
            return response(data={"jobs": greenhouse_jobs})
        if "lever" in url:
            return response(data=lever_jobs)
        if "ashby" in url:
            return response(data={"jobs": ashby_jobs})
        if params is None:
            return response(data={"location": {"city": sr_locations[url.rsplit("/", 1)[1]]}})
        return response(data={"totalFound": len(sr_locations), "content": [
            {"id": country, "name": f"Bosch {country} Location Intern",
             "location": {"country": country, "city": city}}
            for country, city in sr_locations.items()
        ]})

    source = BoardsSource(CONFIG)
    with patch("requests.get", side_effect=get):
        inserted = {row["external_id"] for row in source.fetch(db)}
    expected = {f"greenhouse:locations:{job_id}" for job_id, (_, keep) in places.items() if keep}
    expected.update({
        "greenhouse:locations:office", "lever:locations:multi", "lever:locations:country",
        "lever:locations:structured-alt", "ashby:locations:primary", "ashby:locations:secondary",
        "ashby:locations:text-secondary", "smartrecruiters:locations:us",
    })
    assert inserted == expected, (inserted - expected, expected - inserted)
    assert [source.counts[f"board:{ats}:locations"]["wrong_location"]
            for ats in ("greenhouse", "lever", "ashby", "smartrecruiters")] == [4, 1, 1, 6]
    print("Canada/US board location filtering passed for all ATS shapes and live examples.")


def check_filters_and_dates(db):
    write_watchlist([board("greenhouse", "another")])
    old = (TODAY - timedelta(days=30)).isoformat()
    titles = [
        ("Senior Data Intern", POSTED), ("Software Engineer", POSTED),
        ("Finance Co-op Fall 2027", POSTED), ("Product Intern", old), ("Data Science Intern", POSTED),
        ("Closed Intern", POSTED), ("QA Student", POSTED),
    ]
    # Same window as freehire here, so both sources must apply identical rules.
    config = {**CONFIG, "job_search": {"blacklisted_companies": ["blocked inc"]},
              "watchlist": {"posted_within_days": 14}}
    # By default employer boards keep postings up to 180 days old (internships open early).
    assert abs((TODAY - BoardsSource(CONFIG).cutoff).days - 180) <= 1
    freehire = []
    greenhouse_jobs = []
    for index, (title, date) in enumerate(titles):
        fields = dict(company="Blocked, Inc." if index == 6 else "Another",
                      closed_at=POSTED if index == 5 else None)
        freehire.append(job(str(index), title, posted_at=date, **fields))
        greenhouse_jobs.append(greenhouse(index + 10, title, first_published=date,
                                         company_name=fields["company"], closed_at=fields["closed_at"]))
    with patch("requests.get", return_value=response(data={"data": freehire})):
        [first] = FreehireSource(config).fetch(db)
    assert first["title"] == "Data Science Intern" and first["posted_at_source"] == "freehire_first_seen"
    changed = (TODAY - timedelta(days=1)).isoformat()
    freehire[4]["posted_at"] = changed
    with patch("requests.get", return_value=response(data={"data": freehire})):
        assert FreehireSource(config).fetch(db) == []
    assert db.execute("SELECT posted_at FROM jobs WHERE id=?", (first["id"],)).fetchone()[0] == POSTED
    greenhouse_jobs[4]["first_published"] = changed
    with patch("requests.get", return_value=response(data={"jobs": greenhouse_jobs})):
        source = BoardsSource(config)
        assert source.fetch(db) == []
        assert source.counts["board:greenhouse:another"]["passed_filters"] == 1
    greenhouse_jobs[4]["first_published"] = POSTED
    with patch("requests.get", return_value=response(data={"jobs": greenhouse_jobs})):
        assert BoardsSource(config).fetch(db) == []
    assert db.execute("SELECT posted_at, posted_at_source FROM jobs WHERE id=?", (first["id"],)).fetchone() == (
        changed, "employer")
    print("Shared filters, cross-source dedupe, and date preservation/upgrade passed.")


def check_pauses(db):
    write_watchlist([board("greenhouse", "pause"), board("greenhouse", "another-host-peer"),
                     {**board("lever", "unaffected"), "active": False}])
    captcha = response()
    captcha._content = b"<html>Verify you are human</html>"
    with patch("app.load_config", return_value={}), patch("app._start_scheduler"):
        client = create_app().test_client()
    for blocked in (response(429), captcha):
        with patch("requests.get", return_value=blocked) as get:
            first = BoardsSource(CONFIG)
            assert first.fetch(db) == []
            assert BoardsSource(CONFIG).fetch(db) == []
            get.assert_called_once()
        name = next(source for source, counts in first.counts.items() if counts["status"] == "blocked")
        assert db.execute("SELECT status, http_errors FROM source_runs WHERE source=? ORDER BY id DESC",
                          (name,)).fetchone() == ("blocked", 1)
        host = "ats:greenhouse"
        assert db.execute("SELECT source FROM source_pauses").fetchall() == [(host,)]
        page = client.get("/").get_data(as_text=True)
        assert "Clear pause" in page and host in page
        assert client.post("/sources/clear-pause", data={"source": host}).status_code == 302
        assert not db.execute("SELECT 1 FROM source_pauses WHERE source=?", (host,)).fetchone()
    write_watchlist([board("greenhouse", "blocked-again"), board("lever", "unaffected")])
    with patch("requests.get", side_effect=[response(403), response(data=[])]) as get:
        first = BoardsSource(CONFIG)
        first.fetch(db)
        assert [call.args[0].split("/")[2] for call in get.call_args_list] == [
            "boards-api.greenhouse.io", "api.lever.co"]
        assert first.counts["board:lever:unaffected"]["status"] == "ok"
    assert db.execute("SELECT source FROM source_pauses").fetchall() == [("board:greenhouse:blocked-again",)]
    client.post("/sources/clear-pause", data={"source": "board:greenhouse:blocked-again"})
    with patch("requests.get", return_value=response(429)) as get:
        assert FreehireSource(CONFIG).fetch(db) == []
        assert FreehireSource(CONFIG).fetch(db) == []
        get.assert_called_once()
    assert db.execute("SELECT status FROM source_runs WHERE source='freehire' ORDER BY id DESC").fetchone() == (
        "blocked",)
    client.post("/sources/clear-pause", data={"source": "freehire"})
    print("Board 403, host 429 and verification HTML pauses clear through POST.")


def check_discovery(db):
    urls = {
        "https://boards.greenhouse.io/acme/jobs/12": ("greenhouse", "acme"),
        "https://job-boards.greenhouse.io/acme/jobs/12": ("greenhouse", "acme"),
        "https://job-boards.eu.greenhouse.io/euro/jobs/12": ("greenhouse", "euro"),
        "https://boards.greenhouse.io/embed/job_app?for=embed": ("greenhouse", "embed"),
        "https://company.example/jobs?gh_jid=123&gh_board=other": ("greenhouse", "other"),
        "https://company.example/greenhouse/corp?gh_jid=123": ("greenhouse", "corp"),
        "https://jobs.lever.co/example/id": ("lever", "example"),
        "https://jobs.eu.lever.co/example/id": ("lever_eu", "example"),
        "https://jobs.ashbyhq.com/app/id": ("ashby", "app"),
        "https://embed.ashbyhq.com/embed?org=example": ("ashby", "example"),
        "https://jobs.smartrecruiters.com/BoschGroup/id": ("smartrecruiters", "BoschGroup"),
    }
    assert {url: extract_board(url) for url in urls} == urls
    assert extract_board("https://fake.example/jobs?gh_jid=123") is None
    assert extract_board("https://jobs.lever.co.fake.example/acme/1") is None

    write_watchlist([board("greenhouse", "ACME")])
    candidates = [
        job("discovery-direct", "Product Intern", apply_url="https://jobs.lever.co/prioritized/1"),
        job("discovery-alias", "Other Intern", url="https://jobs.lever.co/PRIORITIZED/2"),
        job("discovery-regular", "Developer", url="https://jobs.lever.co/regular/2"),
    ]
    with patch("requests.get", return_value=response(data={"data": candidates})):
        FreehireSource(CONFIG).fetch(db)
    config = {"discovery": {"max_new_boards": 1, "sources": ["freehire"]}}
    with patch("requests.get", return_value=response(data=[])) as get:
        result = discover_boards(config, db)["discovery:freehire"]
        assert result["inserted"] == result["capped"] == 1
        assert get.call_args.args[0].endswith("/prioritized")
    assert load_watchlist()["boards"][-1]["discovered_via"] == "freehire"
    before = WATCHLIST.read_text()
    with patch("requests.get", return_value=response(403)) as get:
        assert discover_boards(config, db)["discovery:freehire"]["status"] == "blocked"
        assert discover_boards(config, db)["discovery:freehire"]["status"] == "ok"
        assert db.execute("SELECT source FROM source_pauses").fetchall() == [("ats:lever",)]
        get.assert_called_once()
        assert get.call_args.args[0].endswith("/regular")
    assert WATCHLIST.read_text() == before
    with db:
        db.execute("DELETE FROM source_pauses WHERE source='ats:lever'")
    print("Discovery URL shapes, internship priority, case-insensitive dedupe, cap, and pause passed.")


def check_search_and_import(db):
    write_watchlist([])
    db.execute("INSERT INTO jobs (url,title) VALUES (?,?)",
               ("https://jobs.lever.co/db-found/1", "Testing Intern"))
    db.commit()
    def verify_db(url, **kwargs):
        if "lever" in url:
            return response(data=[])
        if "smartrecruiters" in url:
            return response(data={"totalFound": 0})
        return response(data={"jobs": []})

    with patch("requests.get", side_effect=verify_db) as get:
        result = discover_boards({"discovery": {"sources": ["db"], "max_new_boards": 25}}, db)
        assert result["discovery:db"]["inserted"] >= 1
        assert any(call.args[0].endswith("/db-found") for call in get.call_args_list)
    write_watchlist([])
    config = {"discovery": {"sources": [], "brave_api_key": "example",
                            "exa_queries": ["site:jobs.lever.co software intern summer 2027"]}}

    def brave(url, **kwargs):
        if url == "https://api.search.brave.com/res/v1/web/search":
            assert kwargs["headers"]["X-Subscription-Token"] == "example"
            assert kwargs["params"]["q"].startswith("site:")
            return response(data={"web": {"results": [{"url": "https://jobs.lever.co/brave/1"}]}})
        assert url == "https://api.lever.co/v0/postings/brave"
        return response(data=[])

    with patch("requests.get", side_effect=brave):
        assert discover_boards(config, db)["discovery:brave"]["inserted"] == 1
    assert load_watchlist()["boards"][-1]["discovered_via"] == "search:brave"
    assert not db.execute("SELECT 1 FROM jobs WHERE url LIKE '%/found/%' OR url LIKE '%/brave/%'").fetchone()
    print("Database discovery and optional Brave search passed.")


def check_watchlist_entry_points():
    write_watchlist([board("greenhouse", "manual")])
    from app import _start_scheduler
    from web.web_routes import _scrape_worker

    config = {**CONFIG, "freehire": {"enabled": False}}
    with patch("app.load_config", return_value=config), patch("app._start_scheduler"):
        app = create_app()
    with patch("apscheduler.schedulers.background.BackgroundScheduler") as scheduler:
        with patch("app.atexit.register"):
            _start_scheduler(app)
        jobs = {call.kwargs["id"]: call.kwargs for call in scheduler.return_value.add_job.call_args_list
                if "id" in call.kwargs}
    assert jobs["watchlist"]["hours"] == 6 and jobs["watchlist"]["max_instances"] == 1
    assert jobs["board-discovery"]["days"] == 7 and jobs["board-discovery"]["max_instances"] == 1
    client = app.test_client()
    with patch("web.web_routes.threading.Thread") as thread:
        assert client.post("/jobs/scrape").status_code == 302
        thread.return_value.start.assert_called_once()
        args = thread.call_args.kwargs["args"]
    with patch("requests.get", return_value=response(data={"jobs": [
        greenhouse("manual", "Manual Scrape Intern")
    ]})) as get:
        _scrape_worker(*args)
        get.assert_called_once()
    page = client.get("/jobs?source=watchlist").get_data(as_text=True)
    assert "Manual Scrape Intern" in page and "source-badge--watchlist" in page
    print("Watchlist-only manual scrape, source filter, and scheduler registration passed.")



def mcp_event(request_id, result):
    event = response()
    event.headers["Content-Type"] = "text/event-stream"
    event._content = ("event: message\ndata: " +
                      json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) +
                      "\n\n").encode()
    return event


def check_exa(db):
    write_watchlist([])
    queries = ["site:jobs.ashbyhq.com intern", "site:jobs.lever.co co-op"]
    initial = mcp_event(1, {"protocolVersion": "2025-03-26", "capabilities": {}})
    initial.headers["mcp-session-id"] = "test-session"
    results = mcp_event(2, {"content": [{"type": "text", "text":
        "Title: Build Intern\nURL: https://jobs.ashbyhq.com/exa-found/1\n"
        "Published: 2026-12-01\n\nTitle: Other\nURL: https://example.invalid/no-board"}]})
    duplicate = mcp_event(3, {"content": [{"text": "URL: https://jobs.ashbyhq.com/exa-found/2"}]})
    for key in ("test-key", None):
        write_watchlist([])
        config = {"discovery": {"max_new_boards": 1, "exa_queries": queries}}
        if key:
            config["discovery"]["exa_api_key"] = key
        with (patch("requests.post", side_effect=[initial, response(202), results, duplicate]) as post,
              patch("requests.get", return_value=response(data={"jobs": []})) as get):
            run = discover_boards(config, db)["discovery:exa"]
        assert (run["requested"], run["returned"], run["inserted"], run["est_cost"]) == (
            2, 3, 1, 0.008 if key else 0)
        assert db.execute("""
            SELECT requested, returned, inserted, est_cost FROM source_runs
            WHERE source='discovery:exa' ORDER BY id DESC LIMIT 1
        """).fetchone() == (2, 3, 1, 0.008 if key else 0)
        get.assert_called_once()
        assert "/job-board/exa-found" in get.call_args.args[0]
        for index, call in enumerate(post.call_args_list):
            assert call.args == ("https://mcp.exa.ai/mcp",)
            headers = call.kwargs["headers"]
            assert headers["Accept"] == "application/json, text/event-stream"
            assert headers["Content-Type"] == "application/json"
            assert headers["User-Agent"] == "job-bot/0.1"
            assert headers.get("x-api-key") == key
            assert headers.get("mcp-session-id") == ("test-session" if index else None)
        bodies = [call.kwargs["json"] for call in post.call_args_list]
        assert bodies[0]["params"] == {"protocolVersion": "2025-03-26", "capabilities": {},
                                       "clientInfo": {"name": "job-bot", "version": "0.1"}}
        assert [body["method"] for body in bodies] == [
            "initialize", "notifications/initialized", "tools/call", "tools/call"]
        assert bodies[1] == {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert [body["params"] for body in bodies[2:]] == [
            {"name": "web_search_exa", "arguments": {"query": query, "numResults": 10}}
            for query in queries
        ]
    assert not db.execute("SELECT 1 FROM jobs WHERE url LIKE '%/exa-found/%'").fetchone()
    config = {"discovery": {"sources": ["exa"], "exa_queries": queries}}
    with (patch("requests.post", side_effect=[initial, response(202), response(429)]) as post,
          patch("requests.get") as get):
        run = discover_boards(config, db)["discovery:exa"]
        assert run["status"] == "blocked" and run["requested"] == 1 and run["est_cost"] == 0
        assert discover_boards(config, db)["discovery:exa"]["status"] == "paused"
        assert post.call_count == 3
        get.assert_not_called()
    assert db.execute("SELECT source FROM source_pauses").fetchall() == [("discovery:exa",)]
    with db:
        db.execute("DELETE FROM source_pauses WHERE source='discovery:exa'")
    print("Exa default keyless MCP, session/SSE, keyed cost, URL counts, and 429 pause passed.")


def check_rotation_and_import(db):
    write_watchlist([])
    exports = WATCHLIST.with_name("employer-boards.json")
    exports.write_text(json.dumps([
        {"platform": platform, "slug": token} for platform, token in (
            ("Greenhouse", "missing"), ("SmartRecruiters", "empty"),
            ("Lever", "lever-us"), ("LeverEU", "lever-europe"), ("Ashby", "ashby-team"),
            ("Workday", "ignore"), ("GREENHOUSE", "MISSING"),
        )
    ]))
    config = {"discovery": {"sources": ["import"], "max_new_boards": 1, "import_files": [str(exports)]}}
    with patch("requests.get") as get, patch("requests.post") as post:
        imported = discover_boards(config, db)["discovery:import"]
        assert discover_boards(config, db)["discovery:import"]["inserted"] == 0
        get.assert_not_called()
        post.assert_not_called()
    assert imported["inserted"] == 5
    imported = load_watchlist()
    assert [row["ats"] for row in imported["boards"]] == [
        "greenhouse", "smartrecruiters", "lever", "lever_eu", "ashby"]
    assert all(row["active"] and row["last_status"] == "unverified"
               and row["last_fetched_at"] is None and row["discovered_via"] == "import"
               for row in imported["boards"])

    imported["max_boards_per_run"] = 2
    imported["boards"][0]["last_fetched_at"] = "2026-01-01T00:00:00+00:00"
    WATCHLIST.write_text(json.dumps(imported))
    real_replace = os.replace
    replacements = []

    def replace(temp, target):
        assert Path(target) == WATCHLIST and Path(temp).parent == WATCHLIST.parent
        before = json.loads(WATCHLIST.read_text())
        after = json.loads(Path(temp).read_text())
        assert before != after
        replacements.append(after)
        real_replace(temp, target)

    def get(url, *, params, **kwargs):
        if "/missing/" in url:
            return response(404)
        if "smartrecruiters" in url:
            assert params == {"limit": 1, "offset": 0}
            return response(data={"totalFound": 0})
        if "ashby" in url:
            return response(data={"jobs": []})
        return response(data=[])

    expected = [
        ["api.smartrecruiters.com", "api.lever.co"],
        ["api.eu.lever.co", "api.ashbyhq.com"],
        ["boards-api.greenhouse.io", "api.smartrecruiters.com"],
        ["api.lever.co", "api.eu.lever.co"],
    ]
    with (patch("utils.utils_helpers.os.replace", side_effect=replace),
          patch("requests.get", side_effect=get) as mocked):
        for hosts in expected:
            mocked.reset_mock()
            BoardsSource(CONFIG).fetch(db)
            assert [call.args[0].split("/")[2] for call in mocked.call_args_list] == hosts
            assert db.execute("""
                SELECT capped FROM source_runs WHERE source='watchlist' ORDER BY id DESC LIMIT 1
            """).fetchone() == (1,)
    assert len(replacements) == 4 and not WATCHLIST.with_suffix(".json.tmp").exists()
    saved = {row["token"]: row for row in load_watchlist()["boards"]}
    assert not saved["missing"]["active"] and saved["missing"]["last_status"] == "not_found"
    assert saved["empty"]["active"] and saved["empty"]["last_status"] == "empty"
    assert saved["missing"]["last_fetched_at"] and saved["empty"]["last_fetched_at"]
    print("Bulk lazy import, 404 and SmartRecruiters empty board, rotation, cap, and atomic replace passed.")


def check_host_pacing(db):
    from modules.jobs.jobs_health import SourceRun

    with (patch("modules.jobs.jobs_health._LAST_REQUEST", {}),
          patch("modules.jobs.jobs_health.time.monotonic", return_value=100),
          patch("modules.jobs.jobs_health.time.sleep") as sleep,
          patch("requests.get", side_effect=[response(data=[]), response(data=[]), response(data=[])])):
        with SourceRun(db, "pacing-test") as run:
            for host in ("api.lever.co", "api.eu.lever.co", "api.lever.co"):
                run.request(requests.get, f"https://{host}/v0/postings/example")
    assert [call.args[0] for call in sleep.call_args_list] == [0, 0, 1]
    print("ATS requests are spaced per host without delaying the other host.")


def check_live_filter_regressions():
    cases = [
        ("January 2027 Geology Co-op", "", "wrong_term"),
        ("January 2027 Mining Engineering Co-op", "", "wrong_term"),
        ("Software Engineering Intern - Applications, Infotainment & Mobile (May - December 2027)", "", None),
        ("IT Intern (May 2027) (4 - 8 months)", "", None),
        ("Data Engineer Intern (Summer 2027)", "", None),
        ("Software Engineer, Intern (Summer 2027) - TOR", "", None),
        ("Mechanical Engineer Intern - Winter", "", None),
        ("Software Engineer Intern, Fall 2027", "", "wrong_term"),
        ("Co-op (Sept - Dec 2027)", "", "wrong_term"),
        ("Intern (Jan-Apr 2027 or May-Aug 2027)", "", None),
        ("Intern (Jan–Apr 2027)", "", "wrong_term"),
        ("Intern (January - April 2027)", "", "wrong_term"),
        ("Intern (September to December 2027)", "", "wrong_term"),
        ("Intern (Sep.–Dec. 2027)", "", "wrong_term"),
        ("Intern (May–December 2027)", "", None),
        ("Intern (January to May 2027)", "", "wrong_term"),
        ("Intern (May 2027–January 2028)", "", None),
        ("Intern - January", "Apply by March.", None),
        ("Intern", "", None),
        ("Intern (Winter 2027)", "", "wrong_term"),
        ("Intern (Spring 2027)", "", "wrong_term"),
        ("Intern (Summer 2026)", "", "wrong_term"),
        ("Intern (January 2028)", "", "wrong_term"),
        ("Intern (May 2026)", "", "wrong_term"),
        ("Intern", "This 4-month co-op starts in January 2027", "wrong_term"),
        ("Intern", "This 4-month co-op starts in Spring 2027", "wrong_term"),
        ("Intern (Jan 2027)", "The other cohort starts in July 2027.", None),
        ("Intern (Jan 2027 or Jun 2027)", "", None),
        ("Intern (Jan 2027 or August 2027)", "", None),
        ("Intern (Jan 2027 or Summer 2027)", "", None),
    ]
    for title, description, expected in cases:
        actual = _filter_reason(job("term", title), description, TODAY, set())
        assert actual == expected, (title, description, expected, actual)

    senior_titles = [
        "(INTERNAL) VP, Co-op Marketing", "Co-op Marketing Manager", "Student Success Manager",
        *[f"{role}, Intern Programs" for role in (
            "V.P.", "Vice President", "SVP", "EVP", "Chief", "Partner", "Principal",
            "Head", "Head of Research", "Director", "Senior Director", "Managers",
        )],
    ]
    for title in senior_titles:
        assert title_reason(title) == "senior_title" and not is_placement(title), title
    for title in ("Marketing Co-op", "Co-op Student, Marketing", "Internal Audit Intern"):
        assert title_reason(title) is None and is_placement(title), title
    assert title_reason("Internal Audit") == "non_intern"
    print(f"Live filter regressions passed ({len(cases)} term and {len(senior_titles) + 4} title cases).")


def check_sr_detail_limits(db):
    def posting(id, name="Data Intern", country="CA"):
        return {"id": id, "name": name, "location": {"country": country}}

    listings = [
        posting("senior", "Co-op Marketing Manager"), posting("foreign", country="GB"),
        posting("gone"), posting("winter"), posting("summer", "Data Intern (Jan 2027)"),
        posting("over-cap"),
    ]
    sections = {
        "companyDescription": {"text": "<p>Acme &amp; Co.</p>"},
        "jobDescription": {"text": "<p>Build data pipelines.</p>"},
        "qualifications": {"text": "<p>Learn SQL.</p>"},
        "additionalInformation": {"text": "<p>This co-op starts in May 2027.</p>"},
    }
    base = "https://api.smartrecruiters.com/v1/companies/"
    write_watchlist([{**board("smartrecruiters", token), "last_status": "ok"}
                     for token in ("detail-first", "detail-second")])
    calls = []

    def get(url, *, params=None, **kwargs):
        if params is not None:
            assert url == base + "detail-first/postings" or url == base + "detail-second/postings"
            return response(data={"totalFound": len(listings), "content": listings})
        calls.append(url)
        id = url.rsplit("/", 1)[1]
        if id == "gone":
            return response(404)
        if id == "winter":
            return response(data={"jobAd": {"sections": {
                "jobDescription": {"text": "<p>This 4-month co-op starts in January 2027.</p>"},
            }}})
        assert id == "summer", url
        return response(data={"jobAd": {"sections": sections}})

    assert BoardsSource(CONFIG).sr_detail_cap == 50
    source = BoardsSource({**CONFIG, "watchlist": {"sr_detail_cap": 3}})
    with patch("requests.get", side_effect=get):
        saved = source.fetch(db)
    assert calls == [base + f"{token}/postings/{id}" for token in ("detail-first", "detail-second")
                     for id in ("gone", "winter", "summer")]
    assert [job["external_id"] for job in saved] == [
        "smartrecruiters:detail-first:summer", "smartrecruiters:detail-second:summer"]
    assert all(job["description"] == (
        "Acme & Co. Build data pipelines. Learn SQL. This co-op starts in May 2027."
    ) for job in saved)
    assert all(counts["requested"] == 4 and counts["capped"] == 1 and counts["wrong_term"] == 1
               and counts["wrong_location"] == 1 and counts["http_errors"] == 1 and counts["status"] == "ok"
               for counts in source.counts.values())

    write_watchlist([{**board("smartrecruiters", token), "last_status": "ok"}
                     for token in ("detail-block", "detail-paused")])
    with patch("requests.get", side_effect=[
        response(data={"totalFound": 1, "content": [posting("blocked")]}), response(429),
    ]) as get:
        assert source.fetch(db) == []
    assert [call.args[0] for call in get.call_args_list] == [
        base + "detail-block/postings", base + "detail-block/postings/blocked"]
    counts = source.counts["board:smartrecruiters:detail-block"]
    assert counts["status"] == "blocked" and counts["requested"] == 2
    assert source.counts["board:smartrecruiters:detail-paused"]["status"] == "paused"
    assert db.execute("SELECT 1 FROM source_pauses WHERE source='ats:smartrecruiters'").fetchone()
    print("SmartRecruiters detail terms, section HTML, 404, per-board cap, request counts, and pause passed.")


if __name__ == "__main__":
    init_db()
    with (closing(sqlite3.connect(DB)) as conn,
          patch("modules.jobs.jobs_health.time.sleep"),
          patch("modules.jobs.jobs_common.score_job", side_effect=lambda cfg, row, resume, db: row) as score,
          patch("modules.jobs.jobs_freehire.load_resume", return_value={})):
        # Pass a temporary resume path for the board scoring path.
        resume = WATCHLIST.with_name("resume.json")
        resume.write_text("{}")
        CONFIG["resume"] = {"data": str(resume)}
        check_ats(conn)
        assert score.call_count == 6
        check_location_shapes()
        check_locations(conn)
        check_filters_and_dates(conn)
        check_pauses(conn)
        check_discovery(conn)
        check_search_and_import(conn)
        check_watchlist_entry_points()
        check_exa(conn)
        check_rotation_and_import(conn)
        check_host_pacing(conn)
        check_live_filter_regressions()
        check_sr_detail_limits(conn)
    print("Board and discovery offline checks passed.")
