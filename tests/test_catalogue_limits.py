"""Work bounds, ownership and measurement invariants, independent of CPU speed."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app import (
    commute,
    contracts,
    cv_model,
    geo,
    onboarding,
    profile,
    ranking,
    store,
    tasks,
    tenancy,
)
from app.scoring import signals, wishes
from tests.factories import add_job


def test_partial_rerank_only_reads_travel_for_its_selection_then_worker_drains(monkeypatch):
    jobs = [add_job(i) for i in range(9)]
    seen = []
    calls = []
    real_times = signals._times
    real_save = store.set_job_travels

    def times(row, settings):
        seen.append(row["id"])
        return real_times(row, settings)

    def save(entries):
        calls.append(len(entries))
        real_save(entries)

    monkeypatch.setattr(signals, "_times", times)
    monkeypatch.setattr(store, "set_job_travels", save)
    monkeypatch.setattr(signals, "WORKER_TRAVEL_BATCH", 3)
    with monkeypatch.context() as patch:
        patch.setattr(store, "get_job_travel", lambda *_: pytest.fail("one query per row"))
        assert ranking.rerank_all(limit=2) == 2
    assert seen == jobs[:-3:-1] and calls == [2]
    assert not store.meta_get(signals.TRAVEL_CURRENT)
    assert [task["kind"] for task in tasks.list_for_owner(tenancy.user_id())] == ["rerank"]
    assert tasks.run_one(resolve_owner=lambda owner: {"id": owner, "username": "fixture"})
    assert calls == [2, 3, 3, 1]
    assert sorted(seen) == jobs
    assert all(store.get_job(job)["rank_score"] is not None for job in jobs)
    assert store.meta_get(signals.TRAVEL_CURRENT) and ranking.refresh_travel() == 0


def test_interrupted_travel_batch_is_resumed_without_rereading_old_rows(monkeypatch):
    jobs = [add_job(i) for i in range(5)]
    monkeypatch.setattr(signals, "WORKER_TRAVEL_BATCH", 2)
    save = store.set_job_travels

    def fail(entries):
        if jobs[2] in entries:
            raise OSError("interrupt")
        save(entries)

    with monkeypatch.context() as patch:
        patch.setattr(store, "set_job_travels", fail)
        with pytest.raises(OSError):
            signals.refresh_travel()
    assert not store.meta_get(signals.TRAVEL_CURRENT)
    assert signals.refresh_travel() == 3
    assert signals.refresh_travel() == 0


def test_changing_home_only_primes_one_batch(monkeypatch):
    for i in range(5):
        add_job(i)
    monkeypatch.setattr(signals, "PAGE_TRAVEL_BATCH", 2)
    assert onboarding.save_home("Utrecht", 30, ["ov"])
    assert len(tasks.list_for_owner(tenancy.user_id())) == 1
    assert signals.refresh_travel() == 3


def test_travel_cache_reuses_only_equivalent_routes_and_keeps_job_exceptions():
    commute._best_minutes.cache_clear()
    home = onboarding.proposed_home("Amsterdam", 15, ["ov"])
    plain = geo.assess("Rotterdam", description="Geen bedrijfsauto.", home_settings=home)
    remote = geo.assess("Rotterdam", description="VOLLEDIG THUIS", home_settings=home)
    mobile = geo.assess("Rotterdam", description="Inclusief dienstauto", home_settings=home)
    assert plain["too_far"] and not remote["too_far"] and not mobile["too_far"]
    assert commute._best_minutes.cache_info().hits == 2
    assert commute._best_minutes(100, (), ()) == round(commute.bus_minutes(100))


def test_preview_only_loads_rows_when_needed(monkeypatch):
    add_job()
    check = store.count_catalogue
    methods = []

    def spy(prefs, preview=None):
        methods.append(preview is not None)
        return check(prefs, preview)

    monkeypatch.setattr(store, "count_catalogue", spy)
    prefs = profile.read_preferences()
    prefs["home"].update(lat=0, lon=0)
    assert onboarding.catalogue_count(prefs) == 1
    prefs["keywords"]["veto"] = ["fixture"]
    assert onboarding.catalogue_count(prefs) == 0
    assert methods == [False, True]


@pytest.mark.parametrize("text, salary", [
    ("Salaris €3.500 - 4.700 per maand", 4700),
    ("Salaris EUR 3.750 per maand", 3750),
    ("€ 3000 bruto, groei naar 4500 euro per maand", 4500),
    ("€ 3.500 opleidingsbudget", None),
])
def test_fast_salary_parser_preserves_both_currency_formats(text, salary):
    assert wishes.monthly_salary("Beschrijving " * 300 + text) == salary


def test_claimed_task_cv_and_ranking_return_declared_fields():
    job = add_job()
    tasks.enqueue("test", owner=tenancy.user_id())
    task = tasks.claim_next()
    assert contracts.ClaimedTask.__required_keys__ <= task.keys()
    _, detail = ranking.rank_for(store.get_job(job), profile.read_preferences(), {})
    assert contracts.RankDetail.__required_keys__ == detail.keys()
    data = cv_model.from_read({"roles": [{"title": "Gids", "points": ["Feit"]}], "education": [{"title": "Taal"}]})
    assert contracts.CvData.__required_keys__ <= data.keys()
    assert contracts.CvEducation.__required_keys__ <= data["education"][0].keys()
    assert contracts.ProfileRole.__required_keys__ <= data["roles"][0].keys()
    assert contracts.CvPoint.__required_keys__ <= data["roles"][0]["points"][0].keys()


@pytest.mark.parametrize("route", [False, True])
def test_benchmark_is_standalone_offline_and_leaves_no_workspace(tmp_path, route):
    root = Path(__file__).resolve().parents[1]
    args = [sys.executable, str(root / "scripts/bench_vote.py"), "--jobs", "8", "--repeat", "1"]
    test = subprocess.run(args + (["--route"] if route else []),
                          cwd=tmp_path, env={"TMPDIR": str(tmp_path)}, check=True, capture_output=True, timeout=30)
    report = json.loads(test.stdout)
    assert report["jobs"] == report["travel_rows"] == report["web_rank_rows"] == report["full_rank_rows"] == 8
    assert report.get("routed_rows") == (8 if route else None)
    assert report["peak_mib"] > 0 and report["list_ms"] > 0 and report["vote_ms"] > 0
    assert not list(tmp_path.glob("jobcraft-bench-*"))


def test_swipes_check_distance_beyond_first_batch_and_again_after_a_move(monkeypatch):
    far = add_job(1, location="Groningen")
    near = add_job(2, location="Amsterdam")
    add_job(3, location="Groningen")
    monkeypatch.setattr(signals, "PAGE_TRAVEL_BATCH", 1)
    assert onboarding.save_home("Amsterdam", 45, ["ov"])
    assert onboarding.pick_swipes() == [near]
    store.meta_set("start_swipe", json.dumps([far, near]))
    assert onboarding.swipe_queue() == [near]
    assert onboarding.save_home("Groningen", 45, ["ov"])
    assert onboarding.swipe_queue() == [far]


def test_fast_full_rerank_cannot_be_overwritten_by_partial_cache(monkeypatch):
    jobs = [add_job(i) for i in range(3)]
    monkeypatch.setattr(tasks, "enqueue", lambda *a, **k: ranking.rerank_all(route=False))
    assert ranking.rerank_all(limit=2) == 2
    assert set(map(int, json.loads(store.meta_get(ranking.PARTS_KEY)))) == set(jobs)
