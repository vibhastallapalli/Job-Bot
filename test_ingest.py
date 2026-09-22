"""Self-check for /api/ingest/linkedin: card insert, detail enrich, no clobber."""
import os
import sqlite3
import tempfile

DB = os.path.join(tempfile.mkdtemp(), "ingest_test.db")
os.environ["JOB_BOT_DB"] = DB

from app import create_app  # noqa: E402  — must follow the env var

URL = "https://www.linkedin.com/jobs/view/4321/"


def test_ingest():
    client = create_app().test_client()

    # A card: title/company/location only, easy_apply unknown.
    r = client.post("/api/ingest/linkedin", json={"jobs": [
        {"url": URL, "title": "Mech Eng Co-op", "company": "AMD", "location": "Markham, ON"},
        {"url": "https://example.com/not-linkedin", "title": "nope"},
    ]})
    assert r.json["saved"] == 1 and r.json["skipped"] == 1, r.json

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM jobs WHERE url=?", (URL,)).fetchone()
    assert row["company"] == "AMD" and row["source"] == "linkedin"
    assert row["description"] is None and row["easy_apply"] is None

    # You applied, then the same card scrolls past again — status must survive.
    conn.execute("UPDATE jobs SET status='applied' WHERE url=?", (URL,))
    conn.commit()

    # Opening the job enriches the same row instead of duplicating it.
    r = client.post("/api/ingest/linkedin", json={"jobs": [
        {"url": URL, "title": "Mech Eng Co-op", "description": "Design stuff.",
         "applicant_count": 31, "easy_apply": False,
         "apply_url": "https://careers.amd.com/x"},
    ]})
    assert r.json["saved"] == 1, r.json

    rows = conn.execute("SELECT * FROM jobs WHERE url=?", (URL,)).fetchall()
    assert len(rows) == 1, "upsert duplicated the job"
    row = rows[0]
    assert row["description"] == "Design stuff."
    assert row["applicant_count"] == 31
    assert row["easy_apply"] == 0
    assert row["apply_url"] == "https://careers.amd.com/x"
    assert row["company"] == "AMD", "card-only field was wiped by the detail payload"
    assert row["status"] == "applied", "re-ingest reset the status"
    conn.close()
    print("ingest ok")


if __name__ == "__main__":
    test_ingest()
