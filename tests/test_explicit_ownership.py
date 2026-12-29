"""A missing owner must never turn a shared operation into original-account work."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import (
    background_work,
    config,
    cv_ai,
    errors,
    notifications,
    profile,
    runtime,
    store,
    tasks,
    tenancy,
    workspace,
)
from app.auth import security

MEMBER = {"id": "member", "username": "fixture", "display_name": "Member", "role": "user"}


def test_shared_work_cannot_read_or_change_original_account():
    with tenancy.legacy_scope():
        store.meta_set("private", "original")
        assert tenancy.display_name() == "Owner"
    with tenancy.scope(None):
        assert tenancy.current() is None
        store.meta_set("scan_status", "done")
        assert store.meta_get("scan_status") == "done"
        for access in (
            tenancy.user_id, tenancy.display_name, config.workspace_dir, config.profile_dir,
            config.jobs_dir, config.seed_dir, config.seed_files, workspace.current,
            profile.read_profile, profile.ensure_dirs, store.usage_total,
            lambda: config.user_path(profile.PROFILE_FILE),
            lambda: store.meta_get("private"),
            lambda: store.meta_set("private", "wrong"),
            lambda: store.list_documents(1),
        ):
            with pytest.raises(RuntimeError, match="explicit account scope"):
                access()
        with tenancy.legacy_scope():
            assert store.meta_get("private") == "original"
            assert config.workspace_dir() == config.DATA_DIR
        assert tenancy.current() is None


@pytest.mark.parametrize("owner", [None, "", " ", ".", "..", "../member", "/absolute", "a\\b"])
def test_missing_or_invalid_account_id_does_not_change_the_callers_scope(owner):
    with tenancy.scope(MEMBER):
        with pytest.raises(ValueError, match="Invalid account"), tenancy.scope({"id": owner}):
            pytest.fail("invalid owner accepted")
        assert tenancy.user_id() == MEMBER["id"]


def test_new_thread_has_no_default_owner_and_capture_restores_the_pool_context():
    with tenancy.scope(MEMBER):
        store.meta_set("thread", "only me")
        read = tenancy.capture(lambda: (tenancy.user_id(), store.meta_get("thread")))
    with tenancy.scope(None), ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(RuntimeError, match="explicit account scope"):
            pool.submit(store.meta_get, "thread").result()
        assert pool.submit(read).result() == (MEMBER["id"], "only me")
        assert pool.submit(tenancy.current).result() is None


def test_unowned_task_fails_instead_of_writing_to_the_original_account(monkeypatch):
    monkeypatch.setitem(tasks._HANDLERS, "shared", lambda task: store.meta_set("private", "wrong"))
    task_id = tasks.enqueue("shared", owner=None)
    with tenancy.scope(MEMBER):
        assert tasks.run_one()
        assert tenancy.user_id() == MEMBER["id"]
        assert store.meta_get("private") is None
    assert tasks.get(task_id)["status"] == "error"
    with tenancy.legacy_scope():
        assert store.meta_get("private") is None


def test_startup_binds_only_original_workspace_initialization(monkeypatch):
    calls = []

    def observe(label):
        def record(*args, **kwargs):
            calls.append((label, tenancy.user_id() if tenancy.current() else None))
        return record

    monkeypatch.setattr(config, "APP_SKIP_LLM", True)
    monkeypatch.setattr(runtime.auth, "init_auth", observe("auth"))
    monkeypatch.setattr(runtime.sources, "ensure_sources_file", observe("sources"))
    monkeypatch.setattr(runtime.sources, "load_sources", lambda: [])
    monkeypatch.setattr(runtime.profile, "ensure_dirs", observe("profile"))
    monkeypatch.setattr(runtime.interview_state, "ensure_state", observe("interview"))
    monkeypatch.setattr(runtime.docs, "ensure_templates", observe("templates"))
    monkeypatch.setattr(tasks, "start_workers", observe("worker"))
    monkeypatch.setattr(tasks, "stop_workers", observe("stop-worker"))
    monkeypatch.setattr(runtime.scheduler, "start", observe("scheduler"))
    monkeypatch.setattr(runtime.scheduler, "stop", observe("stop-scheduler"))
    monkeypatch.setattr(runtime.job_index, "model_available", lambda: False)
    with tenancy.scope(MEMBER):
        with runtime.services("worker"):
            assert tenancy.current() is None
        assert tenancy.user_id() == MEMBER["id"]
    assert dict(calls) == {
        "auth": None, "sources": None, "profile": tenancy.LEGACY_ID, "interview": tenancy.LEGACY_ID,
        "templates": tenancy.LEGACY_ID, "worker": None, "scheduler": None,
        "stop-worker": None, "stop-scheduler": None,
    }


@pytest.fixture
def browser(monkeypatch):
    app = FastAPI()
    app.middleware("http")(security.middleware)
    errors.install(app)

    def session(request):
        if request.headers.get("x-member"):
            return {"csrf_token": "fixture"}, MEMBER, False
        return None, None, False

    monkeypatch.setattr(security, "_session_for_request", session)

    @app.get("/login")
    @app.get("/uitnodiging/example")
    def public():
        return {"owner": tenancy.user_id() if tenancy.current() else None}

    @app.get("/broken")
    def broken():
        raise RuntimeError("synthetic crash")

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.mark.parametrize("url", ["/login", "/uitnodiging/example"])
def test_public_requests_clear_ambient_context_and_bind_a_signed_in_visitor(browser, url):
    assert browser.get(url).json() == {"owner": None}
    assert browser.get(url, headers={"x-member": "yes"}).json() == {"owner": MEMBER["id"]}


def test_csrf_rejection_renders_only_the_signed_in_accounts_badges(browser, monkeypatch):
    observed = []

    def badge():
        observed.append(tenancy.user_id())
        return 2

    monkeypatch.setattr(notifications, "badge_count", badge)
    monkeypatch.setattr(cv_ai, "open_count", badge)
    response = browser.post("/action", headers={"x-member": "yes", "accept": "text/html"})
    assert response.status_code == 403
    assert "Je sessie is verlopen" in response.text and "nav-badge" in response.text
    assert observed == [MEMBER["id"], MEMBER["id"]]


@pytest.mark.parametrize("ambient", [None, {"id": "another-account"}])
def test_outer_crash_page_skips_owner_queries_after_auth_scope_ends(browser, monkeypatch, ambient):
    observed = []

    def unexpected():
        observed.append(tenancy.current())
        return 1

    monkeypatch.setattr(notifications, "badge_count", unexpected)
    monkeypatch.setattr(cv_ai, "open_count", unexpected)
    monkeypatch.setattr(background_work, "overview", unexpected)
    with tenancy.scope(ambient):
        response = browser.get("/broken", headers={"x-member": "yes", "accept": "text/html"})
    assert response.status_code == 500
    assert "Er ging aan onze kant iets mis" in response.text
    assert "nav-badge" not in response.text and not observed


def test_quality_report_projects_stale_feedback_as_selected_owner(capsys):
    from scripts import matching_quality
    from tests.factories import add_job

    with tenancy.scope(MEMBER):
        job = add_job()
        store.update_job_match(job, 90, "old", "old-digest")
        store.set_rank_scores({job: 82})
        store.set_job_vote(job, 1)
    with tenancy.scope(None):
        matching_quality.judged_report(MEMBER["id"], "new-digest", "new-signals")
        assert "judged by the person: 1 (1 good" in capsys.readouterr().out
        with pytest.raises(RuntimeError):
            tenancy.user_id()
