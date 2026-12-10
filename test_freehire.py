"""Offline Freehire self-checks. Run: python test_freehire.py."""

from test_support import assert_test_db

assert_test_db()

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from requests import Request, Response

from database import database_db
from modules.jobs.jobs_freehire import DEFAULTS, FreehireSource, _filter_reason
from modules.jobs.jobs_scraper import JobScraper


def response(status=200, data=None, location=None):
    result = Response()
    result.status_code = status
    result._content = json.dumps(data).encode() if data is not None else b""
    result._content_consumed = True
    if location:
        result.headers["Location"] = location
    return result


def job(slug, title, **changes):
    return {
        "public_slug": slug, "external_id": "upstream:" + slug,
        "title": title, "company": "Acme", "location": "Toronto",
        "description": "", "posted_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "apply_url": f"https://freehire.me/api/v1/go/{slug}?src=web",
        "source_type": "aggregator", "source": "jobbankca", "enrichment": {},
        **changes,
    }


def check_terms():
    cutoff = datetime.now(timezone.utc) - timedelta(days=14)
    cases = [
        # Pair each summer spelling with a wrong term so it must actually match.
        ("Fall 2026", term, None) for term in (
            "2027 Summer", "Summer 2027", "Summer-2027", "May-Aug 2027", "May – August 2027",
            "Spring/Summer 2027", "Summer/Fall 2027", "Summer '27", "Summer 27", "S27",
        )
    ] + [
        ("Fall 2026", "Applicants may start in 2027", "wrong_term"),
        ("Fall 2026", "you may graduate 2027", "wrong_term"),
        ("Fall 2026", "As you may, 2027 graduates can apply.", "wrong_term"),
        ("Fall 2026", "", "wrong_term"),
        ("2026 Fall", "", "wrong_term"),
        ("Winter 2027", "", "wrong_term"),
        ("Fall 2027", "", "wrong_term"),
        ("Winter ’27", "", "wrong_term"),
        ("", "Fall 2026: Join our engineering team.", "wrong_term"),
        ("", "Our Summer 2026 cohort was great", None),
        ("", "Summer 2026 cohort alumni are welcome to apply", None),
        ("", "© 2026", None),
        ("", "Updated Fall 2026", None),
        ("", "Applicants may start in 2027", None),
        ("", "you may graduate 2027", None),
    ]
    for title, description, expected in cases:
        result = _filter_reason(job("term", f"Software Intern {title}"), description, cutoff, set())
        assert result == expected, (title, description, expected, result)
    print(f"Freehire term cases passed ({len(cases)}).")


def check_fetch(conn):
    ats = {"source_type": "ats", "source": "greenhouse"}
    employer_url = "https://job-boards.greenhouse.io/acme/jobs/1?keep=a%20b"
    old = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
    first_page = [
        job("senior", "Senior Engineer Intern", **ats),
        job("old", "Software Intern", posted_at=old, **ats),
        job("closed", "Software Intern", closed_at=old, **ats),
        job("fall", "Software Intern", description="<p>Fall 2026</p>", **ats),
        job("regular", "Software Engineer I", enrichment={"employment_type": "full_time"}, **ats),
        job("blacklist", "Software Intern", company="Blocked, Inc.", **ats),
        job("slug", "Another Student", **ats),
        job("pair", "Data-InTern", company="A.C.M.E.", **ats),
        job("url", "Platform Intern", **ats),
        job("summer", "Summer 2027 Software Intern",
            description="<p>Fall 2026</p><p>C++ &amp; Python</p>", **ats),
        job("unknown", "Research Co-op"),
    ]
    first_page += [job("filler", "Staff Software Engineer")] * (100 - len(first_page))
    second_page = [
        job("may", "ML Student", description="<p>Winter 2027 or May 2027</p>"),
        job("entry", "Analytics Placement", enrichment={"employment_type": "internship", "seniority": "entry"}),
        job("head-fail", "Quant Intern", **ats),
        job("summer", "Another Summer 2027 Intern", **ats),
    ]
    conn.executemany(
        "INSERT INTO jobs (url,apply_url,title,company,source,external_id) VALUES (?,?,?,?,?,?)",
        [("https://example.org/a", None, "Existing", "Other", "linkedin", "slug"),
         ("https://example.org/b", employer_url, "Data Intern", "Acme", "extension", None)],
    )
    conn.commit()

    config = {"freehire": {"queries": DEFAULTS["queries"][:1]},
              "job_search": {"blacklisted_companies": ["blocked inc"]}}
    source = FreehireSource(config)
    with (
        patch("modules.jobs.jobs_freehire.requests.get", side_effect=[
            response(data={"data": first_page, "meta": {
                "total": 104, "limit": 100, "offset": 0, "ignored_params": [{"param": "page"}]}}),
            response(data={"data": second_page, "meta": {"total": 104, "limit": 100, "offset": 100}}),
        ]) as get,
        patch("modules.jobs.jobs_freehire.requests.head", side_effect=[
            response(302, location=employer_url),
            response(302, location="https://jobs.lever.co/acme/2?utm_source=freehire.me&keep=yes&utm_medium=web"),
            response(404),
        ]) as head,
        patch("modules.jobs.jobs_health.time.sleep") as sleep,
        patch("modules.jobs.jobs_health.time.monotonic", return_value=0),
        patch("modules.jobs.jobs_freehire.load_resume", return_value={"skills": {"Tools": "C++, Python"}}),
    ):
        inserted = source.fetch(conn)

    assert [call.kwargs["params"]["offset"] for call in get.call_args_list] == [0, 100]
    for call in get.call_args_list:
        request = Request("GET", *call.args, params=call.kwargs["params"]).prepare()
        params = parse_qs(urlsplit(request.url).query)
        assert params["countries"] == ["CA", "US"] and "page" not in params
        assert params["limit"] == ["100"] and params["employment_type"] == ["internship"]
        assert call.args[0] == "https://freehire.me/api/v1/jobs/search"
    assert [call.args[0].split("/")[-1] for call in head.call_args_list] == [
        "url?src=web", "summer?src=web", "head-fail?src=web"]
    for call in get.call_args_list + head.call_args_list:
        assert call.kwargs["headers"] == {"User-Agent": "job-bot/0.1"}
        assert call.kwargs["timeout"] == 20 and call.kwargs["allow_redirects"] is False
    assert all(call.args[0] >= 1 for call in sleep.call_args_list[1:])
    assert [row["external_id"] for row in inserted] == ["summer", "unknown", "may", "head-fail"]
    assert inserted[0]["description"] == "Fall 2026 C++ & Python"
    assert inserted[0]["url"] == inserted[0]["apply_url"] == "https://jobs.lever.co/acme/2?keep=yes"
    assert inserted[-1]["apply_url"] == "https://freehire.me/api/v1/go/head-fail?src=web"
    assert conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE source='freehire' AND status='discovered'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE source='freehire' AND status='low_fit' AND fit_score IS NULL"
    ).fetchone()[0] == 3
    assert inserted[0]["fit_score"] == inserted[0]["kw_score"] >= 20
    assert source.filtered == {
        "senior_title": 90, "old_posting": 1, "closed": 1, "wrong_term": 1,
        "non_intern": 2, "blacklisted": 1,
    }
    assert [source.counts[key] for key in ("fetched", "passed_filters", "duplicates", "inserted", "ats_urls")] == [
        104, 8, 4, 4, 1]
    assert conn.execute(
        "SELECT requested, returned, inserted, status FROM source_runs WHERE source='freehire'"
    ).fetchone() == (5, 104, 4, "ok")
    print(source.summary())


