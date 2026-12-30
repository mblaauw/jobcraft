"""SQLite auth_events operations: sign-ins, sign-outs and what administrators did to accounts."""

from __future__ import annotations

import hmac
import secrets
from datetime import UTC, datetime, timedelta

from ..config import number
from .connection import connect, now

# Process-local key. Count distinct failed attempts without keeping names or
# giving anyone with a database copy a dictionary of mistyped passwords.
_FAILURE_SECRET = secrets.token_bytes(32)


def failure_tag(username: str) -> str:
    name = username.strip().casefold()[:64]
    return hmac.digest(_FAILURE_SECRET, name.encode(), "sha256").hex()


KINDS = (
    "login_ok",
    "login_failed",
    "logout",
    "invite_used",
    "password_changed",
    "password_reset",
    "deactivated",
    "activated",
    "sessions_revoked",
)
AGENT_LIMIT = 200
DEFAULT_RETENTION_DAYS = 90


def retention_days() -> int:
    try:
        return max(1, number("AUTH_LOG_DAYS"))
    except ValueError:
        return DEFAULT_RETENTION_DAYS


def record_auth_event(
    kind: str,
    *,
    user_id: str | None = None,
    username: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    actor_id: str | None = None,
) -> None:
    """One row per moment. Existing accounts are identified by their ID alone."""
    if kind not in KINDS:
        raise ValueError("Unknown auth event kind")
    tag = failure_tag(username or "") if kind == "login_failed" and not user_id else None
    with connect() as con:
        con.execute(
            "INSERT INTO auth_events(at, kind, user_id, username, ip, user_agent, actor_id) VALUES (?,?,?,?,?,?,?)",
            (
                now(),
                kind,
                user_id,
                tag,
                (ip or "")[:64] or None,
                (user_agent or "")[:AGENT_LIMIT] or None,
                actor_id,
            ),
        )


def _since(days: int | None) -> str | None:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat() if days else None


PAGE_LIMIT = 500


def list_auth_events(
    *, user_id: str | None = None, kind: str | None = None, days: int | None = None, limit: int = PAGE_LIMIT
) -> list[dict]:
    """Newest first, optionally for one account, one kind or the last so many days.

    At most ``limit`` rows: a page that gets exactly that many knows it is cut off.
    """
    clauses, params = [], []
    if user_id:
        clauses.append("user_id=?")
        params.append(user_id)
    if kind:
        clauses.append("kind=?")
        params.append(kind)
    if since := _since(days):
        clauses.append("at>=?")
        params.append(since)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with connect() as con:
        rows = con.execute(
            # Older rows may still contain plaintext until retention purges them.
            "SELECT id, at, kind, user_id, NULL AS username, ip, user_agent, actor_id FROM auth_events"
            + where
            + " ORDER BY id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
    return [dict(row) for row in rows]


def last_logins() -> dict[str, dict]:
    """The latest successful sign-in per account: when, from where, with what."""
    with connect() as con:
        rows = con.execute(
            "SELECT user_id, at, ip, user_agent FROM auth_events WHERE id IN ("
            "SELECT MAX(id) FROM auth_events WHERE kind IN ('login_ok','invite_used') AND user_id IS NOT NULL GROUP BY user_id)"
        ).fetchall()
    return {row["user_id"]: dict(row) for row in rows}


def failed_attempts(days: int = 1) -> list[dict]:
    """Failed sign-ins in the period, grouped by address: the view that shows a guesser."""
    with connect() as con:
        rows = con.execute(
            "SELECT ip, COUNT(*) AS n, COUNT(DISTINCT COALESCE(user_id, username)) AS names, MAX(at) AS last "
            "FROM auth_events WHERE kind='login_failed' AND at>=? GROUP BY ip ORDER BY n DESC, last DESC",
            (_since(days),),
        ).fetchall()
    return [dict(row) for row in rows]


def failed_per_user(days: int = 1) -> dict[str, int]:
    """Failed sign-ins on existing accounts in the period, per account."""
    with connect() as con:
        rows = con.execute(
            "SELECT user_id, COUNT(*) AS n FROM auth_events WHERE kind='login_failed' AND user_id IS NOT NULL AND at>=? GROUP BY user_id",
            (_since(days),),
        ).fetchall()
    return {row["user_id"]: int(row["n"]) for row in rows}


def auth_counts(days: int = 1) -> dict[str, int]:
    with connect() as con:
        rows = con.execute(
            "SELECT kind, COUNT(*) AS n FROM auth_events WHERE at>=? GROUP BY kind", (_since(days),)
        ).fetchall()
    return {row["kind"]: int(row["n"]) for row in rows}


def prune_auth_events(days: int | None = None) -> int:
    """Drop rows older than the retention; cheap enough to run every scheduler tick."""
    cutoff = _since(days or retention_days())
    with connect() as con:
        return con.execute("DELETE FROM auth_events WHERE at<?", (cutoff,)).rowcount


def prune_auth_sessions() -> int:
    """Sessions that ended a week ago. Every visitor of the sign-in page gets one, so a
    long-running server would otherwise only lose them at a restart."""
    with connect() as con:
        return con.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (_since(7),)).rowcount
