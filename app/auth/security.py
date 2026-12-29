"""Local authentication: security."""
from __future__ import annotations

import re
import secrets
import time
from contextlib import contextmanager
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from markupsafe import Markup, escape
from starlette.concurrency import run_in_threadpool

from .. import account_lifecycle, activity, tenancy
from ..store.connection import request_connections
from ..web import templates
from .constants import COOKIE_NAME, CSRF_FIELD, CSRF_HEADER, PUBLIC_PATHS, ROLE_ADMIN, SAFE_METHODS
from .sessions import _clear_session_cookie, _session_for_request, _session_row
from .timestamps import _expired

LINK_PATHS = ("/uitnodiging/", "/wachtwoord-herstellen/")


def csrf_token(request: Request) -> str:
    return getattr(request.state, "csrf_token", "") or ""



def csrf_input(request: Request) -> Markup:
    """Hidden CSRF field for every unsafe form; registered as a Jinja global."""
    token = csrf_token(request)
    if not token:
        return Markup("")
    return Markup(f'<input type="hidden" name="{CSRF_FIELD}" value="{escape(token)}">')



CV_UPLOAD_PATHS = {"/start/cv", "/profile/cv/inlezen"}
CV_UPLOAD_BYTES = 8 * 1024 * 1024


async def _request_body(request: Request, limit: int = 256 * 1024) -> bytes | None:
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        length = 0
    if length > limit:
        return None
    try:
        if length:
            body = await request.body()
        else:  # no length given (chunked): read in pieces and stop at the limit, never all of it
            body = b""
            async for chunk in request.stream():
                body += chunk
                if len(body) > limit:
                    return None
            request._body = body  # starlette's own cache, so the route can still read the form
    except Exception:
        return None
    return body if len(body) <= limit else None



async def _csrf_from_request(request: Request) -> str | None:
    """Accept the token from the X-CSRF-Token header or a ``_csrf`` form field."""
    header = request.headers.get(CSRF_HEADER)
    if header:
        return header
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type == "application/x-www-form-urlencoded":
        body = await _request_body(request)
        if body is None:
            return None
        values = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
        candidates = values.get(CSRF_FIELD) or []
        return candidates[0] if candidates else None
    if content_type == "multipart/form-data":
        # Above the 5 MB the upload pages allow, so they can say so themselves.
        limit = CV_UPLOAD_BYTES if request.url.path in CV_UPLOAD_PATHS else 256 * 1024
        body = await _request_body(request, limit=limit)
        if body is None:
            return None
        match = re.search(rb'name="' + CSRF_FIELD.encode("ascii") + rb'"\r\n\r\n([^\r\n]*)', body)
        return match.group(1).decode("utf-8", "replace") if match else None
    return None



async def _csrf_matches(request: Request, session: dict | None) -> bool:
    if not session:
        return False
    expected = session.get("csrf_token") or ""
    provided = await _csrf_from_request(request)
    if not expected or not provided:
        return False
    return secrets.compare_digest(provided.encode(), expected.encode())



def current_user(request: Request) -> dict | None:
    return getattr(request.state, "user", None)



def safe_next(value: str | None) -> str:
    """Return the value only when it is a local, non-login path; otherwise ``""``."""
    if not value:
        return ""
    target = str(value)
    if target != target.strip() or len(target) > 512:
        return ""
    if target.startswith("//") or "\\" in target or any(ord(char) < 32 for char in target):
        return ""
    try:
        parts = urlsplit(target)
    except ValueError:
        return ""
    if parts.scheme or parts.netloc or not parts.path.startswith("/"):
        return ""
    if parts.path in ("/login", "/logout") or parts.path.startswith(LINK_PATHS):
        return ""
    return target



def _wants_json(request: Request) -> bool:
    """A script asking, not a person: it needs "not signed in" as an answer it can tell
    apart from success, which a redirect to the login page is not."""
    path = request.url.path
    return path == "/api" or path.startswith("/api/") or request.headers.get("accept", "").startswith("application/json")



def _reject(request: Request, status_code: int, message: str, headers: dict | None = None):
    if _wants_json(request):
        return JSONResponse({"detail": message}, status_code=status_code, headers=headers)
    if "text/html" in request.headers.get("accept", ""):
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "heading": "Dat lukte niet",
                "message": message if status_code == 409 else "Je sessie is verlopen of deze pagina stond te lang open. Ververs de pagina en probeer het opnieuw.",
                "action_url": "",
                "action_label": "",
            },
            status_code=status_code,
            headers=headers,
        )
    return Response(
        message, status_code=status_code, media_type="text/plain; charset=utf-8", headers=headers
    )



def _login_url(target: str) -> str:
    return "/login" + (f"?{urlencode({'next': target})}" if target else "")



