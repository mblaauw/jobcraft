"""SQLite connection operations."""
from __future__ import annotations

import hashlib
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

from .. import config
from ..config import number
from ..scoring import eligibility, wishes


def now() -> str:
    return datetime.now(UTC).isoformat()



def stale_cutoff() -> str:
    try:
        days = number("JOB_STALE_DAYS")
    except ValueError:
        days = 21
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()



class _RequestPool:
    """One parked connection. A nested or concurrent checkout gets a separate transaction."""

    def __init__(self):
        self.lock = threading.Lock()
        self.idle: Connection | None = None
        self.closed = False
        self.path = config.DB_PATH


_request: ContextVar[_RequestPool | None] = ContextVar("request_connections", default=None)


@contextmanager
def request_connections() -> Iterator[None]:
    """Reuse completed transactions across FastAPI's async and worker threads for this request only."""
    pool = _RequestPool()
    token = _request.set(pool)
    try:
        yield
    finally:
        _request.reset(token)
        with pool.lock:
            pool.closed = True
            idle, pool.idle = pool.idle, None
        if idle is not None:
            idle.close()


class Connection(sqlite3.Connection):
    """Transaction context with deterministic closure, including failed commits."""

    _pool: _RequestPool | None = None

    def close(self) -> None:
        # Some callers wrap a transaction in contextlib.closing. Never lend
        # an explicitly closed handle to a later borrower.
        pool = self._pool
        if pool is not None:
            with pool.lock:
                if pool.idle is self:
                    pool.idle = None
        super().close()

    def __exit__(self, *exc):
        try:
            result = super().__exit__(*exc)
        except BaseException:
            self.close()
            raise
        pool = self._pool
        if pool is not None and not exc[0]:
            with pool.lock:
                if not pool.closed and pool.idle is None:
                    pool.idle = self
                    return result
        self.close()
        return result


def connect() -> sqlite3.Connection:
    pool = _request.get()
    if pool is not None and pool.path != config.DB_PATH:
        pool = None
    if pool is not None:
        with pool.lock:
            if pool.idle is not None:
                con, pool.idle = pool.idle, None
                # Session touches lower this to 50 ms for their own transaction.
                con.execute("PRAGMA busy_timeout=5000")
                return con
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # The pool lock transfers exclusive ownership only after a commit, never mid-transaction.
    con = sqlite3.connect(config.DB_PATH, factory=Connection, timeout=5.0, check_same_thread=pool is None)
    con._pool = pool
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
