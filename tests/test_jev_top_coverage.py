"""Jev batches keep going until the best-ranked vacancies are assessed, within the day's calls."""

from __future__ import annotations

import json

import pytest
from test_shared_facts import FakeJev, owner_id

from app import matching, profile, ranking, store, systemone, tenancy
from tests.test_jobs_page import add_job, client  # noqa: F401


@pytest.fixture()
def jev(client, monkeypatch):  # noqa: F811
    fake = FakeJev()
    monkeypatch.setattr(systemone, "enabled", lambda: True)
    monkeypatch.setattr(systemone, "decide", fake)
    monkeypatch.setattr(matching, "current_digest", lambda *a: "test")
    monkeypatch.setattr(ranking, "rerank_all", lambda *a, **kw: 0)
    monkeypatch.setenv("SYSTEMONE_DAILY_LIMIT", "100")
    monkeypatch.setenv("SYSTEMONE_BATCH", "2")  # one vacancy per batch: facts and fit
    monkeypatch.setenv("SYSTEMONE_FIT_TOP", "10")
    return fake


def three_jobs():
    for index, title in enumerate(("Hovenier", "Boomverzorger", "Groenbeheerder")):
        add_job(title, rank=90 - index)


def test_batches_keep_going_until_every_job_above_the_fit_line_has_its_answer(jev):
    three_jobs()
    with tenancy.scope({"id": owner_id()}):
        summary = matching.match_jobs(None)
        signalled = [job for job in store.list_jobs_for_matching() if ranking.signals_of(job)]
    assert summary["signals"] == 3 and len(signalled) == 3
    assert len(jev.calls) == 6  # three batches of two, not one batch of two


def test_the_daily_limit_still_ends_the_batches(jev, monkeypatch):
    monkeypatch.setenv("SYSTEMONE_DAILY_LIMIT", "3")
    three_jobs()
    with tenancy.scope({"id": owner_id()}):
        summary = matching.match_jobs(None)
    assert len(jev.calls) == 3 and summary["signals"] == 2  # the second vacancy got facts only


@pytest.mark.parametrize("batch", [2, 4])
def test_a_failing_jev_stops_at_the_batch_or_three_failures_and_does_not_loop(jev, monkeypatch, batch):
    monkeypatch.setenv("SYSTEMONE_BATCH", str(batch))
    attempted = []

    def broken(state, questions=None, model=None):
        attempted.append(state)
        raise RuntimeError("down")

    monkeypatch.setattr(systemone, "decide", broken)
    three_jobs()
    add_job("Geen vierde poging", rank=30)
    with tenancy.scope({"id": owner_id()}):
        summary = matching.match_jobs(None)
    assert len(attempted) == summary["failed"] == min(batch, 3)
    if batch >= 3:
        assert summary["errors"][-1] == "systemone gestopt na 3 opeenvolgende fouten"
        assert summary["errors"].count("systemone gestopt na 3 opeenvolgende fouten") == 1


def test_a_batch_that_answers_nothing_does_not_loop(jev, monkeypatch):
    monkeypatch.setenv("SYSTEMONE_BATCH", "0")
    reranks = []
    monkeypatch.setattr(ranking, "rerank_all", lambda *a, **kw: reranks.append(1))
    three_jobs()
    with tenancy.scope({"id": owner_id()}):
        matching.match_jobs(None)
    assert jev.calls == [] and len(reranks) <= 3  # one Jev round plus the two reranks of the match round


def test_a_covered_top_runs_one_round_only(jev):
    three_jobs()
    with tenancy.scope({"id": owner_id()}):
        matching.match_jobs(None)
        before = len(jev.calls)
        matching.match_jobs(None)
    assert len(jev.calls) == before


def test_the_overview_names_an_account_whose_top_waits_for_jev(client):  # noqa: F811
    from test_auth_events import _bootstrap_password, _full_app_client

    owner = owner_id()
    with tenancy.scope({"id": owner}):
        profile.write_profile("# CV\n\n## Over mij\nHovenier.\n", "test")
        store.meta_set("top_wait", json.dumps({"waiting": 179, "of": 200}))
    admin = _full_app_client("admin", _bootstrap_password("admin"))
    html = admin.get("/admin").text
    assert "179 van de 200 best gerangschikte vacatures wachten nog op een snelle beoordeling" in html
    assert 'href="/admin/ai">AI</a>' in html
    with tenancy.scope({"id": owner}):
        store.meta_set("top_wait", json.dumps({"waiting": 5, "of": 200}))  # between two batches: normal
    assert "best gerangschikte vacatures" not in admin.get("/admin").text


@pytest.mark.parametrize("single", [True, False])
def test_in_flight_provider_answer_never_overrides_new_vote(jev, monkeypatch, single):
    job_id = add_job("Planner")

    def decide(state, questions=None, model=None):
        if "fit" in questions:
            store.set_job_vote(job_id, -1)
            store.set_rank_scores({job_id: 7})
        return jev(state, questions, model)

    monkeypatch.setattr(systemone, "decide", decide)
    with tenancy.scope({"id": owner_id()}):
        if single:
            matching.signal_one(dict(store.get_job(job_id)))
        else:
            matching.match_jobs(None)
        row = store.get_job(job_id)
        assert row["vote"] == -1 and row["rank_score"] == 7
        assert ranking.signals_of(row)["fit"] is not None