def _after_login(request: Request) -> str:
    """Where to land after signing in again: the page asked for, or for a form that was being
    sent, the page that form was on. A form's own address only answers POST."""
    if request.method in ("GET", "HEAD"):
        return str(request.url.path) + (f"?{request.url.query}" if request.url.query else "")
    referer = urlsplit(request.headers.get("referer", ""))
    if referer.netloc and referer.netloc != request.url.netloc:
        return ""
    return referer.path + (f"?{referer.query}" if referer.query else "") if referer.path else ""



def _login_redirect(request: Request) -> RedirectResponse:
    url = _login_url(safe_next(_after_login(request)))
    if request.method not in SAFE_METHODS and "text/html" in request.headers.get("accept", ""):
        url += ("&" if "?" in url else "?") + "expired=1"
    return RedirectResponse(url=url, status_code=303)



def _unauthenticated(request: Request) -> HTTPException:
    if _wants_json(request):
        return HTTPException(status_code=401, detail="Niet ingelogd.")
    return HTTPException(status_code=303, headers={"Location": _login_url(safe_next(_after_login(request)))})



def require_user(request: Request) -> dict:
    user = current_user(request)
    if user is None:
        raise _unauthenticated(request)
    # Protect every vacancy and document route before SQLite binds a signed row ID.
    for key in ("job_id", "document_id"):
        raw = request.path_params.get(key)
        if raw is not None and (not raw.isascii() or not raw.isdigit() or len(raw) > 19 or not 1 <= int(raw) < 2**63):
            raise HTTPException(status_code=404, detail="De vacature of het document bestaat niet.")
    return user



def require_admin(request: Request) -> dict:
    user = require_user(request)
    if user.get("role") != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Alleen beheerders hebben toegang.")
    return user



@contextmanager
def _scope(user: dict | None):
    with tenancy.scope(user):
        yield



def _uncached(response):
    # A second account on the same browser must not receive cached private pages
    # or credentials from a previous login (including one-time password screens).
    response.headers["Cache-Control"] = "no-store"
    return response



async def middleware(request: Request, call_next):
    """Resolve the session, publish request state and reject anonymous/unsafe calls."""
    if request.url.path.startswith("/static/") and request.method in ("GET", "HEAD"):
        return await call_next(request)
    with request_connections():
        return await _authenticated(request, call_next)


async def _authenticated(request, call_next):
    session, user, invalid = await run_in_threadpool(_session_for_request, request)
    deleting = request.method == "POST" and request.url.path == "/account/verwijderen"
    owner = user["id"] if user and not deleting else None
    try:
        with account_lifecycle.access(owner):
            # Deletion may have completed between resolving the session and taking the lock.
            if owner and owner != tenancy.LEGACY_ID and session and session.get("token_hash"):
                current = await run_in_threadpool(_session_row, session["token_hash"])
                if current is None or current["revoked"] or _expired(current["expires_at"]):
                    session, user, invalid = None, None, True
            return await _serve(request, call_next, session, user, invalid)
    except account_lifecycle.AccountBusy as exc:
        return _uncached(_reject(request, 409, str(exc)))


async def _serve(request: Request, call_next, session, user, invalid):
    request.state.user = user
    request.state.session_expires = session.get("expires_at") if user and session else None
    request.state.csrf_token = (session or {}).get("csrf_token")
    request.state.auth_session_id = (session or {}).get("token_hash")
    request.state.anonymous_session = bool(session) and user is None
    # Public pages and CSRF errors also render the signed-in navigation. Anonymous
    # requests must clear any context inherited from the caller.
    with _scope(user):
        return await _dispatch(request, call_next, session, user, invalid)


async def _dispatch(request: Request, call_next, session, user, invalid):
    account_link = request.url.path.startswith(LINK_PATHS)
    if request.url.path in PUBLIC_PATHS or account_link or request.url.path.startswith("/static/"):
        response = await call_next(request)
        if invalid and not any(
            header.startswith(f"{COOKIE_NAME}=")
            for header in response.headers.getlist("set-cookie")
        ):
            _clear_session_cookie(response)
        if account_link:
            response.headers["Referrer-Policy"] = "no-referrer"
        return _uncached(response) if account_link or request.url.path == "/login" else response

    if user is None:
        response = (
            _reject(request, 401, "Niet ingelogd.")
            if _wants_json(request)
            else _login_redirect(request)
        )
        if invalid:
            _clear_session_cookie(response)
        return _uncached(response)

    if request.method not in SAFE_METHODS and not await _csrf_matches(request, session):
        return _uncached(_reject(request, 403, "CSRF-token ontbreekt of is ongeldig."))

    started = time.monotonic()
    response = await call_next(request)
    route = getattr(request.scope.get("route"), "path", "")
    if route == "/account/verwijderen":
        # A second deletion request could finish after the workspace has gone.
        if response.status_code == 303:
            await run_in_threadpool(activity.forget, user["id"])
    elif route:  # which part of the app was used, never the address or what was typed
        await run_in_threadpool(
            activity.record,
            user["id"], request.method, route, request.url.path, response.status_code,
            int((time.monotonic() - started) * 1000),
        )
    return _uncached(response)

