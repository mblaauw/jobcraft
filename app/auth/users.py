"""Local authentication: users."""
from __future__ import annotations

from ..store import _auth
from ..util import now_iso
from .constants import ROLE_ADMIN, ROLE_USER, ROLES
from .credentials import hash_password


def _public_user(row) -> dict:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "role": row["role"] if row["role"] in ROLES else ROLE_USER,
    }


def _get_user_by_id(user_id: str):
    return _auth.user_by_id(user_id)


def _get_user_by_username(username: str):
    return _auth.user_by_username(username.strip()) if username else None


def _insert_user(user_id: str, username: str, display_name: str, role: str, password: str, transaction=None) -> None:
    with _auth.transaction(transaction) as con:
        _auth.insert_user(con, user_id, username, display_name, role, hash_password(password), now_iso())


def _set_password(user_id: str, password: str, expected_hash: str, keep_session: str) -> int | None:
    """A form opened before a reset cannot replace its credential or void its link."""
    with _auth.transaction() as con:
        if not _auth.replace_password(con, user_id, expected_hash, hash_password(password)):
            return None
        return _auth.revoke_sessions(con, user_id, keep_session)


def _set_active(user_id: str, active: bool) -> None:
    with _auth.transaction() as con:
        _auth.set_active(con, user_id, active)


def deactivation_problem(con, user_id: str) -> str | None:
    """Check inside the same immediate transaction as deactivation or removal."""
    target = _auth.account_status(con, user_id)
    if target is None:
        return "missing"
    if target["role"] == ROLE_ADMIN and target["active"] and not target["active_peer"]:
        return "last_admin"
    return None


def _deactivate_without_losing_last_admin(user_id: str) -> str | None:
    """Deactivate atomically; returns ``last_admin`` when that would leave none."""
    with _auth.transaction(immediate=True) as con:
        if problem := deactivation_problem(con, user_id):
            return problem
        _auth.set_active(con, user_id, False)
    return None


def _mark_login(user_id: str) -> None:
    _auth.mark_login(user_id, now_iso())


def _list_users() -> list:
    return _auth.list_users()


def _sessions_by_user() -> dict[str, list[str | None]]:
    """The user agent of every live session, per account: one query for the whole users page."""
    agents: dict[str, list[str | None]] = {}
    for row in _auth.session_agents(now_iso()):
        agents.setdefault(row["user_id"], []).append(row["user_agent"])
    return agents


def _session_count(user_id: str) -> int:
    return _auth.session_count(user_id, now_iso())