@pytest.mark.parametrize("bad_fit", [{}, {"score": False}, {"score": True}, {"score": "NaN"}])
def test_incomplete_fit_is_retried_only_on_next_run_and_reuses_facts(jev, monkeypatch, bad_fit):
    three_jobs()

    def incomplete(state, questions=None, model=None):
        data, usage, elapsed = jev(state, questions, model)
        if "fit" in questions:
            data["answers"]["fit"] = {**bad_fit, "confidence": 0.95}
        return data, usage, elapsed

    monkeypatch.setattr(systemone, "decide", incomplete)
    with tenancy.scope({"id": owner_id()}):
        assert matching.match_jobs(None)["failed"] == 3
        assert len(jev.calls) == 6
        jobs = store.list_jobs_for_matching()
        # Remember the snapshot but leave the unanswered question eligible.
        assert all(ranking.signals_current(j) and ranking.signals_of(j)["fit"] is None for j in jobs)
        monkeypatch.setattr(systemone, "decide", jev)
        matching.match_jobs(None)
        assert len(jev.calls) == 9
        assert all(ranking.signals_of(j)["fit"] is not None for j in store.list_jobs_for_matching())
        matching.match_jobs(None)
        assert len(jev.calls) == 9


def test_missing_score_cannot_trigger_automatic_rounds_of_charges(jev, monkeypatch):
    from app import runtime, tasks, workflows

    def incomplete(state, questions=None, model=None):
        data, usage, elapsed = jev(state, questions, model)
        data["answers"].pop("fit", None)
        return data, usage, elapsed

    add_job("Planner")
    monkeypatch.setattr(systemone, "decide", incomplete)
    monkeypatch.setattr(runtime, "manager", None)
    monkeypatch.setenv("MATCH_AUTO_ROUNDS", "5")
    with tenancy.scope({"id": owner_id()}):
        assert isinstance(workflows._run_match(), tasks.Failed)
        assert len(jev.calls) == 2


@pytest.mark.parametrize("malformed", [{"fit": {"confidence": None}, "category": {"confidence": None}}, ["bad"], None])
def test_malformed_fit_fields_do_not_trigger_a_second_paid_attempt(jev, monkeypatch, malformed):
    from app import runtime, tasks, workflows

    def incomplete(state, questions=None, model=None):
        data, usage, elapsed = jev(state, questions, model)
        if "fit" in questions and len(jev.calls) == 2:
            data["answers"] = malformed
        return data, usage, elapsed

    add_job("First")
    add_job("Second")
    monkeypatch.setattr(runtime, "manager", None)
    monkeypatch.setattr(systemone, "decide", incomplete)
    monkeypatch.setenv("MATCH_AUTO_ROUNDS", "3")
    monkeypatch.setenv("SYSTEMONE_BATCH", "4")
    with tenancy.scope({"id": owner_id()}):
        assert isinstance(workflows._run_match(), tasks.Failed)
        assert len(jev.calls) == 4
        assert systemone.signals_from_answers({"fit": {"score": 2, "probabilities": [0.2]}})["confidence"] == 0


def test_genuine_zero_and_invalid_probability_types_are_distinct():
    signals = systemone.signals_from_answers({
        "fit": {"score": 0, "confidence": True, "probabilities": {"0": True}},
        "phone_sales_main": {"type": "noul", "noul": "NaN"},
    })
    assert signals["fit"] == 0 and signals["confidence"] == 0
    assert signals["grade_confidence"] is None and not signals["noul"]


def test_personal_answer_returned_with_shared_facts_cannot_fill_a_missing_fit(jev, monkeypatch):
    job_id = add_job("Planner")

    def unexpected(state, questions=None, model=None):
        data, usage, elapsed = jev(state, questions, model)
        if "fit" in questions:
            data["answers"].pop("fit")
        else:
            data["answers"]["fit"] = {"score": 4, "confidence": 1}
        return data, usage, elapsed

    monkeypatch.setattr(systemone, "decide", unexpected)
    with tenancy.scope({"id": owner_id()}):
        matching.match_jobs(None)
        assert "fit" not in store.get_job_facts(job_id)["answers"]
        assert ranking.signals_of(store.get_job(job_id))["fit"] is None


@pytest.mark.parametrize("cached", [True, False])
def test_malformed_paid_response_consumes_the_last_batch_slot(jev, monkeypatch, cached):
    job_ids = [add_job("First"), add_job("Second")]
    monkeypatch.setenv("SYSTEMONE_BATCH", "1")
    monkeypatch.setenv("SYSTEMONE_ROUNDS", "1")

    def malformed(state, questions=None, model=None):
        data, usage, elapsed = jev(state, questions, model)
        data["answers"] = None
        return data, usage, elapsed

    monkeypatch.setattr(systemone, "decide", malformed)
    with tenancy.scope({"id": owner_id()}):
        if cached:
            for job_id in job_ids:
                store.save_job_facts(job_id, systemone.facts_key(store.get_job(job_id)), {})
        assert matching.match_jobs(None)["failed"] == 1
        assert len(jev.calls) == store.daily_usage_calls("systemone") == 1
        assert ("fit" in jev.calls[0][1]) is cached
