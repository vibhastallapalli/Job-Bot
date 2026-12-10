"""Rules and storage shared by Freehire and employer boards."""

import logging
import re
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote_plus, urlsplit

from modules.match.fit import score_job
from modules.resume.resume_compiler import load_resume

logger = logging.getLogger(__name__)
# Title only: freehire's enrichment.employment_type tags full-time roles as internships.
_PLACEMENT = re.compile(r"\b(?:intern(?:ship)?s?|co[- ]?op|students?)\b", re.I)
_SENIOR = re.compile(
    r"\b(?:sr\.?|senior|staff|lead|[se]?v\.?p\.?|vice[\s-]+presidents?|"
    r"chiefs?|partners?|principals?|heads?|directors?|managers?)\b", re.I)
_SEASON = r"(?:summer|fall|autumn|winter|spring)"
_TERM_SEP = r"[\s,\-–—]*"
_TERM = re.compile(
    rf"\b(?:{_SEASON}{_TERM_SEP}(?:the\s+)?['’]?(?:20\d{{2}}|\d{{2}})"
    rf"|20\d{{2}}{_TERM_SEP}{_SEASON})\b", re.I)
_TARGET_TERM = re.compile(
    rf"\b(?:summer(?:\s*/\s*{_SEASON})*{_TERM_SEP}(?:2027|['’]?27)"
    rf"|2027{_TERM_SEP}(?:{_SEASON}\s*/\s*)*summer|(?-i:S27))\b", re.I)
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_MONTH_RANGE = rf"\s*(?:[-–—]|\bto\b)\s*{_MONTH}\b\.?"
_MONTH_TERM = re.compile(
    rf"\b(?P<month>{_MONTH})\.?(?:"
    rf"\s+(?P<start_year>20\d{{2}})\b(?:{_MONTH_RANGE}(?:\s+20\d{{2}}\b)?)?"
    rf"|{_MONTH_RANGE}\s+(?P<range_year>20\d{{2}})\b)", re.I)
# Months after these cues are deadlines, graduation or history, not a start term.
_NOT_START_CUE = re.compile(
    r"\b(?:graduat\w*|degrees?|deadlines?|apply|applications?|applying|clos(?:es?|ing)|due|by|before|until|"
    r"founded|established|since|posted|published|updated|expires?|expected|class\s+of)\b[^.;\n]{0,40}$", re.I)
_START_TERM = re.compile(rf"\b(?:starts?|begins?|commences?)(?:\s+(?:in|on))?\s+{_TERM.pattern}", re.I)


_COUNTRY_ALIASES = {
    "usa": "us", "unitedstates": "us", "unitedstatesofamerica": "us", "can": "ca", "canada": "ca",
}
_PLACE_NAMES = {
    "ca": (
        "Canada|Alberta|British Columbia|Manitoba|New Brunswick|Newfoundland(?: and Labrador)?|"
        "Northwest Territories|Nova Scotia|Nunavut|Ontario|Prince Edward Island|Qu[eé]bec|Saskatchewan|Yukon|"
        "Toronto|Waterloo|Montr[eé]al|Vancouver|Ottawa|Calgary|Edmonton|Mississauga|Markham|Kitchener"
    ),
    "us": (
        r"United States|USA|U\.S\.(?:A\.)?|US|Alabama|Alaska|Arizona|Arkansas|California|Colorado|"
        "Connecticut|Delaware|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|"
        "Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|"
        "Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|"
        "Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|"
        "Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming|District of Columbia|"
        "NYC|San Francisco|Seattle|Boston|Chicago|Austin|Los Angeles|San Jose|Palo Alto|Mountain View|"
        "Menlo Park|Sunnyvale|Redmond|Bellevue|Denver|Atlanta|Miami|Dallas|Houston|Pittsburgh|"
        "Philadelphia|San Diego|Salt Lake City|Raleigh"
    ),
}
_REGION_CODES = {
    "ca": "AB BC MB NB NL NS NT NU ON PE QC SK YT",
    "us": (
        "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
        "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY"
    ),
}
_LOCATION_PATTERNS = {
    country: re.compile(
        rf"(?i:(?<!\w)(?:{names})(?!\w))|,\s*(?:{'|'.join(_REGION_CODES[country].split())})(?!\w)"
    )
    for country, names in _PLACE_NAMES.items()
}
_UNQUALIFIED_REMOTE = re.compile(
    r"(?:fully\s+)?remote(?:[\s,()–—-]+(?:anywhere|worldwide|global)\)?)?", re.I
)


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


def location_reason(locations, countries):
    """Check all (label, country) pairs, using a supplied country for that label."""
    def country_code(value):
        key = _normalize(value)
        return _COUNTRY_ALIASES.get(key, key)

    allowed = {country_code(country) for country in countries}
    locations = [(label.strip(), country_code(country)) for label, country in locations
                 if label.strip() or country_code(country)]
    structured_labels = {label.casefold() for label, country in locations if country}
    for label, country in locations:
        if country:
            if country in allowed:
                return None
        elif label.casefold() not in structured_labels:
            if _UNQUALIFIED_REMOTE.fullmatch(label) or any(
                _LOCATION_PATTERNS[code].search(label) for code in allowed if code in _LOCATION_PATTERNS
            ):
                return None
    return "wrong_location" if locations else None


