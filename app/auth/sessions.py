"""Local authentication: sessions."""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import overload

from fastapi import Request
from fastapi.responses import Response

from .. import config
from ..store import _auth
from ..util import now_iso
from .constants import COOKIE_NAME, LAST_SEEN_REFRESH_SECONDS
from .timestamps import _expired, _iso, _parse_ts
from .users import _get_user_by_id, _public_user


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@overload
def _create_session(
    user_id: str | None, ttl: int, user_agent: str | None = None, *,
    expected_hash: None = None, transaction=None,
) -> tuple[str, str]: ...


@overload
def _create_session(
    user_id: str | None, ttl: int, user_agent: str | None = None, *,
    expected_hash: str, transaction=None,
) -> tuple[str, str] | None: ...


def _create_session(
    user_id: str | None, ttl: int, user_agent: str | None = None, *,
    expected_hash: str | None = None, transaction=None,
) -> tuple[str, str] | None:
    """Return ``(raw_token, csrf_token)``; only the SHA256 digest is stored."""
    token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    # Serialize the password recheck with publication so that a later reset
    # always revokes the session. Invitation sign-up supplies its own transaction.
    with _auth.transaction(transaction, immediate=expected_hash is not None) as con:
        if expected_hash is not None and not _auth.active_password_matches(con, user_id, expected_hash):
            return None
        if user_id is None:
            _auth.delete_expired_anonymous(con, _iso(now))
        _auth.insert_session(
            con, _hash_token(token), user_id, csrf_token, _iso(now),
            _iso(now + timedelta(seconds=ttl)), (user_agent or "")[:200],
        )
    return token, csrf_token


def _session_row(token_hash: str):
    return _auth.session(token_hash)


def _touch_session(token_hash: str, last_seen: str) -> None:
    parsed = _parse_ts(last_seen)
    if parsed and (datetime.now(UTC) - parsed).total_seconds() < LAST_SEEN_REFRESH_SECONDS:
        return
    # Best effort. Avoid tying up request threads during a re-rank or scan.
    try:
        _auth.touch_session(token_hash, now_iso())
    except sqlite3.OperationalError:
        return


def _revoke_session(token_hash: str) -> None:
    _auth.revoke_session(token_hash)


def _delete_session(token_hash: str) -> None:
    _auth.delete_session(token_hash)


def _revoke_sessions_for(user_id: str) -> int:
    with _auth.transaction() as con:
        return _auth.revoke_sessions(con, user_id)


def _revoke_other_sessions(user_id: str, keep_token_hash: str | None) -> int:
    with _auth.transaction() as con:
        return _auth.revoke_sessions(con, user_id, keep_token_hash or "")


def _rotate_csrf(token_hash: str) -> str | None:
    csrf_token = secrets.token_urlsafe(32)
    return csrf_token if _auth.set_csrf(token_hash, csrf_token) else None


def _session_for_request(request: Request) -> tuple[dict | None, dict | None, bool]:
    """Resolve the cookie into ``(session, public_user, invalid_cookie)``."""
    token = request.cookies.get(COOKIE_NAME, "")
    if not token:
        return None, None, False
    token_hash = _hash_token(token)
    row = _session_row(token_hash)
    if row is None:
        return None, None, True
    if row["revoked"] or _expired(row["expires_at"]):
        _delete_session(token_hash)
        return None, None, True
    if row["user_id"] is None:
        _touch_session(token_hash, row["last_seen_at"])
        return dict(row), None, False
    user = _get_user_by_id(row["user_id"])
    if user is None or not user["active"]:
        _revoke_session(token_hash)
        return None, None, True
    _touch_session(token_hash, row["last_seen_at"])
    return dict(row), _public_user(user), False


def _set_session_cookie(response: Response, token: str, max_age: int) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        path="/",
        secure=config.cookie_secure(),
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=config.cookie_secure()
    )
