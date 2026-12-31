"""Operations regressions against isolated workspaces and the real queue dispatcher."""

import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import (
    ai_log,
    application_plan,
    config,
    profile,
    runtime,
    scheduler,
    store,
    tasks,
    tenancy,
    workflows,
)
from tests.test_jobs_page import add_job, soup
from tests.test_studio import PROFILE, _plan


@pytest.mark.parametrize("setting", [None, "0", "true"])
def test_ai_log_defaults_to_metadata_even_on_provider_error(monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("AI_LOG_CONTENT", raising=False)
    else:
        monkeypatch.setenv("AI_LOG_CONTENT", setting)
    usage = {"input_tokens": 23, "output_tokens": 7, "cost_usd": 0.015}
    ai_log.record(
        "writer", "model", [{"role": "user", "content": "private request"}], "private answer",
        error="provider quoted private request", ref="private reference", usage=usage, duration_ms=75,
    )
    raw = next((config.DATA_DIR / "ai-log").glob("*.jsonl")).read_text()
    assert "private" not in raw
    row = json.loads(raw)
    assert not {"input", "output", "ref"} & row.keys()
    assert usage.items() <= row.items()
    assert row["agent"] == "writer" and row["model"] == "model" and row["duration_ms"] == 75
    assert ai_log.recent()[0]["error"]


def test_disclosures_follow_configuration_and_the_actual_record(client, monkeypatch):
    from test_auth_events import _bootstrap_password, _full_app_client

    monkeypatch.delenv("AI_LOG_CONTENT", raising=False)
    monkeypatch.setenv("AI_LOG_DAYS", "7")
    monkeypatch.setenv("ACTIVITY_LOG_DAYS", "11")
    monkeypatch.setenv("AUTH_LOG_DAYS", "13")
    admin = _full_app_client("admin", _bootstrap_password("admin"))
    ai_log.record("writer", "model", [], "private")
    row = ai_log.recent()[0]
    account = client.get("/account").text
    assert "gebruiksgegevens 7 dagen" in account and "niet op in dit logboek" in account
    assert "11 dagen bij" in account and "13 dagen het moment" in account
    assert "alleen gebruiksgegevens" in admin.get("/admin/ai?tab=logboek").text
    monkeypatch.setenv("AI_LOG_CONTENT", "1")
    assert "Diagnose staat aan" in client.get("/account").text
    assert "Diagnose staat aan" in admin.get("/admin/ai?tab=logboek").text
    page = admin.get(f"/admin/ai/log/{row['owner']}/{row['day']}/{row['offset']}").text
    assert "alleen gebruiksgegevens bewaard" in page and "private" not in page


def test_scheduler_expires_both_log_types_without_writes(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "_last_prune_day", None)
    monkeypatch.setenv("ACTIVITY_LOG_DAYS", "3")
    monkeypatch.setenv("AI_LOG_DAYS", "1")
    root = config.DATA_DIR
    dormant = root / "users" / "dormant"
    for workspace in (root, dormant):
        for name in ("activity", "ai-log"):
            directory = workspace / name
            directory.mkdir(parents=True)
            for day in ("2026-01-01", "2026-01-03", "2026-01-05", "000-keep"):
                (directory / f"{day}.jsonl").write_text("{}")
    external = tmp_path / "outside" / "activity"
    external.mkdir(parents=True)
    protected = external / "2026-01-01.jsonl"
    protected.write_text("{}")
    (root / "users" / "link").symlink_to(external.parent)
    (root / "users" / "other").mkdir()
    (root / "users" / "other" / "ai-log").symlink_to(external)
    linked_file = root / "ai-log" / "2025-01-01.jsonl"
    linked_file.symlink_to(protected)
    assert scheduler.run_prune_due(datetime(2026, 1, 5, tzinfo=UTC))
    for workspace in (root, dormant):
        for name in ("activity", "ai-log"):
            directory = workspace / name
            assert not (directory / "2026-01-01.jsonl").exists()
            assert (directory / "2026-01-03.jsonl").exists() == (name == "activity")
            assert (directory / "2026-01-05.jsonl").exists()
            assert (directory / "000-keep.jsonl").exists()
    assert protected.exists() and linked_file.is_symlink()
    assert not (root / "users" / "other" / "activity").exists()


def _run_failure(client_, kind, payload=None):
    task_id = tasks.enqueue(kind, owner=tenancy.LEGACY_ID, payload=payload)
    assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
    data = tasks.get(task_id, owner=tenancy.LEGACY_ID)
    assert data["status"] == "error" and data["error"]
    data["result"] = json.loads(data["result_json"] or "{}")
    assert "private" not in data["error"]
    assert any(item["kind"] == kind and item["n"] == 1 for item in tasks.failure_kinds())
    return data


@pytest.mark.parametrize("kind", ["consolidate", "plan", "both", "tone:warmer:1"])
def test_worker_rechecks_budget_after_enqueue(client, monkeypatch, kind):
    monkeypatch.setenv("AI_DAILY_TOKEN_LIMIT", "10")
    monkeypatch.setattr(workflows, "get_manager", lambda: pytest.fail("AI access after the limit"))
    job_id = add_job()
    if kind == "consolidate":
        store.meta_set("bootstrap_status", "running")
        task_id = tasks.enqueue("consolidate", owner=tenancy.LEGACY_ID)
    else:
        task_id = tasks.enqueue(
            "document", owner=tenancy.LEGACY_ID, payload={"kind": kind, "job_id": job_id},
        )
    store.record_usage(None, "documents", 8, 2, 0)
    assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
    task = tasks.get(task_id, owner=tenancy.LEGACY_ID)
    assert task["status"] == "error" and "daglimiet" in task["error"]
    if kind == "consolidate":
        assert store.meta_get("bootstrap_status") == f"error: {task['error']}"
        assert not store.meta_get("consolidation_draft")
    else:
        status = workflows._doc_status(job_id)
        assert datetime.fromisoformat(status.pop("started_at")).tzinfo
        assert status == {"state": "error", "kind": kind, "error": task["error"]}
        assert not application_plan.load(job_id) and not store.list_documents(job_id)
        assert store.get_job(job_id)["status"] == "new"


@pytest.mark.parametrize("outcome", ["failed", "saved", "applied"])
def test_only_successful_plans_bookmark_a_still_new_job(client, monkeypatch, outcome):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    profile.write_profile(PROFILE, "test")
    job_id = add_job()

    def make(manager, job, emit):
        if outcome == "failed":
            raise RuntimeError("planning failed")
        if outcome == "applied":
            store.update_job_status(job["id"], "applied")
        return _plan(job["id"])

    monkeypatch.setattr(application_plan, "make", make)
    url = f"/jobs/{job_id}/sollicitatie"
    response = client.post(url + "/plan")
    assert response.status_code == 200 and store.get_job(job_id)["status"] == "new"
    assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
    assert workflows._doc_status(job_id)["state"] == ("error" if outcome == "failed" else "done")
    assert store.get_job(job_id)["status"] == ("new" if outcome == "failed" else outcome)
    assert client.get(url).status_code == 200
    assert store.get_job(job_id)["status"] == ("new" if outcome == "failed" else outcome)


@pytest.mark.parametrize("limited", [False, True])
def test_unavailable_writing_preserves_plan_stories_and_status(client, monkeypatch, limited):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object() if limited else None))
    if limited:
        monkeypatch.setenv("AI_DAILY_TOKEN_LIMIT", "10")
        store.record_usage(None, "documents", 10, 0, 0)
    profile.write_profile(PROFILE, "test")
    job_id = add_job()
    link = f"/jobs/{job_id}"
    url = link + "/sollicitatie"
    detail = soup(client.get(link)).select_one(".job-documents")
    assert "Zelf je sollicitatie voorbereiden" in detail.get_text()
    assert not detail.select_one(".apply-steps")
    before = _plan(job_id)
    failure = {"state": "error", "kind": "both", "error": "Mislukt."}
    store.meta_set(f"doc_status:{job_id}", json.dumps(failure))
    detail = soup(client.get(link)).select_one(".job-documents")
    assert "Bekijk je plan" in detail.get_text() and "laat schrijven" not in detail.get_text()
    page = soup(client.get(url))
    assert ("daglimiet" if limited else "AI is nu niet beschikbaar") in page.get_text()
    assert "Plannen lopen vast" in page.get_text()
    assert not page.select_one("#studio-retry, #studio-write, #plan-form, .plan-redo")
    assert page.select_one("#q-q1[readonly]") and page.select_one(".contact-form")
    assert "Je laat hem schrijven" not in client.get(url + "?tab=cv").text
    changes = {"plan_key": application_plan.snapshot(job_id)[1], "invalshoek": "a", "toelichting": "Wijziging", "antwoord_q1": "Geheim"}
    for action in ("/plan", "/schrijven"):
        response = client.post(url + action, data=changes)
        assert response.status_code == 200 and "probleem=" in str(response.url)
        assert application_plan.load(job_id) == before
        assert application_plan.stories() == []
        assert workflows._doc_status(job_id) == failure
        assert store.get_job(job_id)["status"] == "new"
        assert tasks.latest("document", owner=tenancy.LEGACY_ID) is None