def check_migration(path):
    with patch.object(database_db, "DB_PATH", str(path)), closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE jobs (id INTEGER PRIMARY KEY);
            INSERT INTO jobs (id) VALUES (1);
            CREATE TABLE daily_stats (attempts INTEGER);
        """)
        for _ in range(2):
            database_db.migrate_db()
        assert conn.execute("SELECT source, external_id, apply_url FROM jobs").fetchone() == (
            "linkedin", None, None)


def check_routes(conn, config):
    from app import create_app

    with patch("app.load_config", return_value=config), patch("app._start_scheduler"):
        client = create_app().test_client()
    with patch("web.web_routes.threading.Thread") as thread:
        assert client.post("/jobs/scrape").status_code == 302
        assert thread.call_args.kwargs["args"] == (config, False)
        thread.return_value.start.assert_called_once()
    page = client.get("/jobs?source=freehire").get_data(as_text=True)
    assert "source-badge--freehire" in page and "Data Intern" not in page
    sorted_page = client.get("/jobs?source=freehire&sort=fit").get_data(as_text=True)
    assert sorted_page.index("Summer 2027 Software Intern") < sorted_page.index("Research Co-op")
    assert "Matched python" in sorted_page
    detail = client.get("/jobs/3").get_data(as_text=True)
    assert "Matched python" in detail and "Fit " in detail
    dashboard = client.get("/").get_data(as_text=True)
    assert "LLM usage today" in dashboard and "This month" in dashboard
    csv = client.get("/jobs/export?source=freehire").get_data(as_text=True)
    assert "Research Co-op" in csv and "Data Intern" not in csv
    assert client.post("/jobs/queue", data={"all": "1", "source": "freehire"}).status_code == 302
    assert conn.execute("SELECT source FROM jobs WHERE status='queued'").fetchall() == [("freehire",)]


def main():
    check_terms()
    with TemporaryDirectory() as temp:
        check_migration(Path(temp) / "legacy.db")
        path = Path(temp) / "freehire.db"
        with patch.object(database_db, "DB_PATH", str(path)), closing(sqlite3.connect(path)) as conn:
            database_db.init_db()
            database_db.migrate_db()
            check_fetch(conn)

            config = {"job_search": {"sources": ["linkedin"]}, "linkedin": {"automation_enabled": False}}
            with patch.object(JobScraper, "_fetch_linkedin") as linkedin, patch.object(
                JobScraper, "_fetch_freehire", return_value=[]
            ) as freehire:
                JobScraper(config, conn).fetch_all()
                linkedin.assert_not_called()
                freehire.assert_called_once()
            check_routes(conn, config)
    print("Freehire offline checks passed.")


if __name__ == "__main__":
    main()
