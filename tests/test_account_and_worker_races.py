"""Deletion and worker restart races use disposable accounts and no provider calls."""

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_auth_events import _bootstrap_password, _full_app_client

from app import account_data, auth, config, runtime, store, tasks, tenancy
from app.auth import security
from tests.auth_helpers import csrf_of


@pytest.fixture
def member(client):
    password = _bootstrap_password("test-user")
    browser = _full_app_client("test-user", password)
    token = csrf_of(browser.get("/account").text)
    user = auth._get_user_by_username("test-user")["id"]
    yield browser, user, {"_csrf": token, "password": password, "confirm": "VERWIJDER"}
    browser.close()


def _delete(browser, form):
    return browser.post("/account/verwijderen", data=form, follow_redirects=False)


def test_claimed_job_blocks_removal_before_the_handler_acquires_its_lock(member):
    browser, owner, form = member
    task = tasks.enqueue("document", owner=owner)
    assert tasks.claim_next()["id"] == task
    assert _delete(browser, form).status_code == 409
    assert auth._get_user_by_id(owner)["active"]
    assert tasks.get(task, owner=owner)["status"] == "running"
    assert browser.get("/account", follow_redirects=False).status_code == 200
    tasks.finish(task)
    tasks.enqueue("document", owner=owner)
    assert _delete(browser, form).status_code == 303
    assert not tasks.claim_next()
    assert auth._get_user_by_id(owner) is None


def test_a_live_worker_in_another_process_blocks_removal_even_after_a_stale_heartbeat(member, tmp_path):
    browser, owner, form = member
    root = config.DATA_DIR / "users" / owner
    task_id = tasks.enqueue("fake-ai", owner=owner)
    script = """
import sys, time
from pathlib import Path
from app import ai_log, runtime, store, tasks
sync = Path(sys.argv[1])

@tasks.handler("fake-ai")
def work(task):
    (sync / "ready").touch()
    for _ in range(600):
        if (sync / "finish").exists():
            break
        time.sleep(0.02)
    else:
        raise RuntimeError("synchronization timeout")
    ai_log.record("fixture", "fake", [])
    store.record_usage(None, "fixture", 1, 2, 0)
    store.meta_set("finished", "yes")

assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
"""
    env = {
        **os.environ,
        "APP_DATA_DIR": str(config.DATA_DIR),
        "APP_RUNTIME_DIR": str(config.RUNTIME_DIR),
        "APP_SEED_DIR": str(config.SEED_DIR),
    }
    child = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)], env=env)
    try:
        until = time.monotonic() + 10
        while not (tmp_path / "ready").exists():
            assert child.poll() is None and time.monotonic() < until
            time.sleep(0.02)
        with store.connect() as con:
            con.execute("UPDATE tasks SET heartbeat_at='2001-01-01' WHERE id=?", (task_id,))
        assert tasks.recover_stale() == 1
        assert _delete(browser, form).status_code == 409
        assert auth._get_user_by_id(owner)["active"]
    finally:
        (tmp_path / "finish").touch()
        child.wait(timeout=15)
    assert child.returncode == 0
    assert list((root / "ai-log").glob("*.jsonl"))
    with tenancy.scope({"id": owner}):
        assert store.meta_get("finished") == "yes"
    assert _delete(browser, form).status_code == 303
    assert not root.exists()
    with store.connect() as con:
        for table in ("usage_log", "user_meta", "tasks"):
            assert not con.execute(f"SELECT 1 FROM {table} WHERE owner=?", (owner,)).fetchone()


def test_deletion_waits_for_request_activity_to_finish(member, monkeypatch):
    browser, owner, form = member
    entered, finish = threading.Event(), threading.Event()
    real = security.activity.record

    def record(*args):
        if args[2] == "/account":
            entered.set()
            assert finish.wait(5)
        real(*args)

    monkeypatch.setattr(security.activity, "record", record)
    with ThreadPoolExecutor(1) as pool:
        page = pool.submit(browser.get, "/account")
        try:
            assert entered.wait(5)
            assert _delete(browser, form).status_code == 409
            assert auth._get_user_by_id(owner)["active"]
        finally:
            finish.set()
        assert page.result().status_code == 200
    assert _delete(browser, form).status_code == 303
    assert not (config.DATA_DIR / "users" / owner).exists()