def test_invalid_or_repeated_submission_cannot_replace_the_accepted_answers(client, monkeypatch):
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    profile.write_profile(PROFILE, "test")
    job_id = add_job()
    before = _plan(job_id)
    url = f"/jobs/{job_id}/sollicitatie/schrijven"
    choices = {"plan_key": application_plan.snapshot(job_id)[1], "invalshoek": "a", "toelichting": "Eerste", "antwoord_q1": "Mijn voorbeeld"}
    assert client.post(url, data={**choices, "wat": "invalid"}).status_code == 400
    assert application_plan.load(job_id) == before and not application_plan.stories()
    assert client.post(url, data=choices, follow_redirects=False).status_code == 303
    assert client.post(url, data={**choices, "antwoord_q1": "Tweede"}, follow_redirects=False).status_code == 303
    assert application_plan.load(job_id)["answers"] == {"q1": "Mijn voorbeeld"}
    assert [s["answer"] for s in application_plan.stories()] == ["Mijn voorbeeld"]


def test_existing_letter_remains_accessible_without_ai(client, monkeypatch):
    from tests.test_studio import LETTER, _no_pdf

    _no_pdf(monkeypatch)
    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=None))
    profile.write_profile(PROFILE, "test")
    job_id = add_job()
    _plan(job_id)
    workflows.document_pipeline.save_version(dict(store.get_job(job_id)), "motivatie", LETTER)
    detail = soup(client.get(f"/jobs/{job_id}"))
    link = detail.select_one("#detail-apply")["href"]
    assert link.endswith("?tab=brief")
    assert soup(client.get(link)).select_one("#studio-docx")


