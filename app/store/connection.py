"""SQLite connection operations."""
from __future__ import annotations

import hashlib
import os
import sqlite3
from datetime import UTC, datetime, timedelta

from .. import config
from ..scoring import eligibility, wishes


def now() -> str:
    return datetime.now(UTC).isoformat()



def stale_cutoff() -> str:
    try:
        days = int(os.environ.get("JOB_STALE_DAYS", "21"))
    except ValueError:
        days = 21
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()



class Connection(sqlite3.Connection):
    """Transaction context with deterministic closure, including failed commits."""

    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()


def connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(config.DB_PATH, factory=Connection, timeout=5.0)
    try:
        con.row_factory = sqlite3.Row
        con.create_function("hours_overlap", 4, eligibility.overlapping_hours, deterministic=True)
        con.create_function("monthly_salary", 1, lambda text: wishes.monthly_salary(text, include_starting=True, normalized=True), deterministic=True)
        con.create_function("remote_kind", 1, lambda text: wishes.remote_kind(text or ""), deterministic=True)
        con.create_function("meets_limits", 5, lambda *args: not eligibility.reasons(*args, normalized=True), deterministic=True)
        # Keep the window sort key small, even for long vacancy bodies.
        con.create_function("body_id", 1, lambda text: hashlib.sha256((text or "").encode()).digest(), deterministic=True)
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA journal_mode=WAL")
        return con
    except Exception:
        con.close()
        raise
