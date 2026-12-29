"""Specific feedback does not generalise, and quality metrics use independent evidence."""

import json

import numpy as np
import pytest

from app import feedback, job_index, judgements, ranking, store, systemone, taste, tenancy
from app.scoring.digests import current_digest, job_match_digest
from scripts import matching_quality as quality
from tests.test_jobs_page import add_job


@pytest.fixture
def reranks(monkeypatch):
    calls = []
    monkeypatch.setattr(ranking, "after_vote", calls.append)
    monkeypatch.setattr(judgements.tasks, "enqueue", lambda *args, **kwargs: None)
    return calls


@pytest.mark.parametrize("reason", ["ver", "uren", "salaris", "eisen", "zwaar"])
def test_a_specific_no_updates_the_profile_and_keeps_this_job_down_only(reason, reranks):
    job_id = add_job()
    judgements.answer(job_id, "nee")
    assert feedback.load()["disliked_sources"] == {"test": 1}
    assert judgements.set_reason(job_id, reason)
    data = feedback.load()
    assert data["counts"] == {"up": 0, "down": 1}
    assert not any(data[key] for key in ("disliked_keywords", "disliked_companies", "disliked_titles", "disliked_sources"))
    assert feedback.rule_adjust("Groenmedewerker", "Testbedrijf", "test", data) == (0.0, [])
    assert store.get_job(job_id)["vote"] == -1
    assert reranks == [job_id, job_id]


def test_wrong_type_of_work_keeps_the_work_signal_only(reranks):
    job_id = add_job()
    judgements.answer(job_id, "nee")
    assert judgements.set_reason(job_id, "soort")
    data = feedback.load()
    assert data["disliked_titles"] == ["Groenmedewerker"]
    assert not data["disliked_companies"] and not data["disliked_sources"]
    assert taste.label(store.get_job(job_id), False, "soort") == (5.0, 3.0)


@pytest.mark.parametrize("action", ["ignored", "down"])
def test_contextual_no_does_not_drag_neighbours_down(action, reranks, monkeypatch):
    ids = [add_job(title=f"Planner {index}") for index in range(4)]
    monkeypatch.setattr(job_index, "load", lambda: (np.array(ids), np.eye(4, dtype=np.float32)))
    store.set_job_vote(ids[0], 1)
    store.set_job_vote(ids[1], 1)
    if action == "ignored":
        store.update_job_status(ids[2], action)
    else:
        store.set_job_vote(ids[2], -1)

    def scores():
        return taste.scores([store.get_job(i) for i in ids], {}, lambda _: False)

    assert scores()  # three labels meet the minimum
    assert judgements.set_reason(ids[2], "uren")
    assert scores() == {}  # only the two unrelated positives remain


@pytest.mark.parametrize("new_vote", [0, 1, -1])
def test_replacing_a_vote_clears_only_its_active_reason(new_vote, reranks):
    job_id = add_job(rank=73)
    judgements.answer(job_id, "nee")
    assert judgements.set_reason(job_id, "ver")
    with tenancy.scope({"id": "other"}):
        assert feedback.negative_reasons() == {}
        store.set_job_vote(job_id, 1)
    assert judgements.reason_of(job_id) == "ver"
    store.set_job_vote(job_id, new_vote)
    assert "reason" not in judgements._record(job_id) and "reason_at" not in judgements._record(job_id)
    assert judgements._record(job_id)["rank_before"] == 73
    assert [row["value"] for row in store.list_job_events(job_id, kind="reason")] == ["ver"]


def test_old_feedback_profile_is_rebuilt_with_current_reasons(reranks):
    job_id = add_job()
    judgements.answer(job_id, "nee")
    assert judgements.set_reason(job_id, "ver")
    store.set_feedback_profile({"disliked_companies": ["Testbedrijf"]})
    assert feedback.load()["disliked_companies"] == []


def test_report_measures_pre_vote_rank_without_paid_verdicts_and_counts_accepted(reranks, capsys):
    high, low, accepted = add_job("A", rank=90), add_job("B", rank=10), add_job("C")
    judgements.answer(low, "ja")
    judgements.answer(high, "nee")
    store.set_rank_scores({high: 10, low: 90})
    store.update_job_status(accepted, "accepted")
    assert taste.label(store.get_job(accepted), False) == (85.0, 2.0)
    assert quality.main([]) == 0
    out = capsys.readouterr().out
    assert "jobs with an LLM verdict: 0" in out
    assert "judged by the person: 3 (2 good, 1 not)" in out
    assert "rank when asked AUC 0.00 over 2" in out


def _assessed_job(value):
    job_id = add_job(str(value))
    job = store.get_job(job_id)
    store.update_job_match(job_id, value, "", job_match_digest(current_digest(), job))
    key = systemone.job_signals_key(job, systemone.signals_digest())
    store.update_job_signals(job_id, value, json.dumps({"fit": 100 - value}), key, 0.9)
    return job_id


def test_small_sample_reports_the_actual_denominator_and_excludes_blended_and_calibrated_scores(monkeypatch, capsys):
    parts = {}
    for value in (20, 40, 80):
        job_id = _assessed_job(value)
        parts[job_id] = [100 - value, value, value]
    store.meta_set(ranking.PARTS_KEY, json.dumps(parts))
    monkeypatch.setattr(quality, "route_report", lambda _: None)
    assert quality.main([]) == 0
    out = capsys.readouterr().out
    assert out.count("3/3 (100%)") == 2 and "3/20" not in out
    assert "rank correlation (rules vs LLM): -1.000" in out
    assert "rank correlation (raw Jev fit vs LLM): -1.000" in out


def test_quality_excludes_stale_keys_and_reports_the_remaining_pairs(monkeypatch, capsys):
    fresh, verdict, signals, rules = [_assessed_job(value) for value in (60, 70, 80, 90)]
    store.update_job_match(verdict, 70, "", "outdated")
    store.update_job_signals(signals, 80, json.dumps({"fit": 20}), "outdated", 0.9)
    store.meta_set(ranking.PARTS_KEY, json.dumps({
        fresh: [40, 60, 60], verdict: [30, 70, 70], signals: [20, 80, 80], rules: [10, 90, 75],
    }))
    monkeypatch.setattr(quality, "route_report", lambda _: None)
    assert quality.main([]) == 0
    out = capsys.readouterr().out
    assert "3 current of 4 stored" in out
    assert "excluded stale verdicts: 1, stale Jev signals: 1, stale rule parts: 1" in out
    assert "jobs with both rules and LLM verdict: 1" in out
    assert "jobs with both raw Jev fit and LLM verdict: 2" in out


def test_constant_scores_have_no_correlation_even_if_database_order_matches():
    rows = [{"score": 50, "llm": value} for value in (10, 20, 30)]
    assert quality.spearman(rows, "score", "llm") is None


def test_daily_baselines_are_captured_before_votes_and_use_identical_pairs(reranks, capsys):
    high = add_job("A", date="2026-01-01", rank=90)
    low = add_job("B", date="2026-01-02", rank=10)
    other = add_job("Not asked", rank=98)
    store.meta_set(judgements.ROUND_KEY, json.dumps({"ids": [high, low]}))
    judgements.answer(high, "ja")
    judgements.answer(low, "nee")
    judgements.answer(other, "nee")
    store.set_rank_scores({high: 12, low: 99})
    quality.main([])
    text = capsys.readouterr().out
    assert "same daily sample (2," in text
    assert "newest AUC 0.00" in text and "rules only AUC 0.50" in text and "full rank AUC 1.00" in text