@pytest.mark.parametrize(("matched", "signals"), [(0, 0), (2, 0), (0, 3)])
def test_match_failures_reach_the_queue_and_account(client, monkeypatch, matched, signals):
    monkeypatch.setenv("MATCH_AUTO_ROUNDS", "1")
    monkeypatch.setattr(workflows, "_budget_reached", lambda: False)
    summary = {"failed": 1, "matched": matched, "signals": signals}
    monkeypatch.setattr(workflows.matching, "match_jobs", lambda _: summary)
    data = _run_failure(client, "match")
    partial = bool(matched or signals)
    assert data["result"] == {**summary, "partial": partial}
    assert store.meta_get("match_status") == ("error: partial" if partial else f"error: {data['error']}")
    if partial:
        assert "Een deel van de beoordelingen is mislukt" in client.get("/jobs").text


def _broken(*args):
    raise RuntimeError("private")


@pytest.mark.parametrize("partial", [False, True])
def test_source_errors_reach_queue_and_page(client, monkeypatch, partial):
    sources = {"broken": {"status": "error"}}
    if partial:
        sources["working"] = {"status": "ok"}
    summary = {
        "new": 2 if partial else 0,
        "updated": 0,
        "errors": [{"source": "broken", "reason": "private"}],
        "sources": sources,
    }
    monkeypatch.setattr(workflows.sources, "scan", lambda: summary)
    monkeypatch.setattr(workflows.feedback, "refresh_document_frequency", lambda: None)
    monkeypatch.setattr(workflows.job_index, "refresh", lambda: 0)
    monkeypatch.setattr(store, "active_owners_with_profile", lambda: [tenancy.LEGACY_ID])
    monkeypatch.setenv("MATCH_AFTER_SCAN", "1")
    task_id = tasks.enqueue("scan", owner=None)
    assert tasks.run_one()
    row = tasks.get(task_id)
    assert row["status"] == "error"
    assert json.loads(row["result_json"])["partial"] is partial
    assert "private" not in row["result_json"]
    assert bool(tasks.latest("match", owner=tenancy.LEGACY_ID)) is partial
    page = client.get("/sources").text
    assert "private" not in page
    if partial:
        assert store.meta_get("scan_status") == "error: partial"
        assert "Niet alle bronnen" in page and "2 nieuw, 0 bijgewerkt" in page
    else:
        assert "Ophalen is mislukt." in page


