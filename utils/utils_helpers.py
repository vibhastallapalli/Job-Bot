"""
Shared utility functions used across modules.

Includes:
  - load_config()     — read and return config.json as a dict
  - save_config()     — write an updated config dict back to config.json atomically
  - log_event()       — insert a row into the logs table
  - slugify()         — convert a string to a filename-safe slug
  - ensure_dir()      — create a directory if it doesn't exist
"""

import json
import os
import re

from dotenv import load_dotenv


CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config.json")


def load_config(path: str = CONFIG_PATH, *, use_env: bool = True) -> dict:
    if use_env:
        load_dotenv()
    with open(path, encoding="utf-8") as f:
        config = json.load(f)
    if use_env:
        for name, block, key in (
            ("LLM_API_KEY", "llm", "api_key"),
            ("ANTHROPIC_API_KEY", "anthropic", "api_key"),
            ("LINKEDIN_EMAIL", "linkedin", "email"),
            ("LINKEDIN_PASSWORD", "linkedin", "password"),
            ("MS_CLIENT_SECRET", "microsoft", "client_secret"),
            ("EXA_API_KEY", "discovery", "exa_api_key"),
            ("BRAVE_API_KEY", "discovery", "brave_api_key"),
            ("FLASK_SECRET_KEY", None, "secret_key"),
        ):
            value = os.getenv(name)
            if value:
                (config.setdefault(block, {}) if block else config)[key] = value
    return config


def save_config(data: dict, path: str = CONFIG_PATH) -> None:
    # Write to a sibling .tmp file then use os.replace for atomic swap.
    # Avoids shutil.move + tempfile quirks on Windows (empty dir_, locking).
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


def log_event(db_conn, level: str, module: str, message: str) -> None:
    """Insert a log row. db_conn is a sqlite3.Connection."""
    db_conn.execute(
        "INSERT INTO logs (level, module, message) VALUES (?, ?, ?)",
        (level.upper(), module, message),
    )
    db_conn.commit()


def slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    return re.sub(r"[\s_-]+", "-", text)


def ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def launch_chromium(pw, browser_cfg: dict, *, headless: bool, slow_mo: int):
    """
    Launch Chromium for scraping/applying.

    Set browser.channel to "chrome" in config.json to drive the real installed
    Chrome instead of Playwright's bundled Chromium. Google refuses OAuth
    ("Sign in with Google") in the bundled build, so the real channel is what
    makes SSO login work. Falls back to bundled Chromium if that channel isn't
    installed, so this can't break a machine without Chrome.
    """
    kwargs = {
        "headless": headless,
        "slow_mo": slow_mo,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    channel = (browser_cfg or {}).get("channel") or ""
    if channel:
        try:
            return pw.chromium.launch(channel=channel, **kwargs)
        except Exception:
            pass   # channel not installed on this machine
    return pw.chromium.launch(**kwargs)
