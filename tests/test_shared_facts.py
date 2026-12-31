"""Vacancy facts are asked once for everyone; personal fit only for promising jobs."""

import pytest

from app import auth, matching, profile, ranking, store, systemone, tenancy
from tests.test_jobs_page import add_job

real_decide = systemone.decide


class FakeJev:
    def __init__(self):
        self.calls = []

    def __call__(self, state, questions=None, model=None):
        self.calls.append((state, sorted(questions)))
        answers = {}
        for key, question in questions.items():
            if question["type"] == "noul":
                answers[key] = {"type": "noul", "noul": 0.9}
            elif question["type"] == "score":
                answers[key] = {"type": "score", "score": 3, "confidence": 0.9}
            else:
                answers[key] = {"type": "choice", "choice": "overig", "confidence": 0.9}
        return {"answers": answers}, {"input_tokens": 10, "output_tokens": 1}, 5


def owner_id():
    with store.connect() as con:
        return con.execute("SELECT id FROM users WHERE username='test'").fetchone()["id"]


@pytest.fixture()
def jev(client, monkeypatch):
    fake = FakeJev()
    monkeypatch.setattr(systemone, "enabled", lambda: True)
    monkeypatch.setattr(systemone, "decide", fake)
    monkeypatch.setattr(matching, "current_digest", lambda *a: "test")
    monkeypatch.setattr(ranking, "rerank_all", lambda *a, **kw: 0)
    monkeypatch.setattr(ranking, "escalation_candidates", lambda *a: [])
    monkeypatch.setenv("SYSTEMONE_DAILY_LIMIT", "1000")
    monkeypatch.setenv("SYSTEMONE_BATCH", "1000")
    return fake


def run():
    summary = {"signals": 0, "errors": []}
    matching._system_one_round(profile.read_preferences(), {}, "test", summary)
    return summary


def fact_calls(jev):
    return [call for call in jev.calls if "fit" not in call[1]]


def fit_calls(jev):
    return [call for call in jev.calls if "fit" in call[1]]


def test_first_pass_asks_facts_and_fit_and_keeps_the_signal_format(jev):
    job_id = add_job()
    with tenancy.scope({"id": owner_id()}):
        run()
        signals = ranking.signals_of(store.get_job(job_id))
    assert signals["fit"] == 75.0
    assert signals["noul"]["phone_sales_main"] == 0.9
    assert signals["category"] == "overig"
    assert len(fact_calls(jev)) == 1 and len(fit_calls(jev)) == 1


def test_facts_call_carries_no_profile_or_preferences(jev):
    add_job()
    with tenancy.scope({"id": owner_id()}):
        profile.merge_sections({"Over mij": "UNIEK_PROFIEL"})
        run()
    assert "UNIEK_PROFIEL" not in fact_calls(jev)[0][0]
    assert "Voorkeuren" not in fact_calls(jev)[0][0]
    assert "UNIEK_PROFIEL" in fit_calls(jev)[0][0]


def test_second_round_costs_nothing(jev):
    add_job()
    with tenancy.scope({"id": owner_id()}):
        run()
        jev.calls.clear()
        assert run()["signals"] == 0
    assert not jev.calls


def test_profile_edit_reuses_facts_and_only_asks_fit_again(jev):
    add_job()
    with tenancy.scope({"id": owner_id()}):
        run()
        jev.calls.clear()
        profile.merge_sections({"Over mij": "Nieuw profiel"})
        run()
    assert not fact_calls(jev)
    assert len(fit_calls(jev)) == 1


def test_changed_vacancy_asks_facts_again(jev):
    job_id = add_job()
    with tenancy.scope({"id": owner_id()}):
        run()
        jev.calls.clear()
        with store.connect() as con:
            con.execute("UPDATE jobs SET content_hash='anders' WHERE id=?", (job_id,))
        run()
    assert len(fact_calls(jev)) == 1


def test_second_account_shares_facts(jev):
    add_job()
    with tenancy.scope({"id": owner_id()}):
        run()
    jev.calls.clear()
    auth._insert_user("second", "second", "Tweede", "user", "second-password-1")
    with tenancy.scope({"id": "second"}):
        run()
    assert not fact_calls(jev)
    assert len(fit_calls(jev)) == 1


def test_personal_fit_only_for_best_ranked_jobs(jev, monkeypatch):
    monkeypatch.setenv("SYSTEMONE_FIT_TOP", "1")
    best = add_job("Beste", rank=90)
    other = add_job("Ander", rank=10)
    with tenancy.scope({"id": owner_id()}):
        run()
        assert ranking.signals_of(store.get_job(best))["fit"] is not None
        lower = ranking.signals_of(store.get_job(other))
        assert lower["fit"] is None and lower["noul"]
        jev.calls.clear()
        run()
    assert not jev.calls