def test_insight_and_position_failures_are_reported_to_the_worker(client, monkeypatch):
    from app import career_position, insights

    job_id = add_job()
    monkeypatch.setattr(insights, "generate", lambda *args: None)
    _run_failure(client, "insight", {"job_id": job_id, "kind": "gap"})
    assert insights.status("gap", job_id)["state"] == "error"
    monkeypatch.setattr(career_position, "get_manager", _broken)
    _run_failure(client, "position")
    assert career_position.status() == "error"


def test_standalone_index_refresh_failure_reaches_the_queue(monkeypatch):
    monkeypatch.setattr(workflows.job_index, "refresh", _broken)
    task_id = tasks.enqueue("index", owner=None)
    assert tasks.run_one()
    assert tasks.get(task_id)["status"] == "error"
    assert workflows._refresh_index() == 0  # optional during a scan


def test_budget_pause_with_progress_ends_this_matching_pass(monkeypatch):
    rounds = []

    def match(_):
        rounds.append(1)
        return {"matched": 1, "budget_reached": True}

    monkeypatch.setenv("MATCH_AUTO_ROUNDS", "3")
    monkeypatch.setattr(workflows, "_budget_reached", lambda: False)
    monkeypatch.setattr(workflows.matching, "match_jobs", match)
    assert workflows._run_match() is None
    assert rounds == [1]
    assert store.meta_get("match_status") == "budget"


@pytest.mark.parametrize("kind", ["match", "consolidate"])
def test_failed_workflow_is_not_done(client, monkeypatch, kind):
    monkeypatch.setattr(workflows, "_budget_reached", lambda: False)
    monkeypatch.setattr(workflows.matching, "match_jobs", _broken)
    monkeypatch.setattr(workflows, "get_manager", _broken)
    data = _run_failure(client, kind)
    key = "bootstrap_status" if kind == "consolidate" else "match_status"
    assert store.meta_get(key) == f"error: {data['error']}"


@pytest.mark.parametrize("partial", [False, True])
def test_document_error_and_retry_agree_with_queue(client, monkeypatch, partial):
    def create(*args):
        if partial:
            raise workflows.document_pipeline.Partly(["resume"], ["motivatie"])
        _broken()

    job_id = add_job()
    monkeypatch.setattr(workflows, "get_manager", object)
    monkeypatch.setattr(workflows.document_pipeline, "create_all", create)
    data = _run_failure(client, "document", {"job_id": job_id, "kind": "both"})
    status = workflows._doc_status(job_id)
    assert status["state"] == "error" and status["error"] == data["error"]
    if partial:
        assert data["result"] == {"partial": True, "retry": "motivatie"}
        assert status["retry"] == "motivatie"
    else:
        assert not data["result"] and "retry" not in status


def test_deploy_requires_web_and_post_restart_worker_heartbeat():
    # Only run the embedded read-only Python probe in this synthetic workspace.
    source = (Path(__file__).parents[1] / "scripts/deploy_vps.sh").read_text()
    probe = source.split("worker_check=$(cat <<'PYTHON'\n", 1)[1].split("\nPYTHON\n", 1)[0]
    assert '/healthz 2>/dev/null &&\n     run_compose exec -T --user app worker python -c "$worker_check" "$started"' in source

    def healthy(started):
        return subprocess.run(
            [sys.executable, "-c", probe, str(started)],
            env={"APP_DATA_DIR": str(config.DATA_DIR)},
            capture_output=True,
            check=False,
        ).returncode == 0

    now = datetime.now(UTC)
    started = int(time.time()) - 10
    assert not healthy(started)
    for bad in ("invalid", now.replace(tzinfo=None).isoformat(), (now + timedelta(days=1)).isoformat()):
        store.meta_set("worker_heartbeat", bad)
        assert not healthy(started)
    store.meta_set("worker_heartbeat", (now - timedelta(seconds=20)).isoformat())
    assert not healthy(started)
    store.meta_set("worker_heartbeat", (now - timedelta(minutes=5)).isoformat())
    assert not healthy(started - 600)
    store.meta_set("worker_heartbeat", now.isoformat())
    assert healthy(started)


