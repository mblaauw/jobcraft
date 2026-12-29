"""Account-wide SQLite snapshots and erasure. The caller owns the workspace lock and files."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from .. import tenancy
from ..publication import job_reference
from .connection import connect
from .jobs import JOB_FIELDS, VISIBLE_SOURCE, import_source

_NOT_EXPORTED = {"auth_sessions", "users"}
_SHARED = {"jobs", "meta", "sources", "source_configs", "token_df"}


def _owned_tables(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """Read from the live schema, so a future table cannot be silently forgotten."""
    tables = [
        row["name"]
        for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if not row["name"].startswith("sqlite_")
    ]
    owned = []
    for table in tables:
        columns = {row["name"] for row in con.execute(f'PRAGMA table_info("{table}")').fetchall()}
        if "owner" in columns:
            owned.append((table, "owner"))
        elif "user_id" in columns:
            owned.append((table, "user_id"))
    return owned


def export_tables(owner: str, emit: Callable[[str, list[dict]], None]) -> None:
    """Emit one table at a time from the same read transaction, excluding other accounts."""
    if owner != tenancy.user_id():
        raise ValueError("Account scope mismatch")
    source = import_source(owner)
    with connect() as con:
        con.execute("BEGIN")
        foreign = {row[0] for row in con.execute(
            "SELECT id FROM jobs WHERE source_id LIKE 'import:%' AND source_id<>?", (source,)
        )}
        for table, column in _owned_tables(con):
            if table in _NOT_EXPORTED:
                continue
            sql = f'SELECT * FROM "{table}" WHERE "{column}"=?'
            params = [owner]
            if table in {"job_states", "documents", "feedback", "job_events"}:
                sql += f" AND (job_id IS NULL OR job_id IN (SELECT id FROM jobs WHERE {VISIBLE_SOURCE}))"
                params.append(source)
            elif table == "feedback_profiles":
                sql += " AND CASE WHEN json_valid(data_json) THEN json_extract(data_json,'$.public_corpus')=1 ELSE 0 END"
            elif table == "user_meta":
                sql += " AND key NOT GLOB 'invite:*'"
                # Old ownership migrations copied shared metadata wholesale.
                sql += (" AND (key NOT GLOB 'job_facts:*' OR key IN "
                        "(SELECT 'job_facts:'||id FROM jobs WHERE source_id=?))")
                params.append(source)
            # Convert directly from the cursor. Large exports should not hold
            # a second copy of the same table as SQLite row objects.
            check_metadata = table == "user_meta" and bool(foreign)
            emit(table, [
                dict(row) for row in con.execute(sql, params)
                if not check_metadata or job_reference(row["key"]) not in foreign
            ])
        imported = con.execute(f"SELECT {','.join(JOB_FIELDS)} FROM jobs WHERE source_id=?", (source,))
        emit("jobs", [dict(row) for row in imported])


def delete_rows(owner: str, check_account: Callable[[sqlite3.Connection, str], str | None]) -> str | None:
    """Recheck role policy and running tasks under the same lock as deletion."""
    if owner != tenancy.user_id() or owner == tenancy.LEGACY_ID:
        raise ValueError("Invalid deletion scope")
    source = import_source(owner)
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        if problem := check_account(con, owner):
            return problem
        if con.execute("SELECT 1 FROM tasks WHERE owner=? AND status='running' LIMIT 1", (owner,)).fetchone():
            return "running"
        con.execute("PRAGMA secure_delete=ON")
        con.execute("PRAGMA defer_foreign_keys=ON")
        for table, column in _owned_tables(con):
            if table not in _SHARED:
                con.execute(f'DELETE FROM "{table}" WHERE "{column}"=?', (owner,))
        con.execute(
            "DELETE FROM meta WHERE key IN (SELECT 'job_facts:'||id FROM jobs WHERE source_id=?)", (source,)
        )
        con.execute(
            "DELETE FROM job_states WHERE job_id IN (SELECT id FROM jobs WHERE source_id=?)",
            (source,),
        )
        con.execute("DELETE FROM jobs WHERE source_id=?", (source,))
        con.execute("DELETE FROM users WHERE id=?", (owner,))
    return None


def checkpoint() -> bool:
    """After committing erasure, truncate the WAL unless an active reader still needs it."""
    with connect() as con:
        busy, *_ = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return not busy
