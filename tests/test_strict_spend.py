"""No credential, provider, unscoped owner or production data is used here."""

import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from test_auth import csrf_of
from test_auth_events import _bootstrap_password, _full_app_client
from test_jobs_page import add_job, client  # noqa: F401
from test_llm_client import _client

from app import ai_budget, config, llm, matching, store, systemone, tenancy
from app.ai_budget import BudgetExceeded

MESSAGES = [{"role": "user", "content": "test"}]
USAGE = {"cost_usd": "0.01", "prompt_tokens": 70, "completion_tokens": 10}


@pytest.fixture(autouse=True)
def ceilings(monkeypatch):
    for name, value in {
        "MATCH_DAILY_BUDGET_USD": "0.10", "LLM_MAX_CALL_USD": "0.06", "SYSTEMONE_MAX_CALL_USD": "0.05",
        "LLM_MAX_CALL_TOKENS": "1000", "AI_DAILY_TOKEN_LIMIT": "4000", "SYSTEMONE_DAILY_LIMIT": "2",
    }.items():
        monkeypatch.setenv(name, value)


def ok(usage=USAGE):
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": usage})


@pytest.mark.parametrize(("name", "value"), [
    ("LLM_MAX_CALL_USD", None), ("LLM_MAX_CALL_USD", "NaN"), ("LLM_MAX_CALL_USD", "-1"),
    ("MATCH_DAILY_BUDGET_USD", "Infinity"), ("MATCH_DAILY_BUDGET_USD", "0"),
    ("MATCH_DAILY_BUDGET_USD", "0.059999999"), ("LLM_MAX_CALL_TOKENS", None),
    ("LLM_MAX_CALL_TOKENS", "-1"), ("AI_DAILY_TOKEN_LIMIT", "999"), ("AI_DAILY_TOKEN_LIMIT", "NaN"),
])
def test_bad_limit_or_insufficient_headroom_never_sends(monkeypatch, name, value):
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    with pytest.raises(BudgetExceeded):
        _client(lambda _: pytest.fail("wire call")).complete(MESSAGES)
    assert store.usage_total()["calls"] == 0


def test_process_race_and_crash_leave_a_single_durable_reservation(tmp_path):
    # Both processes have already opened the application when the barrier releases.
    program = """
from app import tenancy, ai_budget
import sys
with tenancy.legacy_scope():
    print('ready', flush=True)
    sys.stdin.readline()
    try:
        ai_budget.reserve('writer')
    except ai_budget.BudgetExceeded:
        print('blocked')
    else:
        print('admitted')
"""
    env = {k: v for k, v in os.environ.items() if k.startswith(("MATCH_DAILY_", "AI_DAILY_", "LLM_MAX_", "SYSTEMONE_MAX_"))}
    env.update(APP_DATA_DIR=str(config.DATA_DIR), APP_RUNTIME_DIR=str(tmp_path / "run"),
               APP_SEED_DIR=str(tmp_path / "seed"), APP_SKIP_LLM="1")
    workers = [subprocess.Popen([sys.executable, "-c", program], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True) for _ in range(2)]
    try:
        for proc in workers:
            assert proc.stdout.readline().strip() == "ready"
        for proc in workers:
            proc.stdin.write("go\n")
            proc.stdin.flush()
        assert sorted(proc.communicate(timeout=10)[0].strip() for proc in workers) == ["admitted", "blocked"]
        assert all(proc.returncode == 0 for proc in workers)
    finally:
        for proc in workers:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert store.daily_usage_cost() == 0.06 and store.daily_usage_tokens() == 1000
    assert ai_budget.budget_reached()
    with pytest.raises(BudgetExceeded):
        ai_budget.reserve("matcher")