def test_job_rising_into_the_top_gets_its_fit_later(jev, monkeypatch):
    monkeypatch.setenv("SYSTEMONE_FIT_TOP", "1")
    add_job("Beste", rank=90)
    other = add_job("Ander", rank=10)
    with tenancy.scope({"id": owner_id()}):
        run()
        jev.calls.clear()
        store.set_rank_scores({other: 99})
        run()
        assert ranking.signals_of(store.get_job(other))["fit"] is not None
    assert not fact_calls(jev)


def test_daily_limit_counts_every_call_and_best_jobs_go_first(jev, monkeypatch):
    monkeypatch.setenv("SYSTEMONE_DAILY_LIMIT", "2")
    best = add_job("Beste", rank=90)
    other = add_job("Ander", rank=10)
    with tenancy.scope({"id": owner_id()}):
        run()
        assert store.get_job(best)["typed_signals"]
        assert not store.get_job(other)["typed_signals"]
        jev.calls.clear()
        run()
    assert not jev.calls


def test_existing_answers_become_facts_without_a_call(jev):
    job_id = add_job()
    with tenancy.scope({"id": owner_id()}):
        preferences = profile.read_preferences()
        excerpt = profile.read_public_excerpt(4000)
        questions = systemone.questions_for(preferences)
        job = store.get_job(job_id)
        key = systemone.signals_key(job, excerpt, preferences=preferences, questions=questions)
        store.update_job_signals(
            job_id, 50, '{"fit": 60, "confidence": 0.9, "noul": {"guidance": 0.2}}', key, 0.9
        )
        run()
        assert not jev.calls
        saved = store.load_job_facts()[job_id]
        assert saved["answers"]["guidance"]["noul"] == 0.2
        profile.merge_sections({"Over mij": "Nieuw"})
        run()
    assert not fact_calls(jev)


def test_failures_stop_after_three_without_saving_rubbish(jev, monkeypatch):
    def broken(*args, **kwargs):
        raise systemone.SystemOneError("down")

    monkeypatch.setattr(systemone, "decide", broken)
    for number in range(5):
        add_job(f"Baan {number}")
    with tenancy.scope({"id": owner_id()}):
        summary = run()
        assert not store.load_job_facts()
    assert any("gestopt" in item for item in summary["errors"])


def test_adding_facts_does_not_invalidate_existing_signal_keys():
    job = {"content_hash": "x"}
    preferences = {"tracks": []}
    first = systemone.signals_key(job, "", preferences=preferences)
    assert first == systemone.signals_key(job, "", preferences=preferences)
    assert systemone.QUESTION_VERSION == "s1-account-categories-v1"
    assert set(systemone.QUESTIONS) == {*systemone.facts_questions(), *systemone.PERSONAL_IDS}


def test_running_out_of_calls_never_wipes_a_fit(jev, monkeypatch):
    job_id = add_job()
    with tenancy.scope({"id": owner_id()}):
        run()
        assert ranking.signals_of(store.get_job(job_id))["fit"] is not None
        profile.merge_sections({"Over mij": "Nieuw profiel"})  # the fit is due again
        monkeypatch.setenv("SYSTEMONE_DAILY_LIMIT", "0")
        jev.calls.clear()
        run()
        assert not jev.calls
        assert ranking.signals_of(store.get_job(job_id))["fit"] is not None


def test_empty_facts_wait_for_another_run_and_do_not_rebuy_fit(jev, monkeypatch):
    job_id = add_job()
    monkeypatch.setenv("SYSTEMONE_BATCH", "1")
    monkeypatch.setenv("SYSTEMONE_ROUNDS", "5")

    def empty_first(state, questions=None, model=None):
        data, usage, elapsed = jev(state, questions, model)
        if len(jev.calls) == 1:
            data["answers"] = {}
        return data, usage, elapsed

    from app import runtime, workflows

    monkeypatch.setattr(runtime, "manager", None)
    monkeypatch.setenv("MATCH_AUTO_ROUNDS", "3")
    monkeypatch.setattr(systemone, "decide", empty_first)
    with tenancy.scope({"id": owner_id()}):
        assert workflows._run_match() is None
        assert len(fact_calls(jev)) == len(fit_calls(jev)) == 1
        before = ranking.signals_of(store.get_job(job_id))
        assert not before["noul"] and before["fit"] is not None
        assert workflows._run_match() is None
        after = ranking.signals_of(store.get_job(job_id))
        assert after["noul"]["phone_sales_main"] == 0.9
        assert {k: v for k, v in after.items() if k not in ("noul", "facts_confidence")} == {
            k: v for k, v in before.items() if k not in ("noul", "facts_confidence")
        }
        matching.match_jobs(None)
        assert len(fact_calls(jev)) == 2 and len(fit_calls(jev)) == 1
        assert store.daily_usage_calls("systemone") == 3