@pytest.mark.parametrize("kind", ["document", "digest", "rerank", "cv_coach", "cv_import", "insight", "position", "vacancy"])
def test_worker_cannot_fall_back_to_original_account_or_rebind_it(kind):
    from app import career_position, cv_ai, insights, vacancy_reader  # noqa: F401

    handler = tasks._HANDLERS[kind]
    for principal in (None, {"id": "someone-else"}):
        with tenancy.scope(principal), pytest.raises(RuntimeError, match="unknown task owner"):
            handler({"owner": tenancy.LEGACY_ID, "kind": kind})


def test_long_queue_keeps_real_work_visible_without_republishing_stale_status(client, monkeypatch):
    from app import career_position, insights, job_verdict

    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    job = store.get_job(add_job())
    owner = tenancy.user_id()
    old = "2000-01-01T00:00:00+00:00"
    assert insights.request("gap", job) == ""
    career_position.request()
    workflows.enqueue_document(job["id"], "both")
    job_verdict._enqueue(job)
    with store.connect() as con:
        con.execute("UPDATE tasks SET created_at=? WHERE owner=?", (old, owner))
    for key in [insights._status_key("gap", job["id"]), career_position.STATUS, f"doc_status:{job['id']}"]:
        store.meta_set(key, json.dumps({"state": "running", "updated_at": old, "at": old}))
    assert job_verdict.state(job)["pending"]
    assert insights.status("gap", job["id"])["state"] == "running"
    assert career_position.status() == "running"
    assert len(client.get("/api/werk").json()["running"]) == 2
    while tasks.run_one(resolve_owner=lambda _: None):
        pass
    assert not job_verdict.state(job)["pending"]
    assert insights.status("gap", job["id"])["state"] == "error"
    assert career_position.status() == "error"
    assert not client.get("/api/werk").json()["running"]


@pytest.mark.parametrize("kind", ["position", "insight"])
def test_failed_task_creation_does_not_publish_busy_flags(client, monkeypatch, kind):
    import sqlite3

    from app import career_position, insights

    monkeypatch.setattr(runtime, "manager", SimpleNamespace(client=object()))
    job = store.get_job(add_job())
    with store.connect() as con:
        con.execute("CREATE TRIGGER reject_paid BEFORE INSERT ON tasks BEGIN SELECT RAISE(FAIL,'blocked'); END")
    with pytest.raises(sqlite3.IntegrityError):
        if kind == "position":
            career_position.request()
        else:
            insights.request("gap", job)
    assert not store.meta_get(career_position.STATUS)
    assert not store.meta_get(insights._status_key("gap", job["id"]))


def test_unstarted_document_is_retryable_immediately_after_terminal_state(client):
    job_id = add_job()
    workflows.enqueue_document(job_id, "both")
    assert tasks.run_one(resolve_owner=lambda _: None)
    assert workflows._doc_status(job_id)["state"] == "error"
    assert not client.get("/api/werk").json()["running"]


def test_repeated_worker_budget_failures_get_distinct_retry_keys(client, monkeypatch):
    from app.routers import studio

    monkeypatch.setattr(workflows, "_budget_reached", lambda: True)
    job_id = add_job()
    keys = []
    for _ in range(2):
        workflows.enqueue_document(job_id, "both")
        assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
        status = workflows._doc_status(job_id)
        assert status["error"] == workflows.AI_LIMIT
        keys.append(studio._retry_key(status))
    assert keys[0] != keys[1]


def test_a_spent_budget_still_updates_the_order_for_free(monkeypatch):
    ranked = []
    monkeypatch.setattr(workflows, "_budget_reached", lambda: True)
    monkeypatch.setattr(workflows.matching, "can_afford_system_one", lambda: False)
    monkeypatch.setattr(workflows.ranking, "rerank_all", lambda *args, **kwargs: ranked.append(1))
    monkeypatch.setattr(workflows.matching, "match_jobs", _broken)
    assert workflows._run_match() is None
    assert ranked == [1] and store.meta_get("match_status") == "budget"


def test_background_rounds_leave_a_worker_free_for_what_someone_asked_for(client):
    for owner in ("a", "b", "c"):
        tasks.enqueue("match", owner=owner, dedupe_key=f"match:{owner}")
    assert [tasks.claim_next(2)["kind"] for _ in range(2)] == ["match", "match"]
    assert tasks.claim_next(2) is None  # the third round waits
    tasks.enqueue("document", owner="d", dedupe_key="document:d")
    assert tasks.claim_next(2)["kind"] == "document"
    assert tasks.claim_next()["kind"] == "match"  # no limit asked: as before
