"""Local auth contracts: tmp database, no LLM runtime, no personal data.

The tests mount ``auth.middleware`` and ``auth.router`` on a throwaway FastAPI app
so ``app.main`` (and the OpenCode runtime) stays out of the picture.
"""

from __future__ import annotations

import json
import re
import sqlite3

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.testclient import TestClient

from app import auth


def _db(env) -> sqlite3.Connection:
    con = sqlite3.connect(env.root / "data" / "app.db")
    con.row_factory = sqlite3.Row
    return con


def csrf_of(html: str) -> str:
    match = re.search(r'name="_csrf" value="([^"]+)"', html)
    assert match, "no CSRF field in page"
    return match.group(1)


def login(client: TestClient, username: str, password: str, next_url: str = ""):
    token = csrf_of(client.get("/login").text)
    data = {"username": username, "password": password, "_csrf": token}
    if next_url:
        data["next"] = next_url
    return client.post("/login", data=data, follow_redirects=False)


def user_id(env, username: str) -> str:
    with _db(env) as con:
        return con.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()["id"]


def generated_password(html: str) -> str:
    match = re.search(r'<pre class="doc" tabindex="0">([^<]+)</pre>', html)
    assert match, "no generated password on the page"
    return match.group(1).strip()


class Env:
    def __init__(self, app: FastAPI, root):
        self.app = app
        self.root = root
        self.client = TestClient(app)

    @property
    def bootstrap_path(self):
        return self.root / "runtime" / "bootstrap-accounts.json"

    def password(self, username: str) -> str:
        accounts = json.loads(self.bootstrap_path.read_text("utf-8"))["accounts"]
        return accounts[username]["password"]

    def other_client(self) -> TestClient:
        return TestClient(self.app)


def _build_app() -> FastAPI:
    app = FastAPI()
    app.middleware("http")(auth.middleware)
    app.include_router(auth.router)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        user = auth.require_user(request)
        return HTMLResponse(f"dashboard:{user['username']}:{user['role']}")

    @app.get("/api/ping")
    def api_ping(request: Request):
        auth.require_user(request)
        return JSONResponse({"ok": True})

    @app.post("/api/echo")
    def api_echo(request: Request):
        auth.require_user(request)
        return JSONResponse({"ok": True})

    @app.post("/api/form")
    def api_form(request: Request, text: str = Form("")):
        auth.require_user(request)
        return JSONResponse({"text": text})

    @app.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True})

    @app.post("/_test/last-admin-guard", response_class=HTMLResponse)
    def last_admin_guard(request: Request):
        # Exercises the "never remove the last active admin" branch, which the real
        # routes cannot reach while the acting admin is themselves active.
        request.state.user = {
            "id": "actor",
            "username": "actor",
            "display_name": "Actor",
            "role": auth.ROLE_ADMIN,
        }
        return auth.users_deactivate(request, "last-admin", bevestig="1")

    return app
