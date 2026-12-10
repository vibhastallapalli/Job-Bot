"""Fetch internships directly from employer ATS APIs."""

import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import requests

from modules.jobs.jobs_common import (
    _filter_reason, _normalize, description_text, insert_jobs, location_reason, score_jobs, title_reason,
)
from modules.jobs.jobs_freehire import DEFAULTS
from modules.jobs.jobs_health import SourceRun, now, pause, paused
from modules.jobs.jobs_watchlist import board_key, load_watchlist, update_watchlist, valid_board

_LOCK = threading.Lock()
SR_HOST = "api.smartrecruiters.com"


class BoardNotFound(Exception):
    pass


def board_page(run, ats, token, *, limit=100, offset=0, query=None, count_request=True):
    if ats == "greenhouse":
        url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
        params = {"content": "true"}
    elif ats in ("lever", "lever_eu"):
        region = "eu." if ats == "lever_eu" else ""
        url = f"https://api.{region}lever.co/v0/postings/{token}"
        params = {"mode": "json"}
    elif ats == "ashby":
        url = f"https://api.ashbyhq.com/posting-api/job-board/{token}"
        params = {"includeCompensation": "true"}
    else:
        url = f"https://{SR_HOST}/v1/companies/{token}/postings"
        params = {"limit": limit, "offset": offset}
        if query:
            params["q"] = query
    try:
        return run.request(requests.get, url, params=params, block_source=f"ats:{ats}",
                           auth_block_source=run.source if run.source.startswith("board:") else None,
                           count_request=count_request)
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code == 404:
            raise BoardNotFound(f"{ats} board {token} returned HTTP 404") from error
        raise


def board_jobs(ats, payload):
    jobs = payload if ats in ("lever", "lever_eu") else payload["jobs"]
    if not isinstance(jobs, list):
        raise ValueError("Expected a list of ATS postings")
    return jobs


def _location_entry(entry):
    if isinstance(entry, str):
        return entry, ""
    if not isinstance(entry, dict):
        return "", ""
    address = entry.get("address")
    postal = address.get("postalAddress") if isinstance(address, dict) else None
    postal = postal if isinstance(postal, dict) else {}
    country = (postal.get("addressCountry") or entry.get("addressCountry")
               or entry.get("country") or entry.get("countryCode") or "")
    label = (entry.get("location") or entry.get("name") or entry.get("city")
             or entry.get("region") or postal.get("addressLocality") or postal.get("addressRegion") or "")
    return label, country


def _board_locations(ats, raw):
    location = raw.get("location")
    if ats == "greenhouse":
        return [_location_entry(entry) for entry in [location, *(raw.get("offices") or [])]]
    if ats in ("lever", "lever_eu"):
        categories = raw.get("categories") or {}
        primary = {"location": categories.get("location"), "country": raw.get("country")}
        return [_location_entry(entry) for entry in [primary, *(categories.get("allLocations") or [])]]
    if ats == "ashby":
        return [_location_entry(entry) for entry in [raw, *(raw.get("secondaryLocations") or [])]]
    return [_location_entry(location)]


def _safe_url(url, domain, fallback):
    """Remote APIs are untrusted: only https links on the ATS's own domain are stored."""
    if not isinstance(url, str) or "\\" in url:
        return fallback
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        # Reading the port also rejects malformed authorities accepted by urlsplit.
        parts.port
    except ValueError:
        return fallback
    if parts.scheme == "https" and (host == domain or host.endswith("." + domain)):
        return url
    return fallback


