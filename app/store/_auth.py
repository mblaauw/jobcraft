"""Private SQLite primitives for account and session management.

The authentication layer owns role policy, credentials, token creation and time.
A borrowed transaction stays under its caller's control (e.g. invitation redemption).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext

from .connection import connect


@contextmanager
def transaction(existing: sqlite3.Connection | None = None, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    with nullcontext(existing) if existing is not None else connect() as con:
        if immediate and not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        yield con


def ensure_schema(schema: str, expired_before: str) -> None:
    with connect() as con:
        con.executescript(schema)
        con.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (expired_before,))


def rename_user(user_id: str, username: str) -> None:
    with connect() as con:
        con.execute("UPDATE users SET username=? WHERE id=?", (username, user_id))


def user_by_id(user_id: str) -> sqlite3.Row | None:
    with connect() as con:
        return con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()


def user_by_username(username: str) -> sqlite3.Row | None:
    with connect() as con:
        return con.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()


def insert_user(con: sqlite3.Connection, user_id: str, username: str, display_name: str, role: str, password_hash: str, created: str) -> None:
    con.execute(
        "INSERT INTO users (id, username, display_name, role, password_hash, created_at, active)"
        " VALUES (?,?,?,?,?,?,1)",
        (user_id, username, display_name, role, password_hash, created),
    )


def replace_password(con: sqlite3.Connection, user_id: str, expected_hash: str, password_hash: str) -> bool:
    return bool(con.execute(
        "UPDATE users SET password_hash=? WHERE id=? AND password_hash=? AND active=1",
        (password_hash, user_id, expected_hash),
    ).rowcount)


def set_active_password(con: sqlite3.Connection, user_id: str, password_hash: str) -> bool:
    return bool(con.execute(
        "UPDATE users SET password_hash=? WHERE id=? AND active=1", (password_hash, user_id)
    ).rowcount)


def active_password_matches(con: sqlite3.Connection, user_id: str | None, expected_hash: str) -> bool:
    return con.execute(
        "SELECT 1 FROM users WHERE id=? AND active=1 AND password_hash=?", (user_id, expected_hash)
    ).fetchone() is not None


def set_active(con: sqlite3.Connection, user_id: str, active: bool) -> None:
    con.execute("UPDATE users SET active=? WHERE id=?", (int(active), user_id))


def account_status(con: sqlite3.Connection, user_id: str) -> sqlite3.Row | None:
    return con.execute(
        "SELECT role, active, EXISTS (SELECT 1 FROM users AS other"
        " WHERE other.role=target.role AND other.active=1 AND other.id<>target.id) AS active_peer"
        " FROM users AS target WHERE target.id=?",
        (user_id,),
    ).fetchone()


def mark_login(user_id: str, at: str) -> None:
    with connect() as con:
        con.execute("UPDATE users SET last_login_at=? WHERE id=?", (at, user_id))


def list_users() -> list[sqlite3.Row]:
    with connect() as con:
        return con.execute("SELECT * FROM users ORDER BY role DESC, username").fetchall()


_LIVE = "revoked=0 AND token_hash NOT GLOB 'reset:*' AND expires_at > ?"


def session_agents(at: str) -> list[sqlite3.Row]:
    with connect() as con:
        return con.execute(
            f"SELECT user_id, user_agent FROM auth_sessions WHERE user_id IS NOT NULL AND {_LIVE}", (at,)
        ).fetchall()


def session_count(user_id: str, at: str) -> int:
    with connect() as con:
        return con.execute(
            f"SELECT COUNT(*) FROM auth_sessions WHERE user_id=? AND {_LIVE}", (user_id, at)
        ).fetchone()[0]


def delete_expired_anonymous(con: sqlite3.Connection, at: str) -> None:
    con.execute("DELETE FROM auth_sessions WHERE user_id IS NULL AND expires_at<=?", (at,))


def insert_session(
    con: sqlite3.Connection, token_hash: str, user_id: str | None, csrf_token: str, created: str, expires: str, user_agent: str | None,
) -> None:
    con.execute(
        "INSERT INTO auth_sessions"
        " (token_hash, user_id, csrf_token, created_at, last_seen_at, expires_at, revoked, user_agent)"
        " VALUES (?,?,?,?,?,?,0,?)",
        (token_hash, user_id, csrf_token, created, created, expires, user_agent),
    )


def session(token_hash: str) -> sqlite3.Row | None:
    with connect() as con:
        return con.execute("SELECT * FROM auth_sessions WHERE token_hash=?", (token_hash,)).fetchone()


def touch_session(token_hash: str, at: str) -> None:
    with connect() as con:
        con.execute("PRAGMA busy_timeout=50")
        con.execute("UPDATE auth_sessions SET last_seen_at=? WHERE token_hash=?", (at, token_hash))


def revoke_session(token_hash: str) -> None:
    with connect() as con:
        con.execute("UPDATE auth_sessions SET revoked=1 WHERE token_hash=?", (token_hash,))


def delete_session(token_hash: str) -> None:
    with connect() as con:
        con.execute("DELETE FROM auth_sessions WHERE token_hash=?", (token_hash,))


def revoke_sessions(con: sqlite3.Connection, user_id: str, keep: str | None = None) -> int:
    return con.execute(
        "UPDATE auth_sessions SET revoked=1 WHERE user_id=? AND revoked=0"
        " AND (? IS NULL OR token_hash IS NOT ?)",
        (user_id, keep, keep),
    ).rowcount


def set_csrf(token_hash: str, csrf_token: str) -> bool:
    with connect() as con:
        return bool(con.execute(
            "UPDATE auth_sessions SET csrf_token=? WHERE token_hash=?", (csrf_token, token_hash)
        ).rowcount)


def active_session_owner(token_hash: str, at: str) -> str | None:
    with connect() as con:
        row = con.execute(
            "SELECT user_id FROM auth_sessions JOIN users ON user_id=users.id "
            "WHERE token_hash=? AND revoked=0 AND expires_at>? AND active=1",
            (token_hash, at),
        ).fetchone()
    return row["user_id"] if row else None


def consume_active_session(con: sqlite3.Connection, token_hash: str, owner: str, at: str) -> bool:
    return bool(con.execute(
        "DELETE FROM auth_sessions WHERE token_hash=? AND user_id=? AND revoked=0 AND expires_at>?"
        " AND EXISTS (SELECT 1 FROM users WHERE id=? AND active=1)",
        (token_hash, owner, at, owner),
    ).rowcount)


def invitation_rows(con: sqlite3.Connection) -> list[sqlite3.Row]:
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
        return []  # Sign-in tables can exist before workspace setup.
    return con.execute("SELECT key,value FROM meta WHERE key GLOB 'invite:*' ORDER BY value").fetchall()


def invitation(key: str) -> str | None:
    with connect() as con:
        row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def insert_invitation(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute("INSERT INTO meta(key,value) VALUES (?,?)", (key, value))


def delete_invitation(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("DELETE FROM meta WHERE key=? RETURNING value", (key,)).fetchone()
    return row["value"] if row else None
