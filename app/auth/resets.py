"""One-use password changes. A reset is never a browser session."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import account_lifecycle
from ..store import _auth
from ..web import templates
from . import activity
from .bootstrap import clear_bootstrap_password
from .constants import ANONYMOUS_TTL_SECONDS, CSRF_FIELD, MIN_PASSWORD_LENGTH
from .credentials import hash_password
from .http import router
from .rate_limit import _clear_failures, _failure_key
from .security import csrf_token, current_user
from .sessions import _hash_token, _set_session_cookie
from .timestamps import _iso
from .users import _get_user_by_id
from .views import _password_problem, _start_anonymous_session


def _key(token: str) -> str:
    # Browser session keys are always bare hexadecimal SHA-256 digests.
    return "reset:" + _hash_token(token)


def issue_reset(user_id: str) -> str | None:
    """Replace the old password and all prior sessions, including earlier links."""
    token = secrets.token_urlsafe(32)
    locked = hash_password(secrets.token_urlsafe(32))
    with account_lifecycle.access(user_id), _auth.transaction(immediate=True) as con:
        if not _auth.set_active_password(con, user_id, locked):
            return None
        _auth.revoke_sessions(con, user_id)
        now = datetime.now(UTC)
        _auth.insert_session(con, _key(token), user_id, "", _iso(now), _iso(now + timedelta(hours=1)), None)
    clear_bootstrap_password(user_id)
    return token


def _owner(token: str) -> str | None:
    return _auth.active_session_owner(_key(token), _iso(datetime.now(UTC)))


def _consume(token: str, owner: str, password: str) -> bool:
    new_hash = hash_password(password)
    with _auth.transaction(immediate=True) as con:
        if not _auth.consume_active_session(con, _key(token), owner, _iso(datetime.now(UTC))):
            return False
        _auth.set_active_password(con, owner, new_hash)
        _auth.revoke_sessions(con, owner)
    return True


def _page(request: Request, token: str, error: str = "", status_code: int = 200):
    usable = bool(_owner(token))
    session, _ = _start_anonymous_session(request) if usable else (None, "")
    response = templates.TemplateResponse(
        request, "reset.html", {"usable": usable, "error": error, "min_length": MIN_PASSWORD_LENGTH},
        status_code=status_code if usable else 404,
    )
    if session:
        _set_session_cookie(response, session, ANONYMOUS_TTL_SECONDS)
    return response


@router.get("/wachtwoord-herstellen/{token}", response_class=HTMLResponse)
def reset_page(request: Request, token: str):
    if current_user(request):
        return RedirectResponse("/account", status_code=303)
    return _page(request, token)


@router.post("/wachtwoord-herstellen/{token}", response_class=HTMLResponse)
def reset_submit(
    request: Request,
    token: str,
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    csrf: str = Form("", alias=CSRF_FIELD),
):
    if current_user(request):
        return RedirectResponse("/account", status_code=303)
    owner = _owner(token)
    if not owner:
        return _page(request, token)
    if not csrf or not secrets.compare_digest(csrf.encode(), csrf_token(request).encode()):
        return _page(request, token, "Je sessie is verlopen. Probeer het opnieuw.", 403)
    problem = _password_problem(new_password, confirm_password, None)
    if problem:
        return _page(request, token, problem, 400)
    with account_lifecycle.access(owner):
        if not _consume(token, owner, new_password):
            return _page(request, token)
        activity.record(request, "password_changed", user_id=owner)
    if user := _get_user_by_id(owner):  # the wrong guesses before the reset must not keep the person out now
        _clear_failures(_failure_key(request, user["username"]))
    return RedirectResponse("/login?reset=1", status_code=303)