def test_no_database_lock_during_network_and_no_double_booking():
    started, release = threading.Event(), threading.Event()

    def hold(request):
        assert 250 <= json.loads(request.content)["max_tokens"] < 1000  # the prompt's share is left out
        started.set()
        assert release.wait(5)
        return ok()

    manager = llm.ServerManager()
    manager.client = _client(hold)
    with ThreadPoolExecutor() as pool:
        running = pool.submit(tenancy.capture(manager.generate), "text", agent="matcher")
        try:
            assert started.wait(5)
            with pytest.raises(BudgetExceeded):
                ai_budget.reserve("jev", jev=True)
            with tenancy.scope({"id": "second"}):
                ai_budget.reserve("writer").settle(USAGE)
                assert store.daily_usage_cost() == 0.01
        finally:
            release.set()
        _, usage = running.result()
    ai_budget.record_result(usage, "matching", "matcher")
    assert store.usage_total() == {"calls": 1, "tin": 70, "tout": 10, "cost": 0.01}
    assert not ai_budget.budget_reached()
    assert store.daily_usage_calls("matching") == 1


@pytest.mark.parametrize("failure", [429, 503, 400, "timeout"])
def test_a_retry_or_reasoning_fallback_needs_its_own_reservation(failure, monkeypatch):
    calls = []

    def fail(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(failure)

    monkeypatch.setattr("app.llm_client.time.sleep", lambda _: None)
    with pytest.raises(BudgetExceeded):
        _client(fail, retries=2).complete(MESSAGES, reasoning="low")
    assert len(calls) == 1 and store.daily_usage_cost() == 0.06


@pytest.mark.parametrize("usage", [None, {}, {"cost": -1}, {"cost": "nan"},
                                   {"cost_usd": "inf", "input_tokens": -2, "output_tokens": "1"}])
def test_uncertain_billing_keeps_both_limits(usage):
    _client(lambda _: ok(usage)).complete(MESSAGES)
    assert store.daily_usage_cost() == 0.06 and store.daily_usage_tokens() == 1000
    assert store.usage_overview()["kinds"][0]["held"] == 1


def test_dollars_and_tokens_are_reconciled_independently(monkeypatch):
    monkeypatch.setenv("AI_DAILY_TOKEN_LIMIT", "1100")
    first = ai_budget.reserve("writer")
    first.settle({"cost": "0.02"})
    assert store.daily_usage_tokens() == 1000 and store.daily_usage_cost() == 0.02
    with pytest.raises(BudgetExceeded):
        first.settle(USAGE)
    with pytest.raises(BudgetExceeded):
        ai_budget.reserve("writer")
    second = ai_budget.reserve("jev", jev=True)
    second.settle({"input_tokens": 9999, "output_tokens": 500})
    assert store.daily_usage_tokens() == 1000 and store.daily_usage_cost() == pytest.approx(0.07)


def test_exact_decimal_boundary_and_rollover(monkeypatch):
    monkeypatch.setenv("MATCH_DAILY_BUDGET_USD", "0.30")
    monkeypatch.setenv("LLM_MAX_CALL_USD", "0.1")
    for _ in range(3):
        ai_budget.reserve("writer").settle({**USAGE, "cost_usd": "0.1"})
    with pytest.raises(BudgetExceeded):
        ai_budget.reserve("writer")
    with store.connect() as con:
        con.execute("UPDATE usage_log SET created_at='2000-01-01'")
    assert not ai_budget.budget_reached()
    ai_budget.reserve("writer")


@pytest.mark.parametrize("bad", [{"cost_usd": 0.061}, {"total_tokens": 1001}])
def test_provider_ceiling_breach_halts_further_requests(bad):
    with pytest.raises(BudgetExceeded, match="overschreden"):
        ai_budget.reserve("writer").settle({**USAGE, **bad})
    with pytest.raises(BudgetExceeded):
        ai_budget.reserve("jev", jev=True)
    assert ai_budget.budget_reached()


def test_cancelled_stream_and_empty_stream_fallback_count(monkeypatch):
    calls = []

    def stream(request):
        calls.append(request)
        return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')

    generator = _client(stream).stream_complete(MESSAGES)
    assert next(generator)["text"] == "hi"
    generator.close()
    assert ai_budget.budget_reached()
    with tenancy.scope({"id": "interview", "username": "demo"}):
        manager = llm.ServerManager()
        manager.client = _client(lambda request: calls.append(request) or httpx.Response(200, content=b""))
        with pytest.raises(BudgetExceeded):
            list(manager.run_turn_stream("test", "hi"))
        assert len(calls) == 2


def test_jev_attempt_count_and_dollars_are_shared_without_double_booking(monkeypatch):
    monkeypatch.setenv("RUNWARE_API_KEY", "fixture")
    calls = []

    def decide(*args, **kwargs):
        calls.append(1)
        return httpx.Response(200, json={"answers": {}, "usage": {"cost_details": {"upstream_inference_cost": "0.01"}}})

    monkeypatch.setattr(systemone.httpx, "post", decide)
    for _ in range(2):
        matching._ask_system_one({}, "test", {})
    assert store.daily_usage_calls("systemone") == 2 and store.daily_usage_cost() == 0.02
    with pytest.raises(BudgetExceeded):
        systemone.decide("test", {})
    assert len(calls) == 2


def test_admin_probe_has_its_own_budget_and_shows_holds(client, monkeypatch):  # noqa: F811
    manager = llm.ServerManager()
    manager.client = _client(lambda _: ok({}))
    monkeypatch.setattr("app.routers.admin_ai.runtime.get_manager", lambda: manager)
    admin = _full_app_client("admin", _bootstrap_password("admin"))
    page = admin.get("/admin/ai").text
    form = {"_csrf": csrf_of(page), "role": "matcher"}
    assert "werkt" in admin.post("/admin/ai/test", data=form).text
    page = admin.post("/admin/ai/test", data=form).text
    assert "Controleer de AI-limieten" in page and "openstaande reservering" in page
    assert store.usage_total()["calls"] == 0
    assert store.usage_overview()["kinds"][0]["kind"] == "admin-test"
    monkeypatch.setenv("AI_DAILY_TOKEN_LIMIT", "bad")
    assert "Controleer de maxima" in admin.get("/admin/ai").text
    assert admin.get("/admin/instellingen").status_code == 200


@pytest.mark.parametrize("done", [True, False])
def test_stream_needs_final_marker_before_returning_headroom(done):
    data = "data: " + json.dumps({"usage": USAGE}) + "\n\n"
    if done:
        data += "data: [DONE]\n\n"
    events = list(_client(lambda _: httpx.Response(200, text=data)).stream_complete(MESSAGES))
    assert events[-1]["usage"]["input_tokens"] == (70 if done else 1000)
    assert store.daily_usage_cost() == (0.01 if done else 0.06)


def test_missing_ceiling_or_runtime_disables_probe(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.runtime.manager", None)
    admin = _full_app_client("admin", _bootstrap_password("admin"))
    page = admin.get("/admin/ai").text
    form = {"_csrf": csrf_of(page), "role": "matcher"}
    assert "disabled>Test</button>" in page
    assert "De AI-dienst is niet beschikbaar" in admin.post("/admin/ai/test", data=form).text
    monkeypatch.delenv("LLM_MAX_CALL_USD")
    monkeypatch.setattr(config, "LLM_BASE_URL", "https://example.test")
    monkeypatch.setattr(config, "LLM_API_KEY", "fixture")
    manager = llm.ServerManager()
    manager.start()
    assert manager.client is None
    assert "Controleer de AI-limieten" in admin.post("/admin/ai/test", data=form).text
    assert not store.usage_overview()["kinds"]


def test_matching_can_still_afford_jev_when_llm_tokens_are_spent(monkeypatch):
    from app import workflows

    add_job()
    store.record_usage(None, "matching", 4000, 0, 0)
    assert ai_budget.budget_reached()
    monkeypatch.setenv("RUNWARE_API_KEY", "fixture")
    monkeypatch.setattr(systemone.httpx, "post", lambda *a, **k: httpx.Response(200, json={"answers": {}}))
    monkeypatch.setattr("app.runtime.manager", None)
    workflows._run_match()
    assert store.daily_usage_calls("systemone") == 2
    assert store.daily_usage_cost() == 0.10


@pytest.mark.parametrize("usage", [
    {"total_tokens": 1001, "prompt_tokens": 900, "cost": "0.01"},
    {"input_tokens": 1001, "output_tokens": "unknown"},
    {"prompt_tokens": 1, "input_tokens": 999, "completion_tokens": 2},
    {"cost_usd": "0.07", "cost": "unknown"},
])
def test_bad_companion_field_never_masks_an_overrun(usage):
    with pytest.raises(BudgetExceeded, match="overschreden"):
        _client(lambda _: ok(usage)).complete(MESSAGES)
    assert store.daily_usage_cost() >= 0.07 or store.daily_usage_tokens() >= 1001
    with pytest.raises(BudgetExceeded):
        ai_budget.reserve("writer")


def test_upgraded_keys_without_ceilings_never_queue_unavailable_work(monkeypatch):
    from app import insights, runtime, tasks, vacancy_reader

    monkeypatch.setattr(config, "LLM_BASE_URL", "https://example.test")
    monkeypatch.setattr(config, "LLM_API_KEY", "fixture")
    monkeypatch.delenv("LLM_MAX_CALL_TOKENS")
    manager = llm.ServerManager()
    manager.start()
    monkeypatch.setattr(runtime, "manager", manager)
    job = dict(store.get_job(add_job()), description="Public vacancy. " * 200)
    assert not vacancy_reader.request(job)
    assert not vacancy_reader.view(job)["pending"]
    assert insights.request("gap", job) == "ai"
    assert not tasks.list_for_owner(tenancy.user_id())


def test_missing_stream_terminator_does_not_hide_reported_overrun():
    data = 'data: {"usage":{"cost_usd":"0.07","total_tokens":12}}\n\n'
    with pytest.raises(BudgetExceeded, match="overschreden"):
        list(_client(lambda _: httpx.Response(200, text=data)).stream_complete(MESSAGES))
    assert store.daily_usage_tokens() == 1000
    assert store.daily_usage_cost() == 0.07


@pytest.mark.parametrize("usage", [{"cost_usd": "0.07"}, {"total_tokens": 1001}])
def test_stream_overrun_blocks_before_disconnect_next_token_or_later_usage(monkeypatch, usage):
    monkeypatch.setenv("MATCH_DAILY_BUDGET_USD", "0.20")

    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            frame = {"usage": usage, "choices": [{"delta": {"content": "hi"}}]}
            yield ("data: " + json.dumps(frame) + "\n\n").encode()
            yield b'data: {"usage":{"cost_usd":"0.01"}}\n\n'
            raise httpx.ReadError("interrupted")

    stream = _client(lambda _: httpx.Response(200, stream=BrokenStream())).stream_complete(MESSAGES)
    with pytest.raises(BudgetExceeded, match="overschreden"):
        next(stream)
    assert store.daily_usage_cost() >= 0.07 or store.daily_usage_tokens() == 1001
    with pytest.raises(BudgetExceeded):
        ai_budget.reserve("writer")


def test_conflicting_stream_reports_cannot_release_headroom():
    data = ('data: {"usage":{"cost_usd":"0.04","total_tokens":900}}\n\n'
            'data: {"usage":{"cost_usd":"0.01","total_tokens":5}}\n\ndata: [DONE]\n\n')
    list(_client(lambda _: httpx.Response(200, text=data)).stream_complete(MESSAGES))
    assert store.daily_usage_cost() == 0.06 and store.daily_usage_tokens() == 1000
