"""SQL boundaries and ownership of authentication transactions."""

import ast
import inspect
import sqlite3

import pytest

from app import store
from app.auth import bootstrap, invites, resets, sessions, users
from app.store import _auth


@pytest.fixture(autouse=True)
def auth_tables():
    bootstrap._ensure_schema()


@pytest.mark.parametrize("module", [users, sessions, bootstrap, invites, resets])
def test_account_and_session_policy_use_store_operations(module):
    tree = ast.parse(inspect.getsource(module))
    raw = {"connect", "cursor", "execute", "executemany", "executescript"}
    assert not [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in raw
    ]


def test_new_account_and_session_borrow_the_callers_transaction(monkeypatch):
    monkeypatch.setattr(users, "hash_password", lambda password: "fixture-hash")
    with store.connect() as con:
        users._insert_user("member", "member", "Member", "user", "fixture", transaction=con)
        assert sessions._create_session("member", 60, expected_hash="wrong", transaction=con) is None
        token, _ = sessions._create_session("member", 60, expected_hash="fixture-hash", transaction=con)
        assert con.in_transaction
        con.rollback()
    assert users._get_user_by_id("member") is None
    assert sessions._session_row(sessions._hash_token(token)) is None


def test_failed_revocation_also_rolls_back_password_replacement(monkeypatch):
    monkeypatch.setattr(users, "hash_password", lambda password: f"fixture-{password}")
    users._insert_user("member", "member", "", "user", "old")
    token, _ = sessions._create_session("member", 60)
    sessions._create_session("member", 60)
    revoke = _auth.revoke_sessions

    def fail_after_revoking(con, user_id, keep):
        assert revoke(con, user_id, keep) == 1
        raise sqlite3.OperationalError("fixture failure")

    monkeypatch.setattr(_auth, "revoke_sessions", fail_after_revoking)
    with pytest.raises(sqlite3.OperationalError, match="fixture failure"):
        users._set_password("member", "new", "fixture-old", sessions._hash_token(token))
    assert users._get_user_by_id("member")["password_hash"] == "fixture-old"
    assert users._session_count("member") == 2


def test_last_admin_policy_ignores_inactive_peers_and_other_roles(monkeypatch):
    monkeypatch.setattr(users, "hash_password", lambda password: "fixture-hash")
    for user_id, role in (("primary", "admin"), ("secondary", "admin"), ("member", "user")):
        users._insert_user(user_id, user_id, user_id, role, "fixture")
    assert users._deactivate_without_losing_last_admin("secondary") is None
    assert users._deactivate_without_losing_last_admin("primary") == "last_admin"
    assert users._get_user_by_id("primary")["active"]
    assert users._deactivate_without_losing_last_admin("unknown") == "missing"


def test_session_touch_is_still_best_effort(monkeypatch):
    attempts = []

    def busy(token_hash, at):
        attempts.append(token_hash)
        raise sqlite3.OperationalError("busy")

    monkeypatch.setattr(_auth, "touch_session", busy)
    sessions._touch_session("recent", sessions.now_iso())
    sessions._touch_session("stale", "2000-01-01T00:00:00+00:00")
    assert attempts == ["stale"]


def test_revoking_sessions_preserves_other_accounts_and_uses_token_digests():
    first, _ = sessions._create_session("first", 300, "a")
    sessions._create_session("first", 300, "b")
    sessions._create_session("other", 300, "c")
    assert sessions._session_row(first) is None
    assert sessions._revoke_other_sessions("first", sessions._hash_token(first)) == 1
    assert users._sessions_by_user() == {"first": ["a"], "other": ["c"]}
    assert sessions._revoke_sessions_for("first") == 1
    assert sessions._revoke_sessions_for("first") == 0
    assert users._sessions_by_user() == {"other": ["c"]}


def test_bootstrap_cleanup_only_removes_sessions_expired_for_a_week():
    day = 24 * 3600
    tokens = [sessions._create_session("member", seconds)[0] for seconds in (-8 * day, -day, day)]
    bootstrap._ensure_schema()
    assert [sessions._session_row(sessions._hash_token(token)) is not None for token in tokens] == [False, True, True]


def test_invitation_consumption_joins_the_account_transaction():
    token = invites.create_invite()
    with store.connect() as con:
        assert invites.consume_invite(token, con)
        assert not invites.consume_invite(token, con)
        con.rollback()
    assert invites.invite_open(token)
    assert invites.consume_invite(token) and not invites.invite_open(token)


def test_failed_reset_issuance_preserves_previous_login(monkeypatch):
    monkeypatch.setattr(users, "hash_password", lambda password: "fixture-old")
    monkeypatch.setattr(resets, "hash_password", lambda password: "fixture-locked")
    users._insert_user("member", "member", "", "user", "fixture")
    sessions._create_session("member", 300)
    original = _auth.insert_session

    def fail_after_insert(*args):
        original(*args)
        raise sqlite3.OperationalError("fixture failure")

    monkeypatch.setattr(_auth, "insert_session", fail_after_insert)
    with pytest.raises(sqlite3.OperationalError, match="fixture failure"):
        resets.issue_reset("member")
    assert users._get_user_by_id("member")["password_hash"] == "fixture-old"
    assert users._session_count("member") == 1


def test_failed_password_update_keeps_the_reset_link_usable(monkeypatch):
    monkeypatch.setattr(users, "hash_password", lambda password: "fixture-old")
    monkeypatch.setattr(resets, "hash_password", lambda password: "fixture-locked")
    users._insert_user("member", "member", "", "user", "fixture")
    token = resets.issue_reset("member")
    monkeypatch.setattr(resets, "hash_password", lambda password: "fixture-new")

    def fail_revocation(*args):
        raise sqlite3.OperationalError("fixture failure")

    with monkeypatch.context() as patch:
        patch.setattr(_auth, "revoke_sessions", fail_revocation)
        with pytest.raises(sqlite3.OperationalError, match="fixture failure"):
            resets._consume(token, "member", "fixture")
    assert resets._owner(token) == "member"
    assert users._get_user_by_id("member")["password_hash"] == "fixture-locked"
    assert resets._consume(token, "member", "fixture")
    assert users._get_user_by_id("member")["password_hash"] == "fixture-new"
    assert not resets._owner(token)
