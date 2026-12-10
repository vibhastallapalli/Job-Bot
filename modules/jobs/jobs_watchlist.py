"""Employer watchlist storage and board identity."""

import json
import logging
import os
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from utils.utils_helpers import save_config

_LOCK = threading.Lock()
_LOG = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
ATS = {"greenhouse", "lever", "lever_eu", "ashby", "smartrecruiters"}


def watchlist_path():
    return Path(os.environ.get("JOB_BOT_WATCHLIST", ROOT / "watchlist.json"))


def load_watchlist():
    try:
        with watchlist_path().open(encoding="utf-8") as file:
            watchlist = json.load(file)
    except FileNotFoundError:
        with (ROOT / "watchlist.example.json").open(encoding="utf-8") as file:
            watchlist = json.load(file)
    watchlist.setdefault("enabled", True)
    watchlist.setdefault("interval_hours", 6)
    watchlist.setdefault("max_boards_per_run", 120)
    boards = []
    for board in watchlist.get("boards", []):
        if not isinstance(board, dict) or not board.get("ats") or not board.get("token"):
            _LOG.warning("Skipping watchlist board missing ats or token")
            continue
        board.setdefault("name", board["token"])
        board.setdefault("active", True)
        board.setdefault("last_fetched_at", None)
        board.setdefault("last_status", "unverified")
        boards.append(board)
    watchlist["boards"] = boards
    return watchlist


def update_watchlist(update):
    with _LOCK:
        watchlist = load_watchlist()
        if update(watchlist):
            save_config(watchlist, str(watchlist_path()))


def board_key(ats, token):
    return ats, token.casefold()


def valid_board(ats, token):
    # Real Ashby/Lever tokens include dots and encoded spaces ("rivianvw.tech", "forward%20financing").
    if not (ats in ATS and isinstance(token, str) and ".." not in token
            and re.fullmatch(r"(?:[\w-]|%[0-9A-Fa-f]{2})(?:[\w.-]|%[0-9A-Fa-f]{2})*", token, re.ASCII)):
        return False
    # Decoded form must not be a dot segment or smuggle path/query delimiters.
    decoded = unquote(token)
    return not (set(decoded) & set("/\\?#%") or decoded.startswith(".") or ".." in decoded)


def extract_board(url):
    try:
        parts = urlsplit(url or "")
        host = parts.hostname or ""
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    path = parts.path.strip("/").split("/")
    query = parse_qs(parts.query)

    def param(*names):
        return next((query[name][0] for name in names if name in query), None)

    ats, token = {
        "boards.greenhouse.io": ("greenhouse", path[0]),
        "job-boards.greenhouse.io": ("greenhouse", path[0]),
        "job-boards.eu.greenhouse.io": ("greenhouse", path[0]),
        "jobs.lever.co": ("lever", path[0]),
        "jobs.eu.lever.co": ("lever_eu", path[0]),
        "jobs.ashbyhq.com": ("ashby", path[0]),
        "jobs.smartrecruiters.com": ("smartrecruiters", path[0]),
    }.get(host, (None, None))
    if ats == "greenhouse" and path[0] == "embed":
        token = param("for", "board_token", "gh_board")
    elif host.endswith(".ashbyhq.com") and (
        "embed" in path or "embed" in query or param("org", "organizationSlug", "organization", "jobBoardName")
    ):
        ats = "ashby"
        token = param("org", "organizationSlug", "organization", "jobBoardName")
        if not token and "embed" in path:
            index = path.index("embed")
            token = path[index - 1] if index else (path[1] if len(path) > 1 else None)
    elif "gh_jid" in query and not ats:
        ats = "greenhouse"
        token = param("gh_src_board", "gh_board", "gh_board_token", "gh_token", "board", "board_token", "for")
        if not token and "greenhouse" in path:
            index = path.index("greenhouse")
            token = (path + [None])[index + 1]
    if valid_board(ats, token):
        return ats, token
