"""Performance invariants independent of platform timing and process RSS."""

import gc
import json
import tracemalloc

import numpy as np
import pytest

from app import (
    feedback,
    job_index,
    matching,
    profile,
    ranking,
    store,
    systemone,
    taste,
)
from app.scoring import eligibility, wishes
from app.scoring.digests import job_match_digest
from app.scoring.route import Route, shortlist
from app.store import job_walk
from tests.factories import add_job


def test_full_ranking_does_not_hold_all_descriptions_and_search_text():
    count = 180
    for i in range(count):
        add_job(i, description="vacaturetekst " * 1200)
    ranking.refresh_travel()
    ranking.rerank_all(limit=2)
    gc.collect()
    tracemalloc.start()
    try:
        assert ranking.rerank_all(route=False) == count
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # Less than a single copy of the input. The old walk retained at least two.
    assert peak < count * 1200 * len("vacaturetekst ")
    assert len(json.loads(store.meta_get(ranking.PARTS_KEY))) == count


def test_streamed_calibration_matches_reference_and_uses_one_snapshot():
    prefs = profile.read_preferences()
    digest = "current"
    sd = systemone.signals_digest(preferences=prefs)
    for i in range(24):
        job = store.get_job(add_job(i))
        store.update_job_signals(job["id"], 0, json.dumps({"fit": i, "confidence": 1}),
                                 systemone.job_signals_key(job, sd), 1)
        store.update_job_match(job["id"], 2 * i + 1, "test", job_match_digest(digest, job))
    reference = store.list_jobs_for_matching()
    with job_walk.ranking_inputs() as (pairs, labels, rows):
        assert ranking.fit_calibration(pairs, digest, sd) == (2, 1)
        assert all({"description", "search_text"}.isdisjoint(row.keys()) for row in labels)
        store.set_job_vote(reference[-1]["id"], 1)
        assert [(r["id"], r["vote"]) for r in rows] == [(r["id"], 0) for r in reference]
    ranking.rerank_all(prefs, {}, digest, route=False)
    assert json.loads(store.meta_get("fit_calibration")) == {"slope": 2, "intercept": 1}
    assert [r["rank_score"] for r in store.list_jobs_for_matching()] == [
        ranking.rank_for(j, prefs, {}, ranking.current_signals(j, sd), digest, (2, 1))[0]
        for j in store.list_jobs_for_matching()
    ]


def test_provider_batches_preserve_newest_ties_visibility_and_only_load_selected_facts(monkeypatch):
    ids = [add_job(i) for i in range(7)]
    hidden = add_job(8)
    with store.connect() as con:
        con.execute("UPDATE jobs SET source_id='import:elsewhere' WHERE id=?", (hidden,))
    store.set_rank_scores({ids[1]: 99, ids[3]: 99, hidden: 100})
    store.save_job_facts(ids[3], "current", {"test": 1})
    batches = list(job_walk.matching_batches(size=3, ranked=True))
    assert [len(batch) for batch in batches] == [3, 3, 1]
    expected = [ids[i] for i in (3, 1, 6, 5, 4, 2, 0)]
    assert [j["id"] for batch in batches for j in batch] == expected
    assert hidden not in [r["id"] for r in store.light_job_states()]
    assert not store.load_job_facts(ids[:2])
    monkeypatch.setattr(matching, "matching_batches", lambda **kw: iter(batches))
    rows = list(matching._ranked_with_facts())
    assert rows[0][1]["answers"] == {"test": 1}
    assert all(facts is None for _, facts in rows[1:])


def test_route_shortlist_keeps_best_of_each_lane_and_preserves_rank_ties():
    sure = Route("act", "sure", "")
    llm = Route("escalate", "unsure", "")
    skip = Route("excluded", "limits", "")
    rows = [(sure, 90, 1), (llm, 80, 2), (skip, 100, 3), (llm, 80, 4),
            (llm, 91, 5), (sure, 90, 6), (llm, None, 7)]
    assert [row[2] for row in shortlist(iter(rows), 2, 1)] == [1, 5, 2]
    assert shortlist(iter(rows), 0, 0) == []