def parse_job(board, raw):
    ats, token = board["ats"], board["token"]
    job_id = raw.get("id")
    if not job_id:
        return None
    company = board.get("name") or token
    title = raw.get("title")
    location = raw.get("location")
    description = raw.get("descriptionPlain") or ""
    posted = None
    if ats == "greenhouse":
        url = raw.get("absolute_url") or ""
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not (
            parts.hostname == "greenhouse.io" or (parts.hostname or "").endswith(".greenhouse.io")
        ):
            url = f"https://job-boards.greenhouse.io/{token}/jobs/{job_id}"
        company = raw.get("company_name") or company
        location = (location or {}).get("name")
        description = description_text(raw.get("content"), escaped=True)
        posted = raw.get("first_published")
    elif ats in ("lever", "lever_eu"):
        title = raw.get("text")
        region = "eu." if ats == "lever_eu" else ""
        url = _safe_url(raw.get("hostedUrl"), "lever.co", f"https://jobs.{region}lever.co/{token}/{job_id}")
        location = (raw.get("categories") or {}).get("location")
        created = raw.get("createdAt")
        if created is not None:
            try:
                posted = datetime.fromtimestamp(created / 1000, timezone.utc).isoformat()
            except (TypeError, OverflowError, ValueError, OSError):
                posted = "invalid"
    elif ats == "ashby":
        url = _safe_url(raw.get("jobUrl"), "ashbyhq.com", f"https://jobs.ashbyhq.com/{token}/{job_id}")
        posted = raw.get("publishedAt")
    else:
        title = raw.get("name")
        url = f"https://jobs.smartrecruiters.com/{token}/{job_id}"
        company = (raw.get("company") or {}).get("name") or company
        location = ", ".join(location[key] for key in ("city", "region", "country")
                             if location and location.get(key))
        sections = (raw.get("jobAd") or {}).get("sections") or {}
        description = description_text(" ".join(
            (sections.get(key) or {}).get("text") or ""
            for key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation")
        ))
        posted = raw.get("releasedDate")
    return dict(external_id=f"{ats}:{token}:{job_id}", title=title, company=company,
                location=location or "", description=description, url=url, apply_url=url,
                closed_at=raw.get("closed_at") or (ats == "ashby" and raw.get("isListed") is False),
                source="watchlist", status="discovered", posted_at=posted,
                posted_at_source="employer" if posted else "unknown")