def _strip_tracking(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    query = "&".join(p for p in parts.query.split("&")
                     if not unquote_plus(p.partition("=")[0]).lower().startswith("utm_"))
    return parts._replace(query=query).geturl()


def _filter_reason(job, description, cutoff, blacklist):
    title = job.get("title") or ""
    if not title.strip() or not (job.get("public_slug") or job.get("external_id")):
        return "missing_fields"
    if _normalize(job.get("company")) in blacklist:
        return "blacklisted"
    if job.get("closed_at"):
        return "closed"
    reason = title_reason(title)
    if reason:
        return reason
    if job.get("posted_at"):
        try:
            posted = datetime.fromisoformat(job["posted_at"].replace("Z", "+00:00"))
            if (posted if posted.tzinfo else posted.replace(tzinfo=timezone.utc)) < cutoff:
                return "old_posting"
        except ValueError:
            return "invalid_posted_at"
    # Season mentions in prose can refer to a past cohort or an update.
    description = description.lstrip()
    opening_term = _TERM.match(description)
    months = [term for value in (title, description) for term in _MONTH_TERM.finditer(value)
              if not _NOT_START_CUE.search(value[max(0, term.start() - 60):term.start()])
              and int(term["start_year"] or term["range_year"] or 2027) >= 2026]
    has_term = months or _TERM.search(title) or _START_TERM.search(description) or (
        opening_term and re.match(r"\s*(?:$|[:.|])", description[opening_term.end():]))
    target_month = any(
        (term["start_year"] or term["range_year"]) == "2027"
        and term["month"].lower()[:3] in {"may", "jun", "jul", "aug"}
        for term in months
    )
    if has_term and not (target_month or _TARGET_TERM.search(title) or _TARGET_TERM.search(description)):
        return "wrong_term"
    return None



def title_reason(title):
    if not title or not title.strip():
        return "missing_fields"
    if _SENIOR.search(title):
        return "senior_title"
    if not _PLACEMENT.search(title):
        return "non_intern"
    return None


def is_placement(title):
    return title_reason(title) is None


def description_text(html, *, escaped=False):
    return " ".join("".join(_Description(unescape(html or "") if escaped else html or "").parts).split())


class JobKeys:
    def __init__(self, db):
        self.external, self.urls, self.pairs = {}, {}, {}
        for job_id, external, url, apply_url, company, title in db.execute(
            "SELECT id, external_id, url, apply_url, company, title FROM jobs ORDER BY id"
        ):
            self.add(dict(external_id=external, url=url, apply_url=apply_url,
                          company=company, title=title), job_id)

    def add(self, job, job_id):
        if job["external_id"]:
            self.external.setdefault(job["external_id"], job_id)
        for field in ("url", "apply_url"):
            if job[field]:
                self.urls.setdefault(_strip_tracking(job[field]), job_id)
        self.pairs.setdefault(self.pair(job), job_id)

    @staticmethod
    def pair(job):
        return _normalize(job["company"]), _normalize(job["title"])

    def find(self, job, alias):
        return (self.external.get(job["external_id"]) or self.urls.get(_strip_tracking(job["url"]))
                or self.urls.get(_strip_tracking(alias)) or self.pairs.get(self.pair(job)))


def insert_jobs(db, candidates, counts):
    if not candidates:
        return []
    inserted = []
    with db:
        # Another source may have inserted the job while requests were in flight.
        db.execute("BEGIN IMMEDIATE")
        keys = JobKeys(db)
        for job, alias in candidates:
            match = keys.find(job, alias)
            if match is not None:
                counts["duplicates"] += 1
                if job["posted_at_source"] == "employer":
                    db.execute("""
                        UPDATE jobs SET posted_at=:posted_at, posted_at_source='employer'
                        WHERE id=:id AND (posted_at IS NULL OR posted_at_source='freehire_first_seen')
                    """, {"id": match, "posted_at": job["posted_at"]})
                continue
            cursor = db.execute("""
                INSERT INTO jobs (url,title,company,location,source,status,description,apply_url,
                                  external_id,posted_at,posted_at_source)
                VALUES (:url,:title,:company,:location,:source,:status,:description,:apply_url,
                        :external_id,:posted_at,:posted_at_source)
            """, job)
            job["id"] = cursor.lastrowid
            keys.add(job, job["id"])
            inserted.append(job)
    return inserted


def score_jobs(config, inserted, db, *, resume_loader=load_resume):
    if not inserted:
        return inserted
    try:
        resume = resume_loader(config.get("resume", {}).get("data"))
    except (OSError, ValueError) as exc:
        logger.warning("Fit scoring skipped: %s", exc)
        return inserted
    for index, job in enumerate(inserted):
        try:
            inserted[index] = score_job(config, job, resume, db)
        except Exception as exc:
            logger.warning("Scoring failed for %s: %s", job["external_id"], exc)
    return inserted
