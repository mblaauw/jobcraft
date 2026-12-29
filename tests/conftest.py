"""Shared isolation: no test may touch real data, seed material or the network."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION_ROOT = Path(tempfile.mkdtemp(prefix="jobcraft-tests-"))
DATA_ROOT = SESSION_ROOT / "data"
RUNTIME_ROOT = SESSION_ROOT / "runtime"
SEED_ROOT = SESSION_ROOT / "seed"

# These must be set before any test module imports app.config.
os.environ["APP_DATA_DIR"] = str(DATA_ROOT)
os.environ["APP_RUNTIME_DIR"] = str(RUNTIME_ROOT)
os.environ["APP_SEED_DIR"] = str(SEED_ROOT)
os.environ["APP_SKIP_LLM"] = "1"
os.environ["BOOTSTRAP_TEST_USER"] = "1"
os.environ["LLM_API_KEY"] = ""
os.environ["LLM_BASE_URL"] = ""
os.environ["RUNWARE_API_KEY"] = ""
os.environ["SYSTEMONE_API_KEY"] = ""
for setting in ("LLM_MAX_CALL_USD", "LLM_MAX_CALL_TOKENS", "SYSTEMONE_MAX_CALL_USD",
                "MATCH_DAILY_BUDGET_USD", "AI_DAILY_TOKEN_LIMIT", "SYSTEMONE_DAILY_LIMIT"):
    os.environ.pop(setting, None)

_REAL_DB = REPO_ROOT / "data" / "app.db"
_REAL_DB_STATE = (
    (_REAL_DB.stat().st_size, _REAL_DB.stat().st_mtime_ns) if _REAL_DB.exists() else None
)
_REAL_DATA_EXISTED = (REPO_ROOT / "data").exists()
_REAL_RUNTIME_EXISTED = (REPO_ROOT / ".runtime").exists()
_REAL_SEED_EXISTED = (REPO_ROOT / "seed").exists()

from app import config, docs, feedback, profile, sources, store, tenancy  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    """Point every module-level path at a disposable per-test instance."""
    root = tmp_path / "instance"
    data = root / "data"
    profile_dir = data / "profile"
    jobs_dir = data / "jobs"
    runtime = root / "runtime"
    seed = root / "seed"
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "DB_PATH", data / "app.db")
    monkeypatch.setattr(config, "PROFILE_DIR", profile_dir)
    monkeypatch.setattr(config, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(config, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(config, "SEED_DIR", seed)
    monkeypatch.setattr(profile, "PROFILE_FILE", profile_dir / "profile.md")
    monkeypatch.setattr(profile, "PREFERENCES_FILE", profile_dir / "preferences.json")
    monkeypatch.setattr(profile, "ANSWER_LOG_FILE", profile_dir / "answer-log.md")
    monkeypatch.setattr(profile, "INTERVIEW_PLAN_FILE", profile_dir / "interview-plan.md")
    monkeypatch.setattr(profile, "HISTORY_DIR", profile_dir / "history")
    monkeypatch.setattr(profile, "DRAFTS_DIR", profile_dir / "drafts")
    monkeypatch.setattr(feedback, "FEEDBACK_FILE", profile_dir / "feedback.json")
    monkeypatch.setattr(docs, "DOC_TEMPLATES_DIR", data / "templates")
    monkeypatch.setattr(docs, "CV_TEMPLATE", data / "templates" / "cv-template.docx")
    monkeypatch.setattr(docs, "IDENTITY_FILE", data / "templates" / "identity.json")
    monkeypatch.setattr(sources, "DATA_FILE", data / "sources.yaml")
    store.init_db()
    # Tests manipulate the disposable original account unless they deliberately
    # switch owners or exercise the unbound shared context with scope(None).
    with tenancy.legacy_scope():
        yield root


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """Fail fast if an adapter attempts a real socket; MockTransport still works."""
    import httpx

    def blocked(*args, **kwargs):
        raise RuntimeError("network disabled in tests")

    async def blocked_async(*args, **kwargs):
        raise RuntimeError("network disabled in tests")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked_async)


@pytest.fixture(scope="session", autouse=True)
def guard_real_workspace():
    yield
    if not _REAL_DATA_EXISTED:
        assert not (REPO_ROOT / "data").exists(), "tests created data/"
    if not _REAL_RUNTIME_EXISTED:
        assert not (REPO_ROOT / ".runtime").exists(), "tests created .runtime/"
    if not _REAL_SEED_EXISTED:
        assert not (REPO_ROOT / "seed").exists(), "tests created seed/"
    if _REAL_DB_STATE is not None and _REAL_DB.exists():
        current = (_REAL_DB.stat().st_size, _REAL_DB.stat().st_mtime_ns)
        assert current == _REAL_DB_STATE, "tests modified the real data/app.db"
    shutil.rmtree(SESSION_ROOT, ignore_errors=True)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from bs4 import BeautifulSoup
    from fastapi.testclient import TestClient

    from app import auth, feedback, geo, main, matching, ranking

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(config, "APP_USER", "test")
    monkeypatch.setattr(config, "APP_PASSWORD", "test-password")
    store.init_db()
    auth.init_auth()
    monkeypatch.setattr(matching, "current_digest", lambda: "test")
    monkeypatch.setattr(ranking, "queue_depth", lambda digest, **kwargs: 0)
    monkeypatch.setattr(
        feedback,
        "load",
        lambda: {"counts": {"up": 2, "down": 1}, "liked_keywords": [], "disliked_keywords": []},
    )
    monkeypatch.setattr(feedback, "rebuild", lambda: None)
    monkeypatch.setattr(ranking, "rerank_all", lambda: None)
    monkeypatch.setattr(
        geo, "home", lambda: {"label": "Amsterdam", "lat": 52.37, "lon": 4.9, "bike_minutes": 30, "transit_minutes": 35}
    )
    monkeypatch.setattr(
        geo,
        "times",
        lambda location, *args, **kwargs: {"transit_min": 99, "ebike_min": 99, "car_min": 60}
        if location == "far"
        else {"transit_min": None, "located": True},
    )
    # No lifespan: don't start the LLM client or initialise personal files.
    client = TestClient(main.app)
    token = BeautifulSoup(client.get("/login").text, "html.parser").select_one(
        'input[name="_csrf"]'
    )["value"]
    response = client.post(
        "/login",
        data={"username": "test", "password": "test-password", "_csrf": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    token = BeautifulSoup(client.get("/jobs").text, "html.parser").select_one(
        'input[name="_csrf"]'
    )["value"]
    client.headers["x-csrf-token"] = token
    yield client
    client.close()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    from app import job_index
    from tests.embedding_helpers import fake_embed

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "app.db")
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path / "runtime")
    store.init_db()
    monkeypatch.setattr(job_index, "model_available", lambda: True)
    monkeypatch.setattr(job_index, "embed", fake_embed)
    job_index._cache.clear()
    yield
    job_index._cache.clear()


@pytest.fixture()
def flow(client, monkeypatch):
    from app import ranking
    from app.routers import start as start_routes

    """The jobs-page fixture replaces ranking pieces; this flow needs the real rerank."""
    monkeypatch.setattr(ranking, "rerank_all", lambda *args, **kwargs: 0)
    monkeypatch.setattr(start_routes.feedback, "rebuild", lambda: None)
    return client


@pytest.fixture()
def two_accounts():
    from docx import Document
    from pypdf import PdfWriter

    from app import auth

    auth.init_auth()
    auth._insert_user("member", "member", "Lid", "user", "member-password-1")
    job_id, _ = store.upsert_job({
        "source_id": "test", "url": "https://example.test/1", "title": "Adviseur",
        "description": "Maak een advies.", "content_hash": "job",
    })
    for owner in ("legacy", "member"):
        with tenancy.scope({"id": owner}):
            folder = config.jobs_dir() / "application"
            folder.mkdir(parents=True)
            docx = folder / "resume-v1.docx"
            pdf = folder / "resume-v1.pdf"
            doc = Document()
            doc.add_paragraph(owner)
            doc.save(docx)
            with PdfWriter() as writer:
                writer.add_blank_page(width=200, height=300)
                writer.add_metadata({"/Title": owner})
                writer.write(pdf)
            store.add_document(
                job_id, "resume", 1, str(docx.relative_to(config.DATA_DIR)),
                str(pdf.relative_to(config.DATA_DIR)), "{}",
            )
            root = config.workspace_dir()
            (root / "templates" / ".cv-previews").mkdir(parents=True)
            (root / "templates" / ".cv-previews" / "pending.json").write_text("pending")
            (root / "templates" / "identity.json").write_text(owner)
    return config.DATA_DIR


@pytest.fixture()
def make_env(tmp_path, monkeypatch):
    from app import auth
    from app.auth import rate_limit
    from tests.auth_helpers import Env, _build_app

    def factory(app_user="owner", app_password="test-password", suffix="default"):
        root = tmp_path / suffix
        monkeypatch.setattr(config, "DATA_DIR", root / "data")
        monkeypatch.setattr(config, "DB_PATH", root / "data" / "app.db")
        monkeypatch.setattr(config, "RUNTIME_DIR", root / "runtime")
        monkeypatch.setattr(config, "APP_USER", app_user)
        monkeypatch.setattr(config, "APP_PASSWORD", app_password)
        monkeypatch.delenv("APP_COOKIE_SECURE", raising=False)
        monkeypatch.setattr(rate_limit, "_failures", {})
        auth.init_auth()
        return Env(_build_app(), root)

    return factory


@pytest.fixture()
def env(make_env):
    return make_env()


@pytest.fixture()
def known_provider_caps(monkeypatch):
    monkeypatch.setenv("LLM_MAX_CALL_USD", "0.05")
    monkeypatch.setenv("LLM_MAX_CALL_TOKENS", "4096")
    monkeypatch.setenv("SYSTEMONE_MAX_CALL_USD", "0.001")
