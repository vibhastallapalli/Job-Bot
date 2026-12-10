"""Freehire search and discovery."""

import logging
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin, urlsplit

import requests

from modules.jobs.jobs_common import (
    JobKeys, _filter_reason, _normalize, _strip_tracking, description_text,
    insert_jobs, is_placement, score_jobs,
)
from modules.jobs.jobs_health import SourceRun, paused
from modules.jobs.jobs_watchlist import extract_board
from modules.resume.resume_compiler import load_resume

logger = logging.getLogger(__name__)

BASE_URL = "https://freehire.me"
DEFAULTS = {
    "enabled": True,
    "queries": [
        "title:software OR title:developer OR title:SWE OR title:engineer",
        "title:data OR title:analyst",
        'title:"machine learning" OR title:ML OR title:AI',
        "title:quant OR title:fintech OR title:trading",
    ],
    "countries": ["CA", "US"],
    "employment_type": ["internship"],
    "posted_within_days": 14,
    "max_pages": 5,
    "interval_hours": 6,
}
_LOCK = threading.Lock()


def _resolve(run, job, go_url):
    if job.get("source_type") == "ats":
        try:
            response = run.request(requests.head, go_url, expect_json=False, retries=2)
            location = response.headers.get("Location")
            if response.is_redirect and location:
                url = urljoin(go_url, location)
                parts = urlsplit(url)
                if parts.scheme in {"http", "https"} and parts.hostname and parts.hostname != "freehire.me":
                    return _strip_tracking(url)
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Freehire redirect failed for %s: %s", go_url, exc)
    return go_url


class FreehireSource:
    def __init__(self, config):
        self.config = config
        self.settings = {**DEFAULTS, **config.get("freehire", {})}
        self.blacklist = {_normalize(name) for name in
                          config.get("job_search", {}).get("blacklisted_companies", [])}
        self.counts = Counter()
        self.filtered = Counter()

    def fetch(self, db):
        self.counts.clear()
        self.filtered.clear()
        if not self.settings["enabled"] or not _LOCK.acquire(blocking=False):
            return []
        try:
            if paused(db, "freehire"):
                return []
            candidates, board_urls = [], {}
            with SourceRun(db, "freehire") as run:
                try:
                    self._collect(db, run, candidates, board_urls)
                finally:
                    inserted = insert_jobs(db, candidates, self.counts)
                    run.counts["inserted"] = len(inserted)
                    with db:
                        db.executemany("""
                            INSERT INTO freehire_board_urls VALUES (?, ?)
                            ON CONFLICT(url) DO UPDATE SET priority=MAX(priority, excluded.priority)
                        """, board_urls.items())
            with db:
                self.counts["inserted"] = len(inserted)
                for listing in inserted:
                    host = urlsplit(listing["url"]).hostname or ""
                    if ("." + host).endswith((".greenhouse.io", ".lever.co", ".ashbyhq.com")):
                        self.counts["ats_urls"] += 1
                level = "INFO" if run.status == "ok" else "WARNING"
                db.execute("INSERT INTO logs (level, module, message) VALUES (?, 'scraper', ?)",
                           (level, self.summary()))
            return score_jobs(self.config, inserted, db, resume_loader=load_resume)
        finally:
            _LOCK.release()

    def _collect(self, db, run, candidates, board_urls):
        days = self.settings["posted_within_days"]
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        keys = JobKeys(db)

        def remember_url(url, title):
            if isinstance(url, str) and extract_board(url):
                board_urls[url] = max(board_urls.get(url, 0), int(is_placement(title)))

        for query in self.settings["queries"]:
            for page in range(self.settings["max_pages"]):
                params = {"q": query, "limit": 100, "offset": page * 100,
                          "posted_within_days": days, "countries": self.settings["countries"],
                          "employment_type": self.settings["employment_type"]}
                try:
                    payload = run.request(requests.get, BASE_URL + "/api/v1/jobs/search",
                                          params=params, retries=2)
                    jobs = payload["data"]
                except (requests.RequestException, ValueError, KeyError) as exc:
                    logger.warning("Freehire search failed at offset %s for %r: %s", page * 100, query, exc)
                    self.counts["search_errors"] += 1
                    if not run.note:
                        run.note = str(exc)
                    run.status = "error"
                    break
                ignored = (payload.get("meta") or {}).get("ignored_params")
                if ignored:
                    logger.warning("Freehire ignored search parameters: %s", ignored)
                self.counts["fetched"] += len(jobs)
                run.counts["returned"] += len(jobs)
                for job in jobs:
                    remember_url(job.get("url"), job.get("title"))
                    remember_url(job.get("apply_url"), job.get("title"))
                for job in jobs:
                    description = description_text(job.get("description"))
                    reason = _filter_reason(job, description, cutoff, self.blacklist)
                    if reason:
                        self.filtered[reason] += 1
                        continue
                    self.counts["passed_filters"] += 1
                    slug = job["public_slug"]
                    go_base = BASE_URL + "/api/v1/go/" + quote(slug, safe="")
                    go_url = job.get("apply_url") or ""
                    if go_url.split("?", 1)[0] != go_base:
                        go_url = go_base + "?src=web"
                    listing = dict(title=job["title"], company=job.get("company") or "",
                                   location=job.get("location") or "", source="freehire",
                                   status="discovered", description=description,
                                   url=go_url, apply_url=go_url, external_id=slug, skills=job.get("skills"),
                                   posted_at=job.get("posted_at") or None,
                                   posted_at_source="freehire_first_seen" if job.get("posted_at") else "unknown")
                    if keys.find(listing, go_url) is not None:
                        self.counts["duplicates"] += 1
                        continue
                    url = _resolve(run, job, go_url)
                    remember_url(url, job["title"])
                    listing.update(url=url, apply_url=url)
                    duplicate = keys.find(listing, go_url)
                    if duplicate is not None:
                        self.counts["duplicates"] += 1
                        keys.external[slug] = duplicate
                        continue
                    keys.add(listing, -1)
                    candidates.append((listing, go_url))
                total = (payload.get("meta") or {}).get("total")
                if len(jobs) < 100 or (isinstance(total, int) and params["offset"] + len(jobs) >= total):
                    break
            else:
                if self.settings["max_pages"] > 0:
                    run.counts["capped"] = 1

    def summary(self):
        fields = ("fetched", "passed_filters", "duplicates", "inserted", "ats_urls", "search_errors")
        counts = ", ".join(f"{key}={self.counts[key]}" for key in fields)
        return f"Freehire: {counts}, filtered={dict(self.filtered)} (ats_urls=Greenhouse/Lever/Ashby)"
