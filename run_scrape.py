"""
Standalone scrape runner.

Run with:  py -3.13 run_scrape.py

Reuses the LinkedIn session saved in linkedin_state.json. Only the first run
(or the first after that session dies) opens a visible browser to sign in --
logging in from a cookie-less context on every run is what makes LinkedIn
throw a "quick security check" at you each time.
"""

import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from utils.utils_helpers import load_config
from database.database_db import DB_PATH, init_db
from modules.jobs.jobs_linkedin import LinkedInScraper


def main():
    print("Loading config...")
    config = load_config()

    # No credential check: scraping signs in through the browser window, not
    # through config. Auto-apply still needs them, Settings still holds them.
    li = config.get("linkedin", {})
    if not li.get("automation_enabled", False):
        print("LinkedIn scraping is disabled (linkedin.automation_enabled is false).", file=sys.stderr)
        sys.exit(1)

    js        = config.get("job_search", {})
    keywords  = js.get("keywords",  [])
    locations = js.get("locations", [])

    if not keywords or not locations:
        print("ERROR: job_search.keywords and job_search.locations are empty in config.json")
        sys.exit(1)

    print(f"Keywords : {keywords}")
    print(f"Locations: {locations}")

    state_file = os.path.join(ROOT, li.get("state_file", "linkedin_state.json"))
    print("Session  : " + ("reusing " + os.path.basename(state_file)
                           if os.path.exists(state_file)
                           else "none saved -- a browser will open for sign-in"))

    init_db()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    try:
        scraper  = LinkedInScraper(config)
        new_jobs = scraper.scrape(keywords=keywords, locations=locations, db_conn=conn)

        conn.execute(
            "INSERT INTO logs (level, module, message) VALUES ('INFO', 'scraper', ?)",
            (f"Scrape complete — {len(new_jobs)} new jobs saved",),
        )
        conn.commit()
        print(f"\nDone — {len(new_jobs)} new jobs saved to the database.")
        print("  Open http://localhost:5000/jobs to review them.\n")

    except KeyboardInterrupt:
        print("\nScrape cancelled.")
    except Exception as exc:
        try:
            conn.execute(
                "INSERT INTO logs (level, module, message) VALUES ('ERROR', 'scraper', ?)",
                (f"Scrape failed: {exc}",),
            )
            conn.commit()
        except Exception:
            pass
        print(f"\nERROR: {exc}")
        sys.exit(1)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
