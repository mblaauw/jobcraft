"""Local authentication: bootstrap."""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path

from .. import config
from ..config import env
from ..store import _auth
from .constants import (
    AUTH_SCHEMA,
    BOOTSTRAP_ACCOUNTS,
    BOOTSTRAP_FILE,
    DEFAULT_PASSWORD,
    DEFAULT_USERNAME,
    LEGACY_DISPLAY_NAME,
    LEGACY_USER_ID,
    ROLE_USER,
    log,
)
from .credentials import verify_password
from .timestamps import _iso
from .users import _get_user_by_id, _get_user_by_username, _insert_user

_bootstrap_credentials_lock = threading.Lock()


def _without_request_target(record: logging.LogRecord) -> bool:
    """Keep local uvicorn status lines without links, query strings or form input."""
    if not isinstance(record.args, tuple) or len(record.args) != 5:
        return False
    address, method, _, version, status = record.args
    record.args = address, method, "[private]", version, status
    return True


def _check_deployment() -> None:
    logging.getLogger("uvicorn.access").addFilter(_without_request_target)
    if not config.cookie_secure():
        if not config.APP_PASSWORD or config.APP_PASSWORD in (DEFAULT_PASSWORD, "replace-me"):
            log.warning("APP_PASSWORD uses the public local default. Bind to loopback only. "
                        "Set APP_COOKIE_SECURE=1 and a private password before exposing this server.")
        return
    proxy = env("FORWARDED_ALLOW_IPS")
    if proxy:
        try:
            if ip_address(proxy).is_unspecified:
                raise ValueError
        except ValueError:
            raise RuntimeError("FORWARDED_ALLOW_IPS must be one specific proxy IP address.") from None
    if config.APP_PASSWORD in (DEFAULT_PASSWORD, "replace-me"):
        raise RuntimeError("Replace the local default APP_PASSWORD before hosting Jobcraft.")


def _test_account_wanted() -> bool:
    """Production gets no automatic member account; existing ones are left alone."""
    return env("BOOTSTRAP_TEST_USER") == "1"


def bootstrap_accounts_file() -> Path:
    return Path(config.RUNTIME_DIR) / BOOTSTRAP_FILE


def _read_bootstrap_accounts() -> dict:
    path = bootstrap_accounts_file()
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    accounts = data.get("accounts") if isinstance(data, dict) else None
    return accounts if isinstance(accounts, dict) else {}


def _write_bootstrap_accounts(accounts: dict) -> None:
    """Write the one-time generated passwords atomically with mode 0600."""
    path = bootstrap_accounts_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and _read_bootstrap_accounts() == accounts:
        with suppress(OSError):
            os.chmod(path, 0o600)
        return
    payload = json.dumps({"accounts": accounts}, indent=2, sort_keys=True) + "\n"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    os.replace(temporary, path)
    os.chmod(path, 0o600)


def clear_bootstrap_password(user_id: str) -> None:
    """After first use or replacement, even a renamed account needs no handover."""
    with _bootstrap_credentials_lock:
        accounts = _read_bootstrap_accounts()
        changed = False
        for entry in accounts.values():
            if isinstance(entry, dict) and entry.get("id") == user_id and entry.get("password"):
                entry["password"] = None
                changed = True
        if changed:
            _write_bootstrap_accounts(accounts)


def _ensure_schema() -> None:
    _auth.ensure_schema(AUTH_SCHEMA, _iso(datetime.now(UTC) - timedelta(days=7)))


def _legacy_password(accounts: dict, username: str) -> str:
    """APP_PASSWORD, else the known local fallback. Behind HTTPS (APP_COOKIE_SECURE=1) the
    site is reachable by others, so a forgotten APP_PASSWORD gets a random one instead,
    handed over in the bootstrap file like the admin's."""
    chosen = getattr(config, "APP_PASSWORD", "") or ""
    if chosen:
        return chosen
    if not config.cookie_secure():
        return DEFAULT_PASSWORD
    password = secrets.token_urlsafe(18)
    accounts[username] = {"id": LEGACY_USER_ID, "role": ROLE_USER, "password": password}
    log.warning("auth bootstrap: APP_PASSWORD is empty on a hosted site; a random password is in %s", BOOTSTRAP_FILE)
    return password


def init_auth() -> None:
    """Create the auth tables and the bootstrap accounts. Idempotent.

    Existing accounts keep their password and role: rerunning never resets a
    credential. Newly generated passwords are stored once in
    ``RUNTIME_DIR/bootstrap-accounts.json`` (mode 0600) and never logged.
    """
    _check_deployment()
    legacy_username = (getattr(config, "APP_USER", "") or "").strip() or DEFAULT_USERNAME
    if legacy_username.casefold() in {name.casefold() for name, *_ in BOOTSTRAP_ACCOUNTS}:
        raise RuntimeError(
            "APP_USER is reserved for a new account; keep the existing account username."
        )
    _ensure_schema()
    accounts = _read_bootstrap_accounts()
    changed = False

    legacy = _get_user_by_id(LEGACY_USER_ID)
    if legacy and config.cookie_secure() and any(verify_password(pw, legacy["password_hash"]) for pw in (DEFAULT_PASSWORD, "replace-me")):
        raise RuntimeError("Change the existing owner's local default password on loopback before hosting Jobcraft.")
    if legacy is None:
        _insert_user(
            LEGACY_USER_ID,
            legacy_username,
            LEGACY_DISPLAY_NAME,
            ROLE_USER,
            _legacy_password(accounts, legacy_username),
        )
        changed = True  # a generated password goes to the bootstrap file
        log.info("auth bootstrap: local user %r created", legacy_username)
    elif legacy["username"] != legacy_username:
        # APP_USER moved: keep the login working without touching the password or role.
        if _get_user_by_username(legacy_username) is None:
            _auth.rename_user(LEGACY_USER_ID, legacy_username)
            log.info("auth bootstrap: local username now %r", legacy_username)

    for username, role, display_name in BOOTSTRAP_ACCOUNTS:
        existing = _get_user_by_username(username)
        if existing is None and role == ROLE_USER and not _test_account_wanted():
            continue
        if existing is None:
            password = secrets.token_urlsafe(18)
            user_id = str(uuid.uuid4())
            _insert_user(user_id, username, display_name, role, password)
            accounts[username] = {"id": user_id, "role": role, "password": password}
            changed = True
            log.info("auth bootstrap: account %r created", username)
        else:
            # Idempotent: never rewrite an existing password or role.
            entry = accounts.get(username)
            if not isinstance(entry, dict) or entry.get("id") != existing["id"]:
                accounts[username] = {
                    "id": existing["id"],
                    "role": existing["role"],
                    "password": None,
                }
                changed = True

    if changed or not bootstrap_accounts_file().exists():
        _write_bootstrap_accounts(accounts)
