"""Offline keyword weighting shared by prefiltering, tailoring and PDF checks."""

import math
import re
from collections import Counter

_TOKEN = re.compile(r"[a-z][a-z0-9]*(?:[.+#-][a-z0-9]+|[+#]+)*")
_STOP = set("""
a an and are as at be been being by can could did do does for from had has have how
i if in into is it its may more must no not of on one or our should so such than
that the their them then there these they this through to up use using was we were
what when where which while who will with would you your all also about ability
apply work working job role team teams company opportunity experience skills strong
including help based within across looking qualifications preferred required requirements
responsibilities successful candidate candidates support join new related years year
intern internship co-op summer student knowledge excellent understanding well
""".split())


def tokens(text):
    return {t for t in _TOKEN.findall(text.casefold()) if t not in _STOP and len(t) > 1}


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key not in {"_notes", "name", "contact", "url", "location", "dates", "source"}:
                yield from _strings(item)


def vocabulary(resume):
    """Count the resume sections in which each non-boilerplate keyword occurs."""
    return Counter(t for k, v in resume.items()
                   for t in tokens(" ".join(_strings({k: v}))))


def job_weights(job, vocab):
    """Weight posting terms by sublinear frequency and resume section rarity."""
    raw_skills = job.get("skills")
    skills = tokens(" ".join(s for s in raw_skills if isinstance(s, str))) if isinstance(raw_skills, list) else set()
    title = tokens(job.get("title") or "")
    counts = Counter(t for t in _TOKEN.findall((job.get("description") or "").casefold())
                     if t not in _STOP and len(t) > 1)
    terms = {t for t, count in counts.items() if count >= 2 or t in vocab}
    terms |= skills | title
    # Short postings may only mention each requirement once.
    if len(terms) < 4:
        terms.update(counts)
    return {t: (1 + math.log(max(1, counts[t]))) *
            (1 + math.log(2 + 1 / (1 + vocab[t]))) *
            (2 if t in skills or t in title else 1)
            for t in sorted(terms)}


def coverage(weights, present):
    total = sum(weights.values())
    return round(100 * sum(w for t, w in weights.items() if t in present) / total, 1) if total else 0


def relevance(weights, text):
    present = tokens(text)
    return sum(w for t, w in weights.items() if t in present)

