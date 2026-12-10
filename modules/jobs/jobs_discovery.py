"""Grow the employer watchlist from observed links, search, and imports."""

import json
import threading
from pathlib import Path

import requests

from modules.jobs.jobs_boards import BoardNotFound, board_jobs, board_page
from modules.jobs.jobs_common import is_placement
from modules.jobs.jobs_exa import DEFAULT_QUERIES, search_urls
from modules.jobs.jobs_health import Blocked, SourceRun, now, pause, paused
from modules.jobs.jobs_watchlist import board_key, extract_board, load_watchlist, update_watchlist, valid_board

DEFAULTS = {"enabled": True, "interval_days": 7, "max_new_boards": 25,
            "sources": ["exa", "freehire", "db", "import"], "import_files": [],
            "exa_queries": DEFAULT_QUERIES}
_LOCK = threading.Lock()
_IMPORT_ATS = {"greenhouse": "greenhouse", "lever": "lever", "levereu": "lever_eu",
               "lever_eu": "lever_eu", "ashby": "ashby", "smartrecruiters": "smartrecruiters"}


def _candidates(db, run, source, settings):
    if source == "freehire":
        for url, priority in db.execute("SELECT url, priority FROM freehire_board_urls"):
            yield extract_board(url), priority
    elif source == "db":
        for url, apply_url, title in db.execute("SELECT url, apply_url, title FROM jobs"):
            for link in {url, apply_url} - {None, ""}:
                yield extract_board(link), is_placement(title)
    elif source == "import":
        for path in settings["import_files"]:
            with Path(path).expanduser().open(encoding="utf-8") as file:
                rows = json.load(file)
                if not isinstance(rows, list):
                    raise ValueError(f"{path} must contain a JSON list of boards")
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    platform = row.get("platform")
                    ats = _IMPORT_ATS.get(platform.casefold()) if isinstance(platform, str) else None
                    token = row.get("slug")
                    if valid_board(ats, token):
                        yield (ats, token), 0
    elif source == "exa":
        run.est_cost = 0
        for url in search_urls(run, settings["exa_queries"], settings.get("exa_api_key")):
            yield extract_board(url), is_placement(url)
    else:
        for query in settings["exa_queries"]:
            data = run.request(requests.get, "https://api.search.brave.com/res/v1/web/search",
                               headers={"X-Subscription-Token": settings["brave_api_key"]},
                               params={"q": query, "count": 10})
            for result in (data.get("web") or {}).get("results", []):
                yield extract_board(result.get("url")), is_placement(result.get("title"))


def _verify_board(db, run, ats, token, source):
    if paused(db, f"ats:{ats}") or paused(db, f"board:{ats}:{token}"):
        return False
    try:
        payload = board_page(run, ats, token, limit=1, count_request=source != "exa")
        if ats == "smartrecruiters":
            return "ok" if payload["totalFound"] > 0 else "unverified"
        board_jobs(ats, payload)
        return "ok"
    except BoardNotFound:
        return False
    except (requests.RequestException, ValueError, KeyError, TypeError) as error:
        run.status, run.note = "error", str(error)
        return False


def _save_boards(boards, known):
    if not boards:
        return 0

    def append(watchlist):
        watchlist["boards"].extend(boards)
        return True

    update_watchlist(append)
    known.update(board_key(board["ats"], board["token"]) for board in boards)
    return len(boards)


def discover_boards(config, db):
    settings = {**DEFAULTS, **config.get("discovery", {})}
    remaining = settings["max_new_boards"]
    if not settings["enabled"] or not _LOCK.acquire(blocking=False):
        return {}
    try:
        known = {board_key(row["ats"], row["token"]) for row in load_watchlist()["boards"]}
        tried, counts = set(), {}
        sources = list(dict.fromkeys(settings["sources"]))
        if settings.get("brave_api_key") and "brave" not in sources:
            sources.append("brave")
        for source in sources:
            if source == "import":
                if not settings["import_files"]:
                    continue
            elif remaining <= 0 or (source == "brave" and not settings.get("brave_api_key")):
                continue
            elif source not in ("exa", "freehire", "db", "brave"):
                continue

            label = f"discovery:{source}"
            if paused(db, label):
                counts[label] = {"status": "paused"}
                continue
            boards = []
            with SourceRun(db, label) as run:
                try:
                    candidates, collect_error = {}, None
                    try:
                        for board, priority in _candidates(db, run, source, settings):
                            if board:
                                identity = board_key(*board)
                                if identity not in candidates or priority > candidates[identity][1]:
                                    candidates[identity] = (board, priority)
                                if source != "exa":
                                    run.counts["returned"] = len(candidates)
                    except (Blocked, requests.RequestException, ValueError, KeyError, TypeError, OSError) as error:
                        # One failed search must not discard boards already found; report it after verifying them.
                        collect_error = error
                    for (ats, token), _ in sorted(candidates.values(), key=lambda entry: -entry[1]):
                        identity = board_key(ats, token)
                        if identity in known or (source != "import" and identity in tried):
                            continue
                        tried.add(identity)
                        try:
                            status = "unverified" if source == "import" else _verify_board(db, run, ats, token, source)
                        except Blocked as error:
                            if collect_error is None:
                                raise
                            with db:
                                pause(db, error.source or label, str(error))
                            break
                        if not status:
                            continue
                        via = f"search:{source}" if source in ("exa", "brave") else source
                        boards.append(dict(ats=ats, token=token, name=token, discovered_via=via,
                                           added_at=now(), active=True, last_fetched_at=None,
                                           last_status=status))
                        if source != "import":
                            remaining -= 1
                            if remaining == 0:
                                run.counts["capped"] = 1
                                break
                    if collect_error:
                        raise collect_error
                finally:
                    run.counts["inserted"] = _save_boards(boards, known)
            counts[label] = {**run.counts, "status": run.status}
            if run.est_cost is not None:
                counts[label]["est_cost"] = run.est_cost
        return counts
    finally:
        _LOCK.release()