def test_request_cannot_recreate_an_account_erased_after_cookie_resolution(member, monkeypatch):
    browser, owner, _ = member
    resolve = security._session_for_request

    def race(request):
        result = resolve(request)
        with tenancy.scope({"id": owner}):
            account_data.delete_account()
        return result

    monkeypatch.setattr(security, "_session_for_request", race)
    response = browser.get("/account", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/login")
    assert not (config.DATA_DIR / "users" / owner).exists()


def test_self_removal_does_not_remove_the_last_admin(client):
    password = _bootstrap_password("admin")
    browser = _full_app_client("admin", password)
    token = csrf_of(browser.get("/account").text)
    form = {"_csrf": token, "password": password, "confirm": "VERWIJDER"}
    assert _delete(browser, form).status_code == 409
    assert auth._get_user_by_username("admin")["active"]
    assert browser.get("/account", follow_redirects=False).status_code == 200
    browser.close()


def test_restart_repairs_abandoned_work_only_for_the_exact_owner_job_and_kind(monkeypatch):
    for service, method in (
        (runtime.scheduler, "start"), (runtime.scheduler, "stop"),
        (tasks, "start_workers"), (tasks, "stop_workers"),
    ):
        monkeypatch.setattr(service, method, lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime.job_index, "model_available", lambda: False)
    store.meta_set("scan_status", "running")
    queued = [
        tasks.enqueue("scan", owner=None),
        tasks.enqueue("document", owner="a", payload={"job_id": 7, "kind": "both"}),
        tasks.enqueue("consolidate", owner="a"),
        tasks.enqueue("match", owner="b"),
    ]
    doc = json.dumps({"state": "running", "kind": "both", "stage": "queued"})
    for owner in ("a", "b"):
        with tenancy.scope({"id": owner}):
            store.meta_set("bootstrap_status", "running")
            store.meta_set("match_status", "running")
            store.meta_set("doc_status:7", doc)
            store.meta_set("doc_status:8", doc)
    with runtime.services("worker"):
        assert store.meta_get("scan_status") == "running"
    with store.connect() as con:
        assert [r["id"] for r in con.execute("SELECT id FROM tasks WHERE status='queued' ORDER BY id")] == queued
    for owner in ("a", "b"):
        with tenancy.scope({"id": owner}):
            assert store.meta_get("bootstrap_status") == ("running" if owner == "a" else "interrupted")
            assert store.meta_get("match_status") == ("running" if owner == "b" else "interrupted")
            assert json.loads(store.meta_get("doc_status:7"))["state"] == ("running" if owner == "a" else "error")
            assert json.loads(store.meta_get("doc_status:8"))["state"] == "error"
    with store.connect() as con:
        con.execute("UPDATE tasks SET status='error' WHERE id=?", (queued[0],))
    store.recover_interrupted_work()
    assert store.meta_get("scan_status") == "interrupted"


def test_login_cannot_recreate_a_deleted_users_session_or_activity(member, monkeypatch):
    from fastapi.testclient import TestClient

    from app import main
    from app.auth import routes
    from tests.auth_helpers import login

    browser, owner, form = member
    verify = routes.verify_password

    def interleave(password, encoded):
        valid = verify(password, encoded)
        assert _delete(browser, form).status_code == 303
        return valid

    monkeypatch.setattr(routes, "verify_password", interleave)
    anonymous = TestClient(main.app)
    try:
        assert login(anonymous, "test-user", form["password"]).status_code == 401
    finally:
        anonymous.close()
    with store.connect() as con:
        for table in ("auth_sessions", "auth_events"):
            assert not con.execute(f"SELECT 1 FROM {table} WHERE user_id=?", (owner,)).fetchone()


def test_recovery_during_submission_cannot_create_duplicate_document_requests(monkeypatch):
    from app.routers import studio
    from tests.factories import add_job

    job = add_job()
    enqueue = tasks.enqueue
    monkeypatch.setattr(studio, "ai_available", lambda: True)

    def restart(*args, **kwargs):
        store.recover_interrupted_work()
        return enqueue(*args, **kwargs)

    monkeypatch.setattr(tasks, "enqueue", restart)
    assert not studio._enqueue(job, "both")
    assert not studio._enqueue(job, "resume")
    assert studio._doc_status(job)["state"] == "running"
    assert len(tasks.list_for_owner(tenancy.user_id())) == 1


def test_task_and_initial_status_are_atomic_and_first_consolidation_choice_wins(monkeypatch):
    import sqlite3

    from app.routers import profile as routes

    monkeypatch.setattr(routes, "get_manager", lambda: object())
    monkeypatch.setattr(routes.profile, "seed_available", lambda: True)
    with store.connect() as con:
        con.execute("CREATE TRIGGER refuse BEFORE INSERT ON user_meta WHEN new.key='bootstrap_status' "
                    "BEGIN SELECT RAISE(FAIL,'refuse status'); END")
    with pytest.raises(sqlite3.IntegrityError):
        routes.profile_consolidate("0")
    assert not store.meta_get("consolidation_full")
    assert not tasks.list_for_owner(tenancy.user_id())
    with store.connect() as con:
        con.execute("DROP TRIGGER refuse")
    routes.profile_consolidate("1")
    store.recover_interrupted_work()
    tasks.enqueue("consolidate", owner=tenancy.user_id(), dedupe_key=f"consolidate:{tenancy.user_id()}",
                  pending={"consolidation_full": "0", "bootstrap_status": "running"})
    assert store.meta_get("consolidation_full") == "1"
    assert store.meta_get("bootstrap_status") == "running"
    assert len(tasks.list_for_owner(tenancy.user_id())) == 1


def test_only_an_administrator_is_sent_to_the_sources_page_after_a_failed_round(member):
    store.meta_set("scan_status", "error: partial")
    page = member[0].get("/jobs").text
    assert "Niet alle vacaturesites konden worden opgehaald" in page
    assert "Bekijk welke bronnen" not in page
    admin = _full_app_client("admin", _bootstrap_password("admin"))
    assert "Bekijk welke bronnen" in admin.get("/jobs").text
    admin.close()


def test_account_erasure_scrubs_sqlite_and_wal(member):
    browser, owner, form = member
    marker = b"unique-synthetic-erasure-fixture-545659"
    with tenancy.scope({"id": owner}):
        store.set_profile(marker.decode())
    with store.connect() as observer:
        observer.execute("PRAGMA wal_checkpoint(PASSIVE)")
        assert marker in config.DB_PATH.read_bytes()
        assert _delete(browser, form).status_code == 303
        assert all(marker not in path.read_bytes() for path in config.DB_PATH.parent.glob(config.DB_PATH.name + "*")
                   if path.is_file())


def test_checkpoint_survives_workspace_cleanup_error(member, monkeypatch, caplog):
    _, owner, _ = member
    marker = b"synthetic-erasure-on-ioerror"
    with tenancy.scope({"id": owner}), store.connect() as observer:
        config.workspace_dir().mkdir(parents=True, exist_ok=True)
        store.set_profile(marker.decode())
        observer.execute("PRAGMA wal_checkpoint(PASSIVE)")
        assert marker in config.DB_PATH.read_bytes()
        tries = []

        def stuck(path, ignore_errors=False):
            tries.append(ignore_errors)
            if not ignore_errors:
                raise OSError("fixture")

        monkeypatch.setattr(account_data.shutil, "rmtree", stuck)
        account_data.delete_account()  # the account is gone either way: no error page for the person
        assert tries == [False, True] and f"users/{owner}" in caplog.text  # tried again, then told the operator
        assert marker not in config.DB_PATH.read_bytes()
        assert marker not in config.DB_PATH.with_name("app.db-wal").read_bytes()
