"""Fresh assessments wherever they are used. Synthetic providers and isolated accounts only."""

import json
from types import SimpleNamespace

import pytest
from test_job_verdict import VERDICT, _ai, _run
from test_jobs_page import add_job

from app import job_verdict, matching, profile, ranking, runtime, store, systemone, tasks
from app.scoring import digests


def keys(job):
    return (
        digests.job_match_digest("profile", job),
        systemone.signals_key(job, "public"),
        systemone.facts_key(job),
    )


@pytest.mark.parametrize("field", ["hours", "company", "location", "title", "description"])
def test_changed_job_invalidates_every_assessment_even_when_the_feed_hash_is_reused(client, field):
    job_id = add_job()
    job = dict(store.get_job(job_id))
    store.upsert_job({**job, field: "Nieuw"})
    old = keys(job)
    new = keys(store.get_job(job_id))
    assert all(a != b for a, b in zip(old, new, strict=True))


def test_votes_never_invalidate_paid_keys_and_coordinates_only_affect_the_matcher(client):
    job_id = add_job()
    job = dict(store.get_job(job_id))
    expected = keys(job)
    assert keys({**job, "vote": -1, "rank_score": 1, "status": "ignored"}) == expected
    moved = keys({**job, "lat": 51.5, "lon": 4.5})
    assert moved[0] != expected[0] and moved[1:] == expected[1:]
    assert keys(store.light_job_states()[0]) == expected
    assert "Uren: 24 uur" in matching.verdict_prompt(job, {}, "")
    assert systemone.signals_key(job, "x" * 600) == systemone.signals_key(job, "x" * 600 + "unused")


def test_stale_verdict_does_not_hide_pending_work_or_prevent_replacement(client, monkeypatch):
    _ai(monkeypatch, VERDICT)
    job_id = add_job(rank=5)  # a stale low rank must not block the worker after the page requested work
    store.update_job_match(job_id, 98, '{"why":"verouderde uitleg"}', "old")
    original = store.get_job(job_id)
    assert all(ranking.for_display(original)[name] is None for name in ("match_reason", "match_score", "rank_score"))
    assert "verouderde uitleg" not in client.get("/jobs").text
    page = client.get(f"/jobs/{job_id}").text
    assert "verouderde uitleg" not in page and "We beoordelen deze vacature" in page
    assert job_verdict.state(original)["pending"]
    assert _run() == 1
    assert store.get_job(job_id)["match_score"] == 72
    assert "Veel klantcontact en planning" in client.get(f"/jobs/{job_id}/oordeel").text
    assert not job_verdict.deeper(store.get_job(job_id))


def test_explicit_deeper_request_can_replace_a_stale_verdict(client, monkeypatch):
    _ai(monkeypatch, VERDICT)
    job_id = add_job()
    store.update_job_match(job_id, 99, "oud", "stale")
    assert job_verdict.deeper(store.get_job(job_id))
    assert _run() == 1 and not job_verdict.wanted(job_id)
    assert store.get_job(job_id)["match_score"] == 72


def test_stale_components_do_not_reenter_the_rank_after_a_vote(monkeypatch):
    job_id = add_job()
    store.update_job_match(job_id, 95, "oud", "stale")
    store.update_job_signals(job_id, 88, '{"fit":95,"confidence":1}', "stale", 1)
    store.meta_set(ranking.PARTS_KEY, json.dumps({str(job_id): [40, 95, 95]}))
    monkeypatch.setattr(ranking.taste, "scores", lambda *args: {})
    ranking.after_vote(job_id)
    job = store.get_job(job_id)
    assert ranking.for_display(job)["rank_score"] is None
    assert ranking.for_display(job)["typed_signals"] is None
    assert tasks.run_one(resolve_owner=lambda owner: {"id": owner, "username": "fixture"})
    job = store.get_job(job_id)
    assert ranking.for_display(job)["rank_score"] == 40
    assert ranking.route_of(job, matching.current_digest()).code != "sure"


