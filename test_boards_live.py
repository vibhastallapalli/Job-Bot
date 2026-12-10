"""Opt-in live smoke test against the seed watchlist, using temporary storage."""

import sqlite3
from contextlib import closing

from test_support import DB, WATCHLIST, assert_test_db

assert_test_db()

from database.database_db import init_db
from modules.jobs.jobs_boards import BoardsSource
from modules.jobs.jobs_discovery import discover_boards
from modules.jobs.jobs_exa import DEFAULT_QUERIES
from modules.jobs.jobs_freehire import DEFAULTS, FreehireSource


def main():
    WATCHLIST.unlink()  # Read the seed example until discovery creates the temporary file.
    resume = WATCHLIST.with_name("resume.json")
    resume.write_text("{}", encoding="utf-8")
    config = {"resume": {"data": str(resume)},
              "freehire": {"queries": DEFAULTS["queries"][:1], "max_pages": 1},
              "discovery": {"max_new_boards": 25, "sources": ["freehire", "db"]}}
    init_db()
    with closing(sqlite3.connect(DB)) as conn:
        boards = BoardsSource(config)
        boards.fetch(conn)
        for source, counts in boards.counts.items():
            print(source, {key: counts.get(key, 0)
                           for key in ("returned", "passed_filters", "inserted", "status")})
        FreehireSource(config).fetch(conn)
        for source, counts in discover_boards(config, conn).items():
            print(source, counts)
        exa = {"discovery": {"sources": ["exa"], "exa_queries": DEFAULT_QUERIES[:2]}}
        for source, counts in discover_boards(exa, conn).items():
            print(source, counts)


if __name__ == "__main__":
    main()