def test_rerank_reads_weights_once_and_does_not_rewrite_unchanged_scores(monkeypatch):
    ids = [add_job(i) for i in range(10)]
    calls = []
    read = ranking.read_weights
    monkeypatch.setattr(ranking, "read_weights", lambda: calls.append(1) or read())
    ranking.rerank_all(route=False)
    assert calls == [1]
    with store.connect() as con:
        con.execute("CREATE TRIGGER reject_noise BEFORE UPDATE OF rank_score ON job_states "
                    "WHEN old.rank_score IS new.rank_score BEGIN SELECT RAISE(FAIL,'duplicate'); END")
    ranking.rerank_all(route=False)
    store.set_rank_scores({ids[0]: 87})
    assert store.get_job(ids[0])["rank_score"] == 87


def test_shared_statistics_and_index_never_contain_private_imports(monkeypatch):
    public = add_job()
    private = add_job(2, description="Vertrouwelijk woordgeheim")
    with store.connect() as con:
        con.execute("UPDATE jobs SET source_id=? WHERE id=?", (store.import_source(), private))
        con.execute("INSERT OR REPLACE INTO meta VALUES('token_df_total','2')")
        con.execute("INSERT OR REPLACE INTO token_df VALUES('woordgeheim',1)")
    assert store.load_token_df() is None
    assert not store.common_tokens({"woordgeheim"}, 0.1)
    corpus, total = feedback._document_frequency()
    assert total == 1 and not corpus["woordgeheim"]
    monkeypatch.setattr(job_index, "model_available", lambda: True)
    monkeypatch.setattr(job_index, "embed", lambda texts, **kw: np.ones((len(texts), 4)))
    assert job_index.refresh() == 1
    assert job_index.load()[0].tolist() == [public]
    with store.connect() as con:
        con.execute("DELETE FROM jobs WHERE id=?", (public,))
    assert job_index.refresh() == 0
    assert job_index.load() is None


def test_taste_ties_and_changed_wishes_cannot_inherit_unrelated_scores(monkeypatch):
    assert taste._percentile(np.array([1., 1., 3., 1.])).tolist() == pytest.approx([100/3, 100/3, 100, 100/3])
    assert taste._percentile(np.ones(6)).tolist() == [50.] * 6
    store.meta_set(taste.WISH_KEY, json.dumps({"digest": "different", "vector": [1, 2]}))
    monkeypatch.setattr(job_index, "model_available", lambda: False)
    assert taste.wish_vector({"tracks": [{"label": "Planner"}]}) is None


def test_similarity_memory_bound_adapts_to_judgement_count(monkeypatch):
    rng = np.random.default_rng(42)
    matrix = rng.normal(size=(40, 16)).astype(np.float32)
    monkeypatch.setattr(job_index, "load", lambda: (np.arange(40), matrix))
    jobs = [{"id": i, "vote": (-1 if i % 2 else 1), "status": "new"} for i in range(40)]
    baseline = taste.scores(jobs, {}, lambda j: False)
    sizes, partition = [], np.argpartition
    monkeypatch.setattr(taste, "MAX_SIMILARITIES", 120)
    monkeypatch.setattr(np, "argpartition", lambda x, *a, **k: sizes.append(x.size) or partition(x, *a, **k))
    assert taste.scores(jobs, {}, lambda j: False) == baseline and max(sizes) <= 120


def test_explicit_hour_cache_keeps_individual_bounds_and_fallback_text(monkeypatch):
    eligibility._explicit_hours.cache_clear()
    calls, parse = [], wishes.hours_range
    monkeypatch.setattr(wishes, "hours_range", lambda text: calls.append(text) or parse(text))
    assert eligibility.overlapping_hours("24", "", 16, 24)
    assert not eligibility.overlapping_hours("24", "", 32, 40)
    assert calls == ["24 uur"]
    assert eligibility.overlapping_hours("", "16 uur per week", 16, 24)
    assert not eligibility.overlapping_hours("", "40 uur per week", 16, 24)
    assert not eligibility.reasons("", "EUR 4000 per maand", None, None, 3500)
    assert eligibility.reasons("", "eur 3000 per maand", None, None, 3500, normalized=True)


