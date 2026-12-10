"""Polite JSON requests and persistent source health."""

import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

_HOST_LOCK = threading.Lock()
_LAST_REQUEST = {}
_VERIFICATION_MARKERS = ("captcha", "verify you are human", "cf-challenge")
_BLOCK_MARKERS = (*_VERIFICATION_MARKERS, "access denied")
RATE_LIMIT = re.compile(r"rate[\s_-]*limit|too many requests|\b429\b", re.IGNORECASE)


class Blocked(Exception):
    def __init__(self, reason, source=None, status=None):
        super().__init__(reason)
        self.source = source
        self.status = status


def now():
    return datetime.now(timezone.utc).isoformat()


def paused(db, source):
    return db.execute("SELECT 1 FROM source_pauses WHERE source=?", (source,)).fetchone()


def pause(db, source, reason):
    db.execute("INSERT OR IGNORE INTO source_pauses VALUES (?, ?, ?)", (source, now(), reason))


class SourceRun:
    def __init__(self, db, source):
        self.db = db
        self.source = source
        self.counts = Counter()
        self.started = now()
        self.status = "ok"
        self.note = None
        self.est_cost = None
        self.block = None

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        if kind is Blocked:
            self.status = "blocked"
            self.note = str(error)
            self.block = error
        elif kind:
            self.status = "error"
            self.note = str(error)
        with self.db:
            if self.block:
                pause(self.db, self.block.source or self.source, self.note)
            self.db.execute("""
                INSERT INTO source_runs
                    (source, started_at, finished_at, requested, returned, inserted,
                     capped, http_errors, status, note, est_cost)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (self.source, self.started, now(), *(self.counts[key] for key in
                  ("requested", "returned", "inserted", "capped", "http_errors")),
                  self.status, self.note, self.est_cost))
        return bool(kind and issubclass(kind, (Blocked, requests.RequestException,
                                               ValueError, KeyError, TypeError, OSError)))

    def request(self, method, url, *, expect_json=True, headers=None, retries=0,
                block_source=None, auth_block_source=None, count_request=True, **kwargs):
        host = urlsplit(url).hostname
        for attempt in range(retries + 1):
            with _HOST_LOCK:
                delay = max(1, 2 ** (attempt - 1))
                time.sleep(max(0, _LAST_REQUEST.get(host, float("-inf")) + delay - time.monotonic()))
                _LAST_REQUEST[host] = time.monotonic()
            self.counts["requested"] += int(count_request)
            try:
                with method(url, headers={"User-Agent": "job-bot/0.1", **(headers or {})},
                            timeout=20, allow_redirects=False, **kwargs) as response:
                    status = response.status_code
                    body = response.text.lower() if status in (200, 401, 403) else ""
                    if auth_block_source and status in (401, 403) and any(
                        marker in body for marker in _VERIFICATION_MARKERS
                    ):
                        raise Blocked(f"Verification page from {host}", block_source)
                    if status in (401, 403, 429):
                        source = (auth_block_source or block_source) if status in (401, 403) else block_source
                        raise Blocked(f"HTTP {status} from {host}", source, status)
                    if status >= 500 and attempt < retries:
                        self.counts["http_errors"] += 1
                        continue
                    response.raise_for_status()
                    if status == 200 and (
                        "html" in response.headers.get("Content-Type", "").lower()
                        or response.content.lstrip().startswith(b"<")
                    ) and any(marker in body for marker in _BLOCK_MARKERS):
                        raise Blocked(f"Verification page from {host}", block_source)
                    if not expect_json:
                        return response
                    if status != 200:
                        raise requests.HTTPError(f"Expected HTTP 200 from {host}, got {status}")
                    try:
                        return response.json()
                    except ValueError:
                        if RATE_LIMIT.search(body) or any(marker in body for marker in _BLOCK_MARKERS):
                            raise Blocked(f"Rate limit or verification response from {host}", block_source)
                        raise
            except (Blocked, requests.RequestException, ValueError):
                self.counts["http_errors"] += 1
                raise
