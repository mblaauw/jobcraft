"""Network lanes stay bounded, scoped to the requester and cancellable between calls."""

import json
import threading
import time

import httpx
import pytest

from app import (
    decision_batch,
    employer_research,
    matching,
    profile,
    ranking,
    store,
    systemone,
    tasks,
    tenancy,
)
from tests.factories import add_job


@pytest.fixture
def decisions(monkeypatch):
    monkeypatch.setenv("SYSTEMONE_API_KEY", "fixture")
    monkeypatch.setenv("SYSTEMONE_BATCH", "40")
    monkeypatch.setenv("SYSTEMONE_DAILY_LIMIT", "40")
    monkeypatch.setenv("SYSTEMONE_MAX_CALL_USD", "0.001")
    monkeypatch.setenv("MATCH_DAILY_BUDGET_USD", "0.10")
    monkeypatch.setattr(ranking, "rerank_all", lambda *args, **kw: 0)
    monkeypatch.setattr(systemone.ai_log, "record", lambda *args, **kw: None)
    for i in range(25):
        add_job(i)

    def run():
        summary = {"signals": 0, "errors": []}
        result = matching._system_one_round(profile.read_preferences(), {}, "test", summary, set())
        return result, summary

    return run


def _reply(body):
    answers = {"fit": {"type": "score", "score": 3, "confidence": 0.9}} if "fit" in body["questions"] else {}
    return httpx.Response(200, json={"answers": answers, "usage": {"cost": 0.001}})


def test_decisions_overlap_in_a_bounded_pool_and_respect_the_owner_and_cap(decisions, monkeypatch):
    calls = []
    guard = threading.Lock()
    active = peak = 0

    def delayed(*args, **kwargs):
        nonlocal active, peak
        with guard:
            calls.append(tenancy.user_id())
            active += 1
            peak = max(peak, active)
        time.sleep(0.035)
        with guard:
            active -= 1
        return _reply(kwargs["json"])

    monkeypatch.setattr(systemone.httpx, "post", delayed)
    with tenancy.scope({"id": "requester"}):
        result, summary = decisions()
        assert result == "spent" and summary["signals"] == 20
        assert calls == ["requester"] * 40
        assert store.daily_usage_calls("systemone") == 40
        assert 2 <= peak <= decision_batch.SYSTEMONE_PARALLEL
        assert all(ranking.signals_of(row)["fit"] is not None for row in store.list_jobs_for_matching() if row["typed_signals"])
    assert store.daily_usage_calls("systemone") == 0


def test_parallel_calls_reserve_before_dispatch_and_never_overspend(decisions, monkeypatch):
    monkeypatch.setenv("MATCH_DAILY_BUDGET_USD", "0.005")
    calls = []

    def delayed(*args, **kwargs):
        calls.append(1)
        time.sleep(0.015)
        return _reply(kwargs["json"])

    monkeypatch.setattr(systemone.httpx, "post", delayed)
    result, summary = decisions()
    assert result == "budget" and summary["budget_reached"]
    assert store.daily_usage_calls("systemone") == len(calls) == 5
    assert store.daily_usage_cost() == pytest.approx(0.005)


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_unavailable_provider_does_not_launch_more_calls(decisions, monkeypatch, status):
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(1)
        return httpx.Response(status, text="PRIVATE_FAILURE")

    monkeypatch.setattr(systemone.httpx, "post", unavailable)
    result, summary = decisions()
    assert result == "failed"
    assert len(calls) == summary["failed"] == 1
    assert "PRIVATE_FAILURE" not in json.dumps(summary)


def test_cancellation_between_facts_and_personal_fit_prevents_the_next_paid_call(decisions, monkeypatch):
    calls = []

    def stop_after_facts(*args, **kwargs):
        calls.append(1)
        return _reply(kwargs["json"])

    monkeypatch.setattr(systemone.httpx, "post", stop_after_facts)
    monkeypatch.setattr(tasks, "stopping", lambda: bool(calls))
    with pytest.raises(tasks.Interrupted):
        decisions()
    assert len(calls) == 1


def test_research_reads_sites_and_encyclopedia_in_parallel_and_prefers_the_requested_host(monkeypatch):
    addresses = ["https://first.example/", "https://second.example/"]
    monkeypatch.setattr(employer_research, "_site_of", lambda *args: addresses)
    barrier = threading.Barrier(3)

    def fetch(client, address, robots):
        assert tenancy.user_id() == "requester"
        barrier.wait(2)
        return "<p>" + "Planning bij Voorbeeld voor de hele regio. " * 8 + "</p>"

    def encyclopedia(client, company):
        barrier.wait(2)
        return {"url": "https://example.test/encyclopedia"}

    monkeypatch.setattr(employer_research, "_fetch", fetch)
    monkeypatch.setattr(employer_research, "_wikipedia", encyclopedia)
    with tenancy.scope({"id": "requester"}):
        pages = employer_research.gather({"company": "Voorbeeld"})
    assert [page["url"] for page in pages] == [addresses[0], "https://example.test/encyclopedia"]


def test_research_returns_partial_results_on_one_deadline_without_waiting_for_a_stalled_host(monkeypatch):
    release = threading.Event()
    entered = threading.Event()
    finished = threading.Event()

    def stalled(client, address, robots):
        entered.set()
        release.wait(3)
        finished.set()
        return ""

    monkeypatch.setattr(employer_research, "RESEARCH_SECONDS", 0.25)
    monkeypatch.setattr(employer_research, "_site_of", lambda *args: ["https://first.example/"])
    monkeypatch.setattr(employer_research, "_fetch", stalled)
    monkeypatch.setattr(employer_research, "_wikipedia", lambda *args: {"url": "https://example.test/wiki"})
    try:
        start = time.monotonic()
        result = employer_research.gather({"company": "Voorbeeld"})
        assert time.monotonic() - start < 1.5
        assert entered.is_set() and not finished.is_set()
        assert result == [{"url": "https://example.test/wiki"}]
    finally:
        release.set()
        finished.wait(2)


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_research_stops_on_a_refused_or_unavailable_robots_file(status, monkeypatch):
    calls = []

    def get(client, url):
        calls.append(url)
        return httpx.Response(status)

    monkeypatch.setattr(employer_research, "_get", get)
    assert employer_research._fetch(None, "https://first.example/", {}) == ""
    assert calls == ["https://first.example/robots.txt"]
