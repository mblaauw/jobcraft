"""Friendly error pages for browser navigation; API and script callers keep JSON."""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from starlette.exceptions import HTTPException

from . import config, runtime
from .web import templates

log = logging.getLogger("jobcraft")

HEADINGS = {
    400: "Dat lukte niet",
    401: "Log eerst in",
    403: "Hier heb je geen toegang toe",
    404: "Deze pagina bestaat niet",
    409: "Er is eerst iets anders nodig",
    413: "Dit bestand is te groot",
}
GENERIC = {
    404: "De vacature of pagina is er niet meer, of de link klopt niet.",
    500: "Er ging aan onze kant iets mis. Probeer het zo nog eens.",
}


def _wants_page(request: Request) -> bool:
    path = request.url.path
    if path == "/api" or path.startswith("/api/"):
        return False
    return "text/html" in request.headers.get("accept", "")


def _page(request: Request, status_code: int, detail: str | None, headers=None) -> HTMLResponse:
    # Messages written for people end in a full stop; bare internal codes never reach them.
    message = detail if detail and detail.endswith(".") and status_code != 404 else None
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "heading": HEADINGS.get(status_code, "Er ging iets mis"),
            "message": message or GENERIC.get(status_code, GENERIC[500]),
            # Only the account pages refuse with something the account page solves.
            "action_url": "/account" if status_code == 409 and request.url.path.startswith("/account") else "",
            "action_label": "Naar je account",
        },
        status_code=status_code,
        headers=headers,
    )


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
    ),
}


async def security_headers(request: Request, call_next):
    secure = config.cookie_secure()
    if secure and request.headers.get("x-forwarded-proto") == "http":
        # A login over plain http would expose the password and could never keep its cookie.
        prefix = request.headers.get("x-forwarded-prefix", "").rstrip("/")
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(
            f"https://{request.url.netloc}{prefix}{request.url.path}{query}", status_code=308
        )
    response = await call_next(request)
    if secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if request.url.path.startswith("/static/fonts/"):
        response.headers.setdefault("Cache-Control", "public, max-age=604800")
    elif request.url.path.startswith("/static/"):
        version = request.query_params.get("v")
        cache = "public, max-age=604800, immutable" if version and version == templates.env.globals["asset_version"] else "no-cache"
        response.headers.setdefault("Cache-Control", cache)
    return response


def install(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def friendly_http_error(request: Request, exc: HTTPException):
        if exc.status_code < 400 or not _wants_page(request):
            return await http_exception_handler(request, exc)
        return _page(request, exc.status_code, str(exc.detail), exc.headers)

    @app.exception_handler(runtime.AIUnavailable)
    async def unavailable(request: Request, exc: runtime.AIUnavailable):
        return await friendly_http_error(request, HTTPException(status_code=503, detail=str(exc)))

    @app.exception_handler(RequestValidationError)
    async def friendly_bad_request(request: Request, exc: RequestValidationError):
        if not _wants_page(request):
            return await request_validation_exception_handler(request, exc)
        return _page(request, 400, "Dit adres of formulier klopt niet helemaal. Ga terug en probeer het opnieuw.")

    @app.exception_handler(Exception)
    async def friendly_crash(request: Request, exc: Exception):
        log.exception("unhandled error on %s", getattr(request.scope.get("route"), "path", ""), exc_info=exc)
        if _wants_page(request):
            return _page(request, 500, None)
        return PlainTextResponse("Interne fout.", status_code=500)
