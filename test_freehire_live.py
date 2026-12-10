"""One-query Freehire smoke test with a fresh temporary SQLite database."""

from test_support import assert_test_db

assert_test_db()

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from database import database_db
from modules.jobs.jobs_freehire import DEFAULTS, FreehireSource


def main():
    source = FreehireSource({"freehire": {"queries": DEFAULTS["queries"][:1], "max_pages": 1}})
    with TemporaryDirectory() as temp:
        path = Path(temp) / "freehire_live.db"
        with patch.object(database_db, "DB_PATH", str(path)):
            database_db.init_db()
        with closing(sqlite3.connect(path)) as conn:
            source.fetch(conn)
    print(source.summary())
    return 1 if source.counts["search_errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
