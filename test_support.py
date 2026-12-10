"""Private paths for standalone self-checks and opt-in live smoke tests."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

_TEMP = TemporaryDirectory(prefix="job-bot-test-")
ROOT = Path(__file__).resolve().parent
DB = Path(_TEMP.name) / "job_bot_test.db"
WATCHLIST = Path(_TEMP.name) / "watchlist.json"
os.environ["JOB_BOT_DB"] = str(DB)
os.environ["JOB_BOT_WATCHLIST"] = str(WATCHLIST)
WATCHLIST.write_text('{"enabled": false, "interval_hours": 6, "boards": []}', encoding="utf-8")


def assert_test_db():
    from database.database_db import DB_PATH
    assert Path(DB_PATH).resolve() == DB.resolve()
    assert Path(DB_PATH).resolve() != ROOT / "job_bot.db"


def write_watchlist(boards):
    WATCHLIST.write_text(json.dumps(dict(enabled=True, interval_hours=6, boards=boards)),
                         encoding="utf-8")