def test_rerank_preserves_a_current_rank_when_old_answers_stay_cached(monkeypatch):
    monkeypatch.setattr(ranking.taste, "scores", lambda *args: {})
    outdated, voted = add_job("Oud"), add_job("Gekozen")
    digest = matching.current_digest()
    store.update_job_signals(voted, 95, '{"fit":95,"confidence":1}', "stale", 1)
    store.update_job_match(voted, 10, "huidig", digests.job_match_digest(digest, store.get_job(voted)))
    store.set_job_vote(voted, 1)
    store.update_job_match(outdated, 99, "oud", "stale")
    assert ranking.for_display(store.get_job(outdated))["rank_score"] is None
    ranking.rerank_all(route=False)
    voted_row = ranking.for_display(store.get_job(voted))
    assert voted_row["rank_score"] == 80 and voted_row["match_score"] == 10
    assert voted_row["typed_signals"] is None
    old_row = ranking.for_display(store.get_job(outdated))
    assert old_row["rank_score"] is not None and old_row["match_score"] is None
    # Neither a profile change nor an edit to the vacancy can inherit the marker.
    assert ranking.for_display(store.get_job(outdated), "different")["rank_score"] is None
    store.upsert_job({**store.get_job(outdated), "hours": "33 uur"})
    assert ranking.for_display(store.get_job(outdated))["rank_score"] is None


@pytest.mark.parametrize("quick", [True, False])
def test_known_hours_conflicts_do_not_use_a_fit_slot_or_a_verdict(client, monkeypatch, quick):
    from test_shared_facts import FakeJev

    profile.write_preferences({"hard_filters": {"hours_min": 24, "hours_max": 32}})
    unavailable, possible = add_job("Voltijd", rank=99), add_job("Deeltijd", rank=75)
    store.upsert_job({**store.get_job(unavailable), "hours": "40 uur"})
    jev, prompts = FakeJev(), []
    monkeypatch.setattr(matching, "current_digest", lambda *args: "test")
    monkeypatch.setattr(ranking, "rerank_all", lambda *args, **kwargs: None)
    monkeypatch.setattr(systemone, "enabled", lambda: quick)
    monkeypatch.setattr(systemone, "decide", jev)
    monkeypatch.setenv("SYSTEMONE_FIT_TOP", "1")

    def generate(prompt, **kwargs):
        prompts.append(prompt)
        return json.dumps(VERDICT), {}

    summary = matching.match_jobs(SimpleNamespace(generate=generate))
    assert summary["matched"] == 1 and "Deeltijd" in prompts[0]
    assert all("Voltijd" not in state for state, _ in jev.calls)
    if quick:
        assert ranking.signals_of(store.get_job(possible))["fit"] is not None
    assert ranking.route_of(store.get_job(unavailable), "test").code == "limits"
    assert {job["id"] for job in store.list_jobs_page(10, list_filters={"ruimer": True})} == {unavailable, possible}


def test_stale_signals_do_not_feed_the_hard_filter_rules(client):
    job = dict(store.get_job(add_job()))
    prefs = {"hard_filters": {"no_phone_main": True}}
    baseline = ranking.rank_for(job, prefs, {})[0]
    stale = {**job, "typed_signals": '{"noul":{"phone_sales_main":0.95}}', "signals_key": "old"}
    assert ranking.rank_for(stale, prefs, {}, ranking.current_signals(stale))[0] == baseline
    current = {**stale, "signals_key": systemone.signals_key(job, "")}
    assert ranking.rank_for(current, prefs, {}, ranking.current_signals(current))[0] < baseline


def test_grade_probability_is_separate_from_routing_confidence(client, monkeypatch):
    _ai(monkeypatch, VERDICT)
    job_id = add_job()
    signals = systemone.signals_from_answers({"fit": {
        "type": "score", "score": 3.4, "probabilities": {"2": 0.05, "3": 0.5, "4": 0.45},
    }})
    assert signals["confidence"] == 0.95 and signals["grade_confidence"] == 0.5
    key = systemone.signals_key(store.get_job(job_id), "")
    store.update_job_signals(job_id, 80, json.dumps(signals), key, signals["confidence"])
    page = client.get(f"/jobs/{job_id}").text
    assert "Gewicht voor dit oordeel" not in page and "95% zeker" not in page
    assert systemone.signals_from_answers({"fit": {"score": 3}, "category": {"confidence": 1}})["escalate"]


