"""Freehire search and discovery."""

import logging
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import quote, unquote_plus, urljoin, urlsplit

import requests

from modules.match.fit import score_job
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
_last_request = float("-inf")
# Title only: freehire's enrichment.employment_type tags full-time roles as internships.
_PLACEMENT = re.compile(r"\b(?:intern(?:ship)?s?|co[- ]?op|students?)\b", re.I)
_SENIOR = re.compile(r"\b(?:senior\b|sr\.|staff\b|lead\b|principal\b|manager\b|director\b|head\s+of\b)", re.I)
_SEASON = r"(?:summer|fall|autumn|winter|spring)"
_TERM_SEP = r"[\s,\-–—]*"
_TERM = re.compile(
    rf"\b(?:{_SEASON}{_TERM_SEP}(?:the\s+)?['’]?(?:20\d{{2}}|\d{{2}})"
    rf"|20\d{{2}}{_TERM_SEP}{_SEASON})\b", re.I)
_TARGET_TERM = re.compile(
    rf"\b(?:summer(?:\s*/\s*{_SEASON})*{_TERM_SEP}(?:2027|['’]?27)"
    rf"|2027{_TERM_SEP}(?:{_SEASON}\s*/\s*)*summer|(?-i:S27)"
    rf"|(?:(?-i:May)|may[\s.,\-–—]+(?:to\s+)?(?:jun(?:e)?|jul(?:y)?|aug(?:ust)?)\.?)"
    rf"{_TERM_SEP}2027)\b", re.I)


