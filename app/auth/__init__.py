"""Shared account primitives. Only the web application loads the HTTP layer."""
from .bootstrap import init_auth as init_auth
from .constants import COOKIE_NAME, CSRF_FIELD, CSRF_HEADER, ROLE_ADMIN, ROLE_USER
from .credentials import hash_password, verify_password
from .users import (
    _deactivate_without_losing_last_admin,
    _get_user_by_id,
    _get_user_by_username,
    _insert_user,
    _public_user,
)

__all__ = [
    "COOKIE_NAME",
    "CSRF_FIELD",
    "CSRF_HEADER",
    "ROLE_ADMIN",
    "ROLE_USER",
    "_deactivate_without_losing_last_admin",
    "_get_user_by_id",
    "_get_user_by_username",
    "_insert_user",
    "_public_user",
    "hash_password",
    "init_auth",
    "verify_password",
]


def __getattr__(name: str):
    if name in {"router", "users_deactivate"}:
        from . import invites, routes  # noqa: F401 - register invitation endpoints

        return getattr(routes, name)
    if name in {"middleware", "require_admin", "require_user", "safe_next", "csrf_input", "templates"}:
        from . import security

        return getattr(security, name)
    if name in {"_FAILURE_MAX", "_FAILURE_WINDOW_SECONDS", "_rate_limit_wait"}:
        from . import rate_limit

        return getattr(rate_limit, name)
    if name == "_hash_token":
        from .sessions import _hash_token

        return _hash_token
    raise AttributeError(name)