@pytest.mark.parametrize("usage", [{"cost_usd": 0.5}, {"input_tokens": 20}])
def test_matcher_rechecks_the_shared_budget_after_each_answer(client, monkeypatch, usage):
    monkeypatch.setenv("MATCH_DAILY_BUDGET_USD", "0.5")
    monkeypatch.setenv("AI_DAILY_TOKEN_LIMIT", "20")
    monkeypatch.setattr(systemone, "enabled", lambda: False)
    monkeypatch.setattr(matching, "current_digest", lambda *args: "test")
    monkeypatch.setattr(ranking, "rerank_all", lambda *args, **kwargs: None)
    for index in range(3):
        add_job(f"Baan {index}")
    calls = []

    def generate(*args, **kwargs):
        calls.append(1)
        return json.dumps(VERDICT), usage

    summary = matching.match_jobs(SimpleNamespace(generate=generate), limit=3)
    assert summary["budget_reached"] and summary["failed"] == 0
    assert len(calls) == summary["matched"] == summary["escalated"] == 1


@pytest.mark.parametrize("batch", [False, True])
def test_quick_assessment_stops_between_facts_and_personal_fit(client, monkeypatch, batch):
    job_id = add_job()
    monkeypatch.setenv("MATCH_DAILY_BUDGET_USD", "0.05")
    monkeypatch.setattr(systemone, "enabled", lambda: True)
    monkeypatch.setattr(ranking, "rerank_all", lambda *args, **kwargs: None)
    monkeypatch.setattr(systemone, "decide", lambda *args, **kwargs: ({"answers": {}}, {"cost_usd": 0.05}, 1))
    if batch:
        summary = {"signals": 0, "errors": []}
        assert matching._system_one_round(profile.read_preferences(), {}, "test", summary) == "budget"
        assert summary["budget_reached"] and not summary["errors"]
    else:
        assert matching.signal_one(store.get_job(job_id), digest_base="test") is None
    assert store.daily_usage_calls("systemone") == 1
    assert store.get_job_facts(job_id) and store.get_job(job_id)["typed_signals"] is None


def test_provider_failure_has_a_safe_queue_result(client, monkeypatch):
    _ai(monkeypatch, "private provider output")
    job_id = add_job()
    assert job_verdict.deeper(store.get_job(job_id))
    assert tasks.run_one(resolve_owner=runtime._resolve_task_owner)
    result = tasks.latest(job_verdict.KIND, owner=job_verdict.tenancy.user_id(), key=job_verdict._key(job_id))
    assert result["status"] == "error" and "private" not in result["error"]
    assert job_verdict.state(store.get_job(job_id))["failed"]


def test_quick_provider_failures_are_counted(client, monkeypatch):
    add_job()
    monkeypatch.setattr(ranking, "rerank_all", lambda *args, **kwargs: None)

    def fail(*args, **kwargs):
        raise systemone.SystemOneError("private")

    monkeypatch.setattr(systemone, "decide", fail)
    summary = {"signals": 0, "errors": []}
    matching._system_one_round(profile.read_preferences(), {}, "test", summary)
    assert summary["failed"] == 1 and "private" not in str(summary["errors"])


def test_vote_cannot_certify_stale_signal_penalty_on_another_vacancy(monkeypatch):
    monkeypatch.setattr(ranking.taste, "scores", lambda *args: {})
    old, chosen = add_job("Voorheen verkoop"), add_job("Planner")
    profile.write_preferences({"hard_filters": {"no_phone_main": True}})
    signal = json.dumps({"noul": {"phone_sales_main": 0.95}})
    key = systemone.job_signals_key(store.get_job(old), systemone.signals_digest())
    store.update_job_signals(old, 0, signal, key, 1)
    ranking.rerank_all(route=False)
    penalized = store.get_job(old)["rank_score"]
    store.upsert_job({**store.get_job(old), "description": "Geen belwerk meer"})
    store.set_job_vote(chosen, 1)
    ranking.after_vote(chosen)
    assert ranking.for_display(store.get_job(old))["rank_score"] is None
    assert tasks.run_one(resolve_owner=lambda owner: {"id": owner, "username": "fixture"})
    fresh = ranking.for_display(store.get_job(old))["rank_score"]
    assert fresh > penalized
    ranking.after_vote(chosen)
    assert ranking.for_display(store.get_job(old))["rank_score"] == fresh


def test_vacancy_does_not_expose_internal_scoring_diagnostics(client):
    job_id = add_job()
    signals = {"category": "internal_category", "fit": 75, "confidence": 0.9}
    store.update_job_signals(job_id, 80, json.dumps(signals), systemone.signals_key(store.get_job(job_id), ""), 0.9)
    page = client.get(f"/jobs/{job_id}").text
    for term in ("Technische details", "Gewicht voor de positieve", "internal_category", "Rangschikking"):
        assert term not in page
