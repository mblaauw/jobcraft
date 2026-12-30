"""Revalidate paid work against the owning account and the actual provider answer."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from test_jobs_page import add_job
from test_shared_facts import FakeJev

from app import (
    decision_batch,
    job_verdict,
    matching,
    model_routes,
    profile,
    ranking,
    runtime,
    store,
    systemone,
    tenancy,
)
from app.routers import admin_ai


def _shortlist(monkeypatch, *ids):
    monkeypatch.setattr(systemone, "enabled", lambda: False)
    monkeypatch.setattr(
        ranking, "escalation_candidates", lambda *args: [store.get_job(i) for i in ids]
    )
    monkeypatch.setattr(ranking, "calibration_sample", lambda *args: [])


@pytest.mark.parametrize(
    "change",
    ["vote", "handled", "assessed", "profile", "vacancy", "source", "closed", "other_account"],
)
def test_waiting_shortlist_rechecks_the_current_account(monkeypatch, change):
    first, second = add_job("Planner"), add_job("Tekenaar")
    _shortlist(monkeypatch, first, second)
    digest = matching.current_digest()
    calls = []

    def generate(*args, **kwargs):
        calls.append(tenancy.user_id())
        if change == "vote":
            store.set_job_vote(second, 1)
        elif change == "handled":
            store.update_job_status(second, "applied")
        elif change == "profile":
            profile.merge_sections({"Kern": "Nieuw profiel"})
        elif change == "vacancy":
            with store.connect() as con:
                con.execute("UPDATE jobs SET title='Andere baan' WHERE id=?", (second,))
        elif change == "source":
            store.set_user_source("test", False)
        elif change == "closed":
            from app.store.ingestion import checked_detail

            with store.connect() as con:
                con.execute("UPDATE jobs SET last_seen='2020-01-01' WHERE id=?", (second,))
            checked_detail("test", store.get_job(second)["url"], closed=True)
        elif change == "assessed":
            key = matching.job_match_digest(digest, store.get_job(second))
            store.update_job_match(second, 85, "{}", key)
        else:
            with tenancy.scope({"id": "other"}):
                store.set_job_vote(second, -1)
        return '{"score":65.5}', {"input_tokens": 1}

    summary = matching.match_jobs(SimpleNamespace(generate=generate), limit=2)
    expected = 2 if change == "other_account" else 1
    assert len(calls) == summary["matched"] == summary["escalated"] == expected
    assert summary["failed"] == 0
    assert store.get_job(second)["match_score"] == {"assessed": 85, "other_account": 65.5}.get(
        change
    )


def test_concurrent_batch_waits_for_an_individual_assessment(monkeypatch):
    job_id = add_job("Planner")
    _shortlist(monkeypatch, job_id)
    job_verdict._set_wanted(job_id, True)
    task = {"owner": tenancy.user_id(), "payload_json": json.dumps({"job_id": job_id})}
    started, waiting = threading.Event(), threading.Event()
    calls = []

    def generate(*args, **kwargs):
        calls.append(tenancy.user_id())
        started.set()
        assert waiting.wait(5)
        return '{"score":80}', {"input_tokens": 1}

    manager = SimpleNamespace(generate=generate)
    monkeypatch.setattr(runtime, "get_manager", lambda: manager)
    with ThreadPoolExecutor(max_workers=1) as pool:
        individual = pool.submit(tenancy.capture(job_verdict._assess), task)
        assert started.wait(5)
        lock_for = decision_batch.assessment_lock

        def observe_lock(key):
            lock = lock_for(key)
            assert lock.locked()
            waiting.set()
            return lock

        monkeypatch.setattr(decision_batch, "assessment_lock", observe_lock)
        summary = matching.match_jobs(manager, limit=1)
        assert individual.result()["score"] == 80
    assert len(calls) == 1
    assert summary["matched"] == summary["failed"] == 0


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "change", ["vote", "profile", "vacancy", "disabled", "source", "during_fit"]
)
def test_change_after_facts_cancels_fit_and_fallback_verdict(monkeypatch, batch, change):
    job_id = add_job()
    from app import auth

    if change == "disabled":
        auth.init_auth()
    jev = FakeJev()

    def decide(state, questions):
        if change == "vote":
            store.set_job_vote(job_id, -1)
        elif change == "source":
            store.set_user_source("test", False)
        elif change == "disabled":
            from app.auth.users import _set_active

            _set_active(tenancy.user_id(), False)
        elif change in ("vacancy", "during_fit"):
            if change == "vacancy" or jev.calls:
                with store.connect() as con:
                    con.execute("UPDATE jobs SET title='Andere baan' WHERE id=?", (job_id,))
        else:
            profile.merge_sections({"Kern": "Nieuw profiel"})
        return jev(state, questions)

    monkeypatch.setattr(systemone, "enabled", lambda: True)
    monkeypatch.setattr(systemone, "decide", decide)
    manager = SimpleNamespace(generate=lambda *a, **kw: pytest.fail("unexpected paid escalation"))
    monkeypatch.setattr(runtime, "get_manager", lambda: manager)
    if batch:
        summary = {"signals": 0, "errors": []}
        matching._system_one_round(
            profile.read_preferences(), {}, matching.current_digest(), summary
        )
        assert not summary["errors"]
    else:
        task = {"owner": tenancy.user_id(), "payload_json": json.dumps({"job_id": job_id})}
        job_verdict._assess(task)
    assert len(jev.calls) == (2 if change == "during_fit" else 1)
    assert store.get_job_facts(job_id)
    if change != "during_fit":
        assert store.get_job(job_id)["typed_signals"] is None


@pytest.mark.parametrize(
    "reply",
    [
        '{"score":NaN}',
        '{"score":1e9999}',
        '{"score":true}',
        '{"score":"97"}',
        '{"score":75,"concerns":"slecht"}',
        '{"score":75,"why":["reden"]}',
        '{"score":75,"questions_for_employer":[null]}',
    ],
)
def test_invalid_verdict_is_accounted_once_without_publishing_a_score(monkeypatch, reply):
    job_id = add_job()
    _shortlist(monkeypatch, job_id)
    manager = SimpleNamespace(generate=lambda *a, **kw: (reply, {"input_tokens": 1}))
    summary = matching.match_jobs(manager, limit=1)
    assert summary["failed"] == 1 and not summary["matched"]
    assert store.daily_usage_calls("matching") == 1
    assert store.get_job(job_id)["match_score"] is None
    assert job_id in matching._failed_today()


@pytest.mark.parametrize("body", [None, [], {"data": [None]}, {"data": [{"id": None}]}])
def test_bad_model_list_keeps_previous_suggestions(monkeypatch, body):
    monkeypatch.setattr(model_routes.config, "LLM_BASE_URL", "https://example.invalid")
    monkeypatch.setattr(model_routes.config, "LLM_API_KEY", "fixture")
    monkeypatch.setattr(model_routes, "_available", (-1000, ["previous"]))
    response = httpx.Response(
        200, content=json.dumps(body), request=httpx.Request("GET", "https://example.invalid")
    )
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: response)
    assert model_routes.available_models() == ["previous"]


@pytest.mark.parametrize(
    ("text", "accepted"), [("", False), ("   ", False), ("Refused", False), (" ok\n", True)]
)
def test_admin_probe_requires_the_requested_word(monkeypatch, text, accepted):
    monkeypatch.setattr(admin_ai.ai_budget, "configured", lambda: True)
    monkeypatch.setattr(admin_ai.ai_budget, "budget_reached", lambda: False)
    manager = SimpleNamespace(_logged_complete=lambda *a, **kw: SimpleNamespace(text=text))
    monkeypatch.setattr(runtime, "get_manager", lambda: manager)
    response = admin_ai.test_model("matcher")
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert set(query) == ({"melding"} if accepted else {"fout"})


@pytest.mark.parametrize("failure", [429, 400])
def test_vote_during_provider_retry_stops_next_reservation(
    monkeypatch, known_provider_caps, failure
):
    from test_llm_client import _client

    job_id = add_job()
    _shortlist(monkeypatch, job_id)
    calls = []

    def fail(request):
        calls.append(request)
        store.set_job_vote(job_id, 1)
        return httpx.Response(failure, text="unsupported reasoning_effort")

    transport = _client(fail, retries=1)

    def generate(prompt, **kwargs):
        transport.complete([{"role": "user", "content": prompt}], agent="matcher", reasoning="low")
        pytest.fail("retry should have been skipped")

    monkeypatch.setattr("app.llm_client.time.sleep", lambda _: None)
    summary = matching.match_jobs(SimpleNamespace(generate=generate), limit=1)
    assert len(calls) == store.usage_total()["calls"] == 1
    assert not summary["failed"] and not summary["matched"]


def test_hidden_source_does_not_requeue_an_empty_poll(monkeypatch):
    from app import tasks

    job_id = add_job()
    monkeypatch.setattr(job_verdict, "_can_ask", lambda: True)
    store.set_user_source("test", False)
    job = store.get_job(job_id)
    for _ in range(2):
        state = job_verdict.context(job)
        assert state["route"].outcome == "excluded"
        assert not state["verdict"]["asked"] and not job_verdict.deeper(job)
    assert tasks.open_count() == 0


@pytest.mark.parametrize("kind", ["matcher", "jev"])
def test_provider_attempt_rechecks_after_ledger_contention(monkeypatch, known_provider_caps, kind):
    from contextlib import contextmanager

    from app import ai_budget

    job_id = add_job()
    original = store.usage.ledger

    @contextmanager
    def raced(owner, *, writing=False):
        if writing:
            store.set_job_vote(job_id, -1)  # Simulate the write that just released SQLite.
        with original(owner, writing=writing) as ledger:
            yield ledger

    monkeypatch.setattr(store.usage, "ledger", raced)

    def attempt(*args, **kwargs):
        ai_budget.reserve(kind, jev=kind == "jev")
        pytest.fail("stale reservation")

    if kind == "matcher":
        _shortlist(monkeypatch, job_id)
        matching.match_jobs(SimpleNamespace(generate=attempt), limit=1)
    else:
        monkeypatch.setattr(systemone, "enabled", lambda: True)
        monkeypatch.setattr(systemone, "decide", attempt)
        matching.signal_one(dict(store.get_job(job_id)))
    assert store.usage_total()["calls"] == 0


def test_new_limit_stops_automatic_dispatch(monkeypatch):
    first, second = add_job("A"), add_job("B")
    with store.connect() as con:
        con.execute("UPDATE jobs SET search_text='salaris € 2.800 per maand' WHERE id=?", (second,))
    _shortlist(monkeypatch, first, second)
    digest = matching.current_digest()
    calls = []

    def generate(*args, **kwargs):
        calls.append(True)
        prefs = profile.read_preferences()
        prefs["wishes"]["salary_min"] = 4000
        profile.write_preferences(prefs)
        return '{"score":65.5}', {"input_tokens": 1}

    summary = matching.match_jobs(SimpleNamespace(generate=generate), limit=2)
    assert matching.current_digest() == digest and not summary["failed"]
    assert len(calls) == 1


def test_scan_between_assessment_and_reload_never_adopts_an_unchecked_vacancy(monkeypatch):
    job_id = add_job()
    original = store.get_job
    calls = []

    def interrupted(*args, **kwargs):
        def changed_after_check(*a, **kw):
            row = original(*a, **kw)
            monkeypatch.setattr(store, "get_job", original)
            with store.connect() as con:
                con.execute("UPDATE jobs SET title='Andere baan' WHERE id=?", (job_id,))
            return row

        monkeypatch.setattr(store, "get_job", changed_after_check)

    def generate(*args, **kwargs):
        calls.append(True)
        return '{"score":65.5}', {"input_tokens": 1}

    monkeypatch.setattr(systemone, "enabled", lambda: True)
    monkeypatch.setattr(matching, "signal_one", interrupted)
    monkeypatch.setattr(runtime, "get_manager", lambda: SimpleNamespace(generate=generate))
    job_verdict._assess_current(job_id)
    assert original(job_id)["title"] == "Andere baan"
    assert not calls and original(job_id)["match_score"] is None