def test_vote_only_skips_unchanged_rules_without_a_taste_index(monkeypatch):
    picked, other, plain = [add_job(i) for i in range(3)]
    ranking.rerank_all(route=False)
    store.set_job_vote(picked, -1)
    store.set_job_vote(other, 1)
    assert {row["id"] for row in store.light_job_states(changed=picked)} == {picked, other}
    ranking.after_vote(picked)
    assert store.get_job(picked)["rank_score"] <= 10
    assert store.get_job(other)["rank_score"] >= 80
    store.set_job_vote(picked, 0)
    ranking.after_vote(picked)
    assert store.get_job(picked)["rank_score"] == store.get_job(plain)["rank_score"]
    seen = []
    monkeypatch.setattr(taste, "scores", lambda jobs, *_: seen.extend(j["id"] for j in jobs) or {})
    store.meta_set("rank_has_taste", "1")
    ranking.after_vote(picked)
    assert set(seen) == {picked, other, plain}
    seen.clear()
    store.meta_set("rank_has_taste", "0")
    monkeypatch.setattr(job_index, "load", lambda: (np.arange(3), np.ones((3, 4))))
    ranking.after_vote(picked)
    assert set(seen) == {picked, other, plain}


def test_offline_match_only_needs_one_full_rank_and_still_publishes_routes(monkeypatch):
    ids = [add_job(i) for i in range(5)]
    monkeypatch.setattr(systemone, "enabled", lambda: False)
    real, calls = ranking.rerank_all, []

    def count(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(ranking, "rerank_all", count)
    result = matching.match_jobs(None)
    assert sum(result["routes"].values()) == len(ids)
    assert len(calls) == 1 and calls[0].get("route", True)


def test_taste_wish_reads_bounded_vectors_without_copying_the_catalogue(monkeypatch):
    sizes = []

    class Matrix(np.ndarray):
        def __getitem__(self, selection):
            if isinstance(selection, np.ndarray):
                sizes.append(len(selection))
            return super().__getitem__(selection)

    base = np.arange(60, dtype=np.float32).reshape((15, 4))
    monkeypatch.setattr(job_index, "load", lambda: (np.arange(15), base.view(Matrix)))
    monkeypatch.setattr(taste, "wish_vector", lambda _: np.ones(4, dtype=np.float32))
    monkeypatch.setattr(taste, "ROWS_AT_ONCE", 4)
    jobs = [{"id": i, "vote": 0, "status": "new"} for i in reversed(range(15))]
    scores = taste.scores(jobs, {}, lambda _: False)
    assert max(sizes) == 4 and scores[0] == 0 and scores[14] == 100


def test_one_pass_routes_match_independent_decisions_and_only_parse_once(monkeypatch):
    from app.scoring import signals

    prefs = {"wishes": {"salary_min": 3000}, "hard_filters": {"hours_min": 20}}
    ids = [add_job(i, description=text) for i, text in enumerate((
        "Adviseur € 2500", "Euro 4000", "stage", "2500 euro bonus", "€ 3.000",
    ))]
    store.set_job_vote(ids[0], 1)
    store.set_job_vote(ids[1], -1)
    store.update_job_match(ids[2], 82, "{}", job_match_digest("d", store.get_job(ids[2])))
    store.update_job_match(ids[3], 90, "{}", "stale")
    monkeypatch.setattr(systemone, "enabled", lambda: True)
    calls, estimates = [], []
    salary, judge = wishes.monthly_salary, signals.geo.judge
    ranking.refresh_travel()
    with monkeypatch.context() as patch:
        patch.setattr(wishes, "monthly_salary", lambda *a, **k: calls.append(1) or salary(*a, **k))
        patch.setattr(signals.geo, "judge", lambda raw, home: estimates.append(1) or judge(raw, home))
        assert ranking.rerank_all(prefs, {}, "d") == len(ids)
    assert len(calls) == len(ids) and len(estimates) == 1
    routes = ranking.route_counts("d")
    history = [(r["job_id"], r["value"]) for r in store.list_job_events(kind="route")]
    expected = [(job["id"], f"{decision.outcome}:{decision.code}")
                for decision, _, job in ranking.routed("d", prefs, {})]
    assert history == expected
    assert routes["excluded"] == 2 and routes["verdict"] == 1 and routes["wait"] == 2
    assert dict(history)[ids[0]] == "excluded:limits"


def test_route_summary_keeps_newest_eligible_ties_only():
    from app.scoring.route import RouteSummary

    summary = RouteSummary(2)
    for i, (rank, outcome) in enumerate(((99, "excluded"), (8, "wait"), (8, "act"), (8, "act"), (9, "act"))):
        summary.add(i, Route(outcome, outcome, ""), rank)
        assert len(summary.top) <= 2
    assert summary.gap() == {"of": 2, "waiting": 1}
    assert summary.history[2] is summary.history[3]


def test_label_view_avoids_unused_text_and_keeps_all_verdict_inputs():
    plain, judged = add_job(1), add_job(2)
    row = store.get_job(judged)
    store.update_job_match(judged, 95, "{}", job_match_digest("d", row))
    with job_walk.ranking_inputs() as (_, labels, _):
        by_id = {j["id"]: j for j in labels}
    assert by_id[plain]["title"] is None and by_id[plain]["url"] is None
    assert ranking.verdict_is_fresh(by_id[judged], "d")


def test_taste_does_not_retain_label_rows(monkeypatch):
    import weakref

    class Row(dict):
        pass

    def rows():
        refs = []
        for i in range(50):
            row = Row(id=i, vote=1, status="new")
            refs.append(weakref.ref(row))
            yield row
            assert sum(ref() is not None for ref in refs) <= 2

    monkeypatch.setattr(job_index, "load", lambda: (np.arange(50), np.eye(50, dtype=np.float16)))
    assert len(taste.scores(rows(), {}, lambda _: False)) == 50


def test_prepared_feedback_and_salary_boundaries_keep_scalar_results():
    raw = {"counts": {"up": 1}, "liked_companies": ["FiXtUrE"], "disliked_companies": ["OTHER"],
           "liked_keywords": [{"keyword": "team"}]}
    ready = feedback.prepared(raw)
    for name in ["Fixture", "OTHER", "another"]:
        assert feedback.rule_adjust("Team", name, None, raw) == feedback.rule_adjust(
            "team", name, None, ready, normalized=True)
    assert raw["liked_companies"] == ["FiXtUrE"]
    for text in ("Adviseur 4000", "werknemer_eur 3000", "éEUR 3000", "BONUS: Euro 4000"):
        assert wishes.monthly_salary(text) is None
    assert wishes.monthly_salary("Adviseur € 2500, (EUR 4000)") == 4000


@pytest.mark.parametrize("corrupt", ["null", "[]", "false"])
def test_worker_recomputes_invalid_cached_travel_objects(corrupt):
    job_id = add_job()
    ranking.refresh_travel()
    original = store.get_job(job_id)
    store.set_job_travel(job_id, original["travel_key"], corrupt)
    assert ranking.rerank_all() == 1
    assert json.loads(store.get_job(job_id)["travel_json"]) == json.loads(original["travel_json"])


def test_quick_answer_recomputes_hard_filters_before_paid_routing(monkeypatch):
    prefs = profile.write_preferences({"hard_filters": {"no_phone_main": True}})
    monkeypatch.setattr(systemone, "enabled", lambda: True)
    job_id = add_job(location="")
    ranking.rerank_all()
    signals = {"noul": {"phone_sales_main": 0.9}, "fit": 25, "confidence": 0.6}
    job = store.get_job(job_id)
    key = systemone.job_signals_key(job, systemone.signals_digest(preferences=prefs))
    store.update_job_signals(job_id, 36.2, json.dumps(signals), key, 0.6)
    ranking.after_signals(job_id, signals)
    updated = store.get_job(job_id)
    assert ranking.route_of(updated, "d").code == "low_rank"
    ranking.rerank_all()
    assert updated["rank_score"] == store.get_job(job_id)["rank_score"] < 35


def test_calibration_is_fitted_on_the_number_it_is_applied_to():
    prefs = profile.read_preferences()
    digest = "current"
    sd = systemone.signals_digest(preferences=prefs)
    for i in range(24):  # a doubtful quick answer: the fit counts for half
        job = store.get_job(add_job(i))
        store.update_job_signals(job["id"], 0, json.dumps({"fit": 2 * i, "confidence": 0.5}),
                                 systemone.job_signals_key(job, sd), 0.5)
        store.update_job_match(job["id"], i + 30, "test", job_match_digest(digest, job))
    with job_walk.ranking_inputs() as (pairs, _labels, _rows):
        calibration = ranking.fit_calibration(pairs, digest, sd)
    # The deeper assessment said 40 for the vacancy whose quick fit was 20 at half confidence. Without a fit
    # the answer would be 35, so this also fails when no pairs were found.
    assert ranking.calibrated_fit({"fit": 20, "confidence": 0.5}, calibration) == 40