@pytest.mark.parametrize("fails", [True, False])
def test_shared_retry_consumed_once_even_after_error_or_restart(jev, monkeypatch, fails):
    job_id = add_job()
    auth._insert_user("second", "second", "Tweede", "user", "second-password-1")

    def still_empty(state, questions=None, model=None):
        data, usage, elapsed = jev(state, questions, model)
        if "fit" not in questions:
            if fails:
                raise systemone.SystemOneError("no response")
            data["answers"] = {}
        return data, usage, elapsed

    monkeypatch.setattr(systemone, "decide", still_empty)
    with tenancy.scope({"id": owner_id()}):
        key = systemone.facts_key(store.get_job(job_id))
        store.save_job_facts(job_id, key, {})
        run()
        assert store.get_job_facts(job_id)["retried"]
    store.init_db()
    with tenancy.scope({"id": "second"}):
        run()
        run()
        assert len(fact_calls(jev)) == 1
        store.save_job_facts(job_id, "edited", {})
        assert not store.claim_fact_retry(job_id, "edited")


def test_recovered_facts_reach_accounts_that_already_have_a_fit(jev, monkeypatch):
    job_id = add_job()
    auth._insert_user("second", "second", "Tweede", "user", "second-password-1")
    with tenancy.scope({"id": owner_id()}):
        store.save_job_facts(job_id, systemone.facts_key(store.get_job(job_id)), {})
        monkeypatch.setenv("SYSTEMONE_BATCH", "1")
        run()
        assert not fact_calls(jev) and not ranking.signals_of(store.get_job(job_id))["noul"]
    with tenancy.scope({"id": "second"}):
        monkeypatch.setenv("SYSTEMONE_BATCH", "2")
        run()
        assert len(fact_calls(jev)) == 1
    with tenancy.scope({"id": owner_id()}):
        jev.calls.clear()
        run()
        assert ranking.signals_of(store.get_job(job_id))["noul"] and not jev.calls


def test_recovery_requires_budget_and_a_still_eligible_job(jev, monkeypatch):
    job_id = add_job()
    with tenancy.scope({"id": owner_id()}):
        store.save_job_facts(job_id, systemone.facts_key(store.get_job(job_id)), {})
        monkeypatch.setenv("SYSTEMONE_DAILY_LIMIT", "0")
        run()
        assert not store.get_job_facts(job_id).get("retried") and not jev.calls
        monkeypatch.setenv("SYSTEMONE_DAILY_LIMIT", "10")
        store.update_job_status(job_id, "applied")
        run()
        assert not store.get_job_facts(job_id).get("retried") and not jev.calls


def test_only_one_worker_can_claim_empty_current_shared_facts(jev):
    from concurrent.futures import ThreadPoolExecutor

    job_id = add_job()
    store.save_job_facts(job_id, "old", {})
    assert not store.claim_fact_retry(job_id, "other")
    store.save_job_facts(job_id, "old", {"guidance": {"noul": 0}})
    assert not store.claim_fact_retry(job_id, "old")
    store.save_job_facts(job_id, "current", {})
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: store.claim_fact_retry(job_id, "current"), range(8))) == 1


@pytest.mark.parametrize("failure", ["cancel", "denied", "settle"])
def test_claim_is_freed_only_on_confirmed_pre_dispatch_denial(jev, monkeypatch, failure):
    from app import ai_budget

    class Reservation:
        def settle(self, usage):
            raise ai_budget.BudgetExceeded("already sent")

    def reserve(*args, **kwargs):
        if failure == "settle":
            return Reservation()
        if failure == "cancel":
            raise ai_budget.RequestCancelled()
        raise ai_budget.BudgetExceeded("no room")

    class Response:
        status_code = 200

        def json(self):
            return {}

    calls = []
    monkeypatch.setattr(systemone, "decide", real_decide)
    monkeypatch.setattr(systemone, "api_key", lambda: "fake")
    monkeypatch.setattr(ai_budget, "reserve", reserve)
    monkeypatch.setattr(systemone.httpx, "post", lambda *a, **kw: calls.append(1) or Response())
    job_id = add_job()
    with tenancy.scope({"id": owner_id()}):
        store.save_job_facts(job_id, systemone.facts_key(store.get_job(job_id)), {})
        run()
        assert bool(calls) == (failure == "settle")
        assert bool(store.get_job_facts(job_id).get("retried")) == bool(calls)