class BoardsSource:
    def __init__(self, config):
        self.config = config
        self.counts = {}
        settings = {**DEFAULTS, **config.get("freehire", {})}
        # Employer dates are real posting dates, and Summer internships open months early,
        # so freehire's 14-day freshness window would drop nearly every open posting.
        days = config.get("watchlist", {}).get("posted_within_days", 180)
        self.cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        self.countries = config.get("watchlist", {}).get("countries", ["CA", "US"])
        self.sr_detail_cap = config.get("watchlist", {}).get("sr_detail_cap", 50)
        self.max_pages = settings["max_pages"]
        self.blacklist = {_normalize(name) for name in
                          config.get("job_search", {}).get("blacklisted_companies", [])}

    def fetch(self, db):
        self.counts.clear()
        if not _LOCK.acquire(blocking=False):
            return []
        try:
            watchlist = load_watchlist()
            if not watchlist["enabled"]:
                return []
            inserted, updates, seen = [], {}, set()
            auth_blocks = Counter()
            limit = watchlist.get("max_boards_per_run", 120)
            ordered = sorted(watchlist["boards"], key=lambda board: board.get("last_fetched_at") or "")
            def persist_updates():
                if not updates:
                    return

                def persist(current):
                    for board in current["boards"]:
                        identity = board_key(board["ats"], board["token"])
                        board.update(updates.get(identity, {}))
                    return True

                update_watchlist(persist)

            with SourceRun(db, "watchlist") as summary:
                try:
                    for board in ordered:
                        ats, token = board["ats"], board["token"]
                        if not valid_board(ats, token) or board_key(ats, token) in seen:
                            continue
                        identity = board_key(ats, token)
                        seen.add(identity)
                        source = f"board:{ats}:{token}"
                        if not board.get("active", True):
                            self.counts[source] = {"status": "inactive"}
                            continue
                        if paused(db, f"ats:{ats}") or paused(db, source):
                            self.counts[source] = {"status": "paused"}
                            continue
                        if len(updates) >= limit:
                            summary.counts["capped"] = 1
                            break
                        saved, run, status = self._fetch_board(db, board, source)
                        self.counts[source] = {**run.counts, "status": status}
                        updates[identity] = {"last_fetched_at": now(), "last_status": status}
                        if run.block and run.block.status in (401, 403):
                            auth_blocks[ats] += 1
                            if auth_blocks[ats] == 2:
                                with db:
                                    pause(db, f"ats:{ats}", "Two boards returned HTTP 401 or 403 in one run")
                        if status == "not_found":
                            updates[identity]["active"] = False
                        inserted.extend(saved)
                        for field in ("requested", "returned", "inserted", "http_errors"):
                            summary.counts[field] += run.counts[field]
                finally:
                    # Progress must survive an aborted run, or the same boards are retried first forever.
                    persist_updates()
            return score_jobs(self.config, inserted, db)
        finally:
            _LOCK.release()

    def _fetch_board(self, db, board, source):
        candidates, not_found = [], False
        with SourceRun(db, source) as run:
            try:
                for raw in self._postings(run, board):
                    # One oddly shaped posting must not abort the board or the run.
                    try:
                        job = parse_job(board, raw)
                        reason = "missing_fields" if not job else _filter_reason(
                            job, job["description"], self.cutoff, self.blacklist)
                        if not reason:
                            reason = location_reason(_board_locations(board["ats"], raw), self.countries)
                    except (AttributeError, TypeError, KeyError, ValueError):
                        reason = "parse_error"
                    if reason:
                        run.counts[reason] += 1
                        continue
                    run.counts["passed_filters"] += 1
                    candidates.append((job, job["url"]))
            except BoardNotFound as error:
                not_found = True
                run.note = str(error)
            except (AttributeError, TypeError) as error:
                # A malformed payload must not abort the run before the board is marked fetched.
                run.status, run.note = "error", f"Malformed ATS payload: {error}"
            finally:
                saved = insert_jobs(db, candidates, run.counts)
                run.counts["inserted"] = len(saved)
        status = "not_found" if not_found else run.status
        if status == "ok" and board["ats"] == "smartrecruiters" and not run.counts["returned"]:
            status = "empty"
        return saved, run, status

    def _postings(self, run, board):
        ats, token = board["ats"], board["token"]
        if ats != "smartrecruiters":
            jobs = board_jobs(ats, board_page(run, ats, token))
            run.counts["returned"] += len(jobs)
            yield from jobs
            return

        if board.get("last_status") != "ok" and board_page(run, ats, token, limit=1)["totalFound"] == 0:
            return

        seen = set()
        detail_requests = 0
        for term in ("intern", "co-op", "student"):
            offset = 0
            for _ in range(self.max_pages):
                page = board_page(run, ats, token, offset=offset, query=term)
                jobs = page["content"]
                run.counts["returned"] += len(jobs)
                for raw in jobs:
                    job_id = raw.get("id")
                    if not job_id or job_id in seen or title_reason(raw.get("name")):
                        continue
                    seen.add(job_id)
                    reason = location_reason(_board_locations(ats, raw), self.countries)
                    if reason:
                        run.counts[reason] += 1
                        continue
                    if detail_requests >= self.sr_detail_cap:
                        run.counts["capped"] = 1
                        return
                    detail_requests += 1
                    ref = f"https://{SR_HOST}/v1/companies/{token}/postings/{quote(str(job_id), safe='')}"
                    try:
                        detail = run.request(requests.get, ref, block_source=f"ats:{ats}",
                                             auth_block_source=run.source)
                    except requests.HTTPError as error:
                        if error.response is not None and error.response.status_code == 404:
                            continue
                        raise
                    location = {**(raw.get("location") or {}), **(detail.get("location") or {})}
                    yield {**raw, **detail, "id": job_id, "location": location}
                offset += len(jobs)
                if not jobs or offset >= page["totalFound"]:
                    break
            else:
                if self.max_pages > 0:
                    run.counts["capped"] = 1