class _Description(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.parts = []
        self.feed(html)
        self.close()

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "li", "div", "ul", "ol", "h1", "h2", "h3"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        self.handle_starttag(tag, [])


def _normalize(value):
    return "".join(c for c in (value or "").casefold() if c.isalnum())


def _strip_tracking(url):
    parts = urlsplit(url)
    query = "&".join(p for p in parts.query.split("&")
                     if not unquote_plus(p.partition("=")[0]).lower().startswith("utm_"))
    return parts._replace(query=query).geturl()


def _request(method, url, **kwargs):
    global _last_request
    for attempt in range(3):
        delay = 2 ** (attempt - 1) if attempt else 1
        time.sleep(max(0, _last_request + delay - time.monotonic()))
        _last_request = time.monotonic()
        response = method(url, headers={"User-Agent": "job-bot/0.1"},
                          timeout=20, allow_redirects=False, **kwargs)
        if response.status_code != 429 and not 500 <= response.status_code < 600:
            break
        response.close()
    response.raise_for_status()
    return response


def _resolve(job, go_url):
    if job.get("source_type") == "ats":
        try:
            response = _request(requests.head, go_url)
            location = response.headers.get("Location")
            if response.is_redirect and location:
                url = urljoin(go_url, location)
                parts = urlsplit(url)
                if parts.scheme in {"http", "https"} and parts.hostname and parts.hostname != "freehire.me":
                    return _strip_tracking(url)
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Freehire redirect failed for %s: %s", go_url, exc)
    return go_url


def _filter_reason(job, description, cutoff, blacklist):
    title = job.get("title") or ""
    if not title.strip() or not job.get("public_slug"):
        return "missing_fields"
    if _normalize(job.get("company")) in blacklist:
        return "blacklisted"
    if job.get("closed_at"):
        return "closed"
    if _SENIOR.search(title):
        return "senior_title"
    if not _PLACEMENT.search(title):
        return "non_intern"
    if job.get("posted_at"):
        try:
            posted = datetime.fromisoformat(job["posted_at"].replace("Z", "+00:00"))
            if (posted if posted.tzinfo else posted.replace(tzinfo=timezone.utc)) < cutoff:
                return "old_posting"
        except ValueError:
            return "invalid_posted_at"
    # A term in prose may refer to a past cohort or an update. Use opening term labels.
    description = description.lstrip()
    opening_term = _TERM.match(description)
    wrong_term = _TERM.search(title) or (
        opening_term and re.match(r"\s*(?:$|[:.|])", description[opening_term.end():]))
    if wrong_term and not (_TARGET_TERM.search(title) or _TARGET_TERM.search(description)):
        return "wrong_term"
    return None


def _existing_keys(db):
    slugs, urls, pairs = set(), set(), set()
    for slug, url, apply_url, company, title in db.execute(
        "SELECT external_id, url, apply_url, company, title FROM jobs"
    ):
        slugs.add(slug)
        urls.update((url, apply_url))
        pairs.add((_normalize(company), _normalize(title)))
    return slugs, urls, pairs


class FreehireSource:
    def __init__(self, config):
        self.config = config
        self.settings = {**DEFAULTS, **config.get("freehire", {})}
        self.blacklist = {_normalize(name) for name in
                          config.get("job_search", {}).get("blacklisted_companies", [])}
        self.counts = Counter()
        self.filtered = Counter()

    def fetch(self, db_conn):
        """Return newly inserted jobs and record counts for this fetch."""
        self.counts.clear()
        self.filtered.clear()
        if not self.settings["enabled"] or not _LOCK.acquire(blocking=False):
            return []
        try:
            return self._fetch(db_conn)
        finally:
            _LOCK.release()

    def _fetch(self, db):
        days = self.settings["posted_within_days"]
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        slugs, urls, pairs = _existing_keys(db)
        candidates = []
        for query in self.settings["queries"]:
            for page in range(self.settings["max_pages"]):
                # requests encodes list values as repeated query parameters.
                params = {"q": query, "limit": 100, "offset": page * 100,
                          "posted_within_days": days, "countries": self.settings["countries"],
                          "employment_type": self.settings["employment_type"]}
                try:
                    payload = _request(requests.get, BASE_URL + "/api/v1/jobs/search", params=params).json()
                    jobs = payload["data"]
                except (requests.RequestException, ValueError, KeyError) as exc:
                    logger.warning("Freehire search failed at offset %s for %r: %s", page * 100, query, exc)
                    self.counts["search_errors"] += 1
                    break
                ignored = (payload.get("meta") or {}).get("ignored_params")
                if ignored:
                    logger.warning("Freehire ignored search parameters: %s", ignored)
                self.counts["fetched"] += len(jobs)
                for job in jobs:
                    description = " ".join("".join(_Description(job.get("description") or "").parts).split())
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
                    pair = (_normalize(job.get("company")), _normalize(job["title"]))
                    if slug in slugs or go_url in urls or pair in pairs:
                        self.counts["duplicates"] += 1
                        continue
                    url = _resolve(job, go_url)
                    if url in urls:
                        self.counts["duplicates"] += 1
                        slugs.add(slug)
                        continue
                    slugs.add(slug)
                    urls.add(url)
                    pairs.add(pair)
                    listing = dict(title=job["title"], company=job.get("company") or "",
                                   location=job.get("location") or "", source="freehire",
                                   status="discovered", description=description,
                                   url=url, apply_url=url, external_id=slug)
                    listing["skills"] = job.get("skills")
                    candidates.append((listing, pair, go_url))
                if len(jobs) < 100:
                    break

        inserted = []
        with db:
            # Refresh after network calls so other writers' discoveries also dedupe.
            db.execute("BEGIN IMMEDIATE")
            slugs, urls, pairs = _existing_keys(db)
            for listing, pair, go_url in candidates:
                slug, url = listing["external_id"], listing["url"]
                if slug in slugs or url in urls or go_url in urls or pair in pairs:
                    self.counts["duplicates"] += 1
                    continue
                cursor = db.execute(
                    "INSERT INTO jobs (url,title,company,location,source,status,description,apply_url,external_id) "
                    "VALUES (:url,:title,:company,:location,:source,:status,:description,:apply_url,:external_id)",
                    listing,
                )
                listing["id"] = cursor.lastrowid
                inserted.append(listing)
                slugs.add(slug)
                urls.add(url)
                pairs.add(pair)
                host = urlsplit(url).hostname or ""
                if ("." + host).endswith((".greenhouse.io", ".lever.co", ".ashbyhq.com")):
                    self.counts["ats_urls"] += 1
            self.counts["inserted"] = len(inserted)
            summary = self.summary()
            level = "WARNING" if self.counts["search_errors"] else "INFO"
            db.execute("INSERT INTO logs (level, module, message) VALUES (?, 'scraper', ?)", (level, summary))
        logger.log(getattr(logging, level), summary)
        if inserted:
            try:
                resume = load_resume(self.config.get("resume", {}).get("data"))
            except (OSError, ValueError) as exc:
                logger.warning("Freehire fit scoring skipped: %s", exc)
            else:
                inserted = [self._score(job, resume, db) for job in inserted]
        return inserted

    def _score(self, job, resume, db):
        # One bad job must not stop the rest of the batch from being scored.
        try:
            return score_job(self.config, job, resume, db)
        except Exception as exc:
            logger.warning("Freehire scoring failed for %s: %s", job.get("external_id"), exc)
            return job

    def summary(self):
        fields = ("fetched", "passed_filters", "duplicates", "inserted", "ats_urls", "search_errors")
        counts = ", ".join(f"{key}={self.counts[key]}" for key in fields)
        return f"Freehire: {counts}, filtered={dict(self.filtered)} (ats_urls=Greenhouse/Lever/Ashby)"
