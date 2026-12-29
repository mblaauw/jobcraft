"""Bound the request work and verify the eventual scores without wall-clock assertions."""

import json
import sqlite3

import numpy as np
import pytest

from app import feedback, job_index, judgements, profile, ranking, store, tasks, taste, tenancy
from app.store import job_state
from tests.factories import add_job
from tests.test_job_index import DATA, GREEN, add, fake_embed
from tests.test_jobs_page import client  # noqa: F401


def _unexpected(*args, **kwargs):
    raise AssertionError("catalogue work in a vote request")


@pytest.mark.parametrize("daily", [False, True])
def test_large_vote_does_no_catalogue_or_model_work_and_coalesces(client, monkeypatch, daily):  # noqa: F811
    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 1)
    first, other = add_job(1), add_job(2)
    store.set_rank_scores({first: 50, other: 33})
    store.meta_set("rank_has_taste", "1")
    store.meta_set(ranking.PARTS_KEY, "broken")
    for module, name in ((job_index, "load"), (job_index, "embed"), (taste, "scores"),
                         (feedback, "rebuild"), (store, "list_votes"), (store, "light_job_states"),
                         (ranking, "rerank_all")):
        monkeypatch.setattr(module, name, _unexpected)
    for vote, value in [("down", -1), ("up", 1), ("clear", 0)]:
        path, data = f"/jobs/{first}/vote", {"vote": vote}
        if daily and value:
            path, data = f"/vandaag/oordeel/{first}", {"answer": "ja" if value > 0 else "nee"}
        assert client.post(path, data=data, follow_redirects=False).status_code == 303
        job = store.get_job(first)
        assert job["vote"] == value
        assert (job["rank_score"] >= 80 if value == 1 else job["rank_score"] <= 10 if value else
                10 < job["rank_score"] < 80)
        assert store.get_job(other)["rank_score"] == 33
        assert tasks.open_count() == 1
    task = tasks.claim_next()
    assert task["kind"] == "rerank" and task["owner"] == tenancy.user_id()
    assert feedback.revision() == "3"


def test_failed_task_insert_rolls_back_score_vote_reason_and_learning_event(monkeypatch):
    job_id = add_job()
    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 0)
    store.set_job_vote(job_id, -1)
    store.set_rank_scores({job_id: 7})
    store.meta_set(f"judgement:{job_id}", '{"reason":"ver"}')
    with store.connect() as con:
        con.execute("CREATE TRIGGER broken BEFORE INSERT ON tasks BEGIN SELECT RAISE(FAIL,'offline'); END")
    with pytest.raises(sqlite3.IntegrityError):
        judgements.vote_on(job_id, 1)
    row = store.get_job(job_id)
    assert row["vote"] == -1 and row["rank_score"] == 7
    assert feedback.revision() == "1" and judgements.reason_of(job_id) == "ver"
    with store.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 1


def test_votes_during_rerank_cannot_publish_old_scores_or_lose_the_latest_vote(monkeypatch):
    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 1)
    chosen, other = add_job(), add_job(2)
    store.set_rank_scores({other: 25})
    judgements.vote_on(chosen, -1)
    store.set_rank_scores({chosen: 35})  # ensure the worker has a change to publish
    save = store.set_rank_scores

    def during_write(scores, **kwargs):
        assert scores[chosen] <= 10
        for vote in (0, 1):
            judgements.vote_on(chosen, vote)
        return save(scores, **kwargs)

    def run():
        assert tasks.run_one(resolve_owner=lambda owner: {"id": owner})
        assert tasks.list_for_owner(tenancy.user_id())[0]["status"] != "error"

    with monkeypatch.context() as patch:
        patch.setattr(store, "set_rank_scores", during_write)
        run()
    assert store.get_job(chosen)["rank_score"] >= 80 and store.get_job(other)["rank_score"] == 25
    assert tasks.open_count() == 1
    run()
    assert not tasks.open_count() and store.get_job(chosen)["rank_score"] >= 80
    assert store.get_feedback_profile()["counts"] == {"up": 1, "down": 0}
    assert sum(json.loads(store.meta_get("route_counts")).values()) == 2


def test_large_vote_background_scores_match_fresh_indexed_pass_and_reasons(monkeypatch):
    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 3)
    monkeypatch.setattr(job_index, "model_available", lambda: True)
    monkeypatch.setattr(job_index, "embed", fake_embed)
    positive = [add("Hovenier", GREEN, n) for n in range(4)]
    negative = [add("Analist", DATA, n + 4) for n in range(4)]
    assert job_index.refresh() == 8
    for job_id in (*positive[:2], *negative[:2]):
        judgements.vote_on(job_id, 1 if job_id in positive else -1)
    assert judgements.set_reason(negative[0], "uren")
    assert feedback.revision() == "5"
    assert tasks.run_one(resolve_owner=lambda owner: {"id": owner})
    assert not tasks.open_count()
    assert store.meta_get("rank_has_taste") == "1"
    before = {r["id"]: r["rank_score"] for r in store.list_jobs_for_matching()}
    assert before[positive[-1]] > before[negative[-1]]
    assert feedback.load()["counts"] == {"up": 2, "down": 2}
    assert feedback.load()["disliked_titles"] == ["Analist"]
    ranking.rerank_all(feedback_data=feedback.rebuild())
    assert {r["id"]: r["rank_score"] for r in store.list_jobs_for_matching()} == before
    judgements.vote_on(negative[0], 0)
    assert not judgements.set_reason(negative[0], "uren")
    assert not judgements.reason_of(negative[0])


def test_lone_vote_rerank_can_resume_once_after_restart(monkeypatch):
    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 0)
    job = store.get_job(add_job())
    judgements.vote_on(job["id"], 1)
    first = tasks.claim_next()
    assert tasks.recover_interrupted() == 1
    resumed = tasks.claim_next()
    assert resumed["id"] != first["id"] and resumed["kind"] == "rerank" and resumed["attempts"] == 2
    assert tasks.recover_interrupted() == 1
    assert tasks.open_count() == 0


def test_small_vote_does_not_spawn_model_for_changed_wish_in_combined_process(monkeypatch):
    job_id = add_job()
    monkeypatch.setattr(job_index, "model_available", lambda: True)
    monkeypatch.setattr(job_index, "load", lambda: (np.array([job_id]), np.eye(1)))
    monkeypatch.setattr(job_index, "embed", _unexpected)
    profile.write_preferences({"tracks": [{"id": "planner", "name": "Planner"}]})
    store.meta_set(ranking.PARTS_KEY, json.dumps({job_id: [40, None, None]}))
    judgements.vote_on(job_id, 1)
    assert store.get_job(job_id)["rank_score"] >= 80 and tasks.open_count() == 1


def test_revisions_and_vote_queue_are_account_private_and_foreign_imports_do_not_count(monkeypatch):
    job_id = add_job()
    with store.connect() as con:
        con.execute("INSERT INTO jobs(id, source_id) VALUES(2,'import:member')")
    assert not job_state.large_catalogue(1)
    with tenancy.scope({"id": "member"}):
        private = store.get_job(2)
        assert job_state.large_catalogue(1)
        judgements.vote_on(job_id, -1)
        assert feedback.revision() == "1"
    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 0)
    assert not judgements.vote_on(private["id"], 1)
    with pytest.raises(ValueError):
        store.set_job_vote(private["id"], 1)
    assert feedback.revision() == "0" and not tasks.list_for_owner(tenancy.user_id())
    assert not store.get_job(job_id)["vote"]


def test_stale_feedback_from_an_earlier_round_is_reloaded(monkeypatch):
    job_id = add_job()
    old = feedback.rebuild()
    store.set_job_vote(job_id, -1)
    ranking.rerank_all(feedback_data=old, route=False)
    assert store.get_feedback_profile()["counts"] == {"up": 0, "down": 1}
    store.set_feedback_profile(old)
    assert feedback.load()["counts"] == {"up": 0, "down": 1}


def test_large_vote_leaves_provider_keys_and_diagnostics_intact_and_skips_stale_values(monkeypatch):
    from app.scoring.digests import current_digest, job_match_digest

    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 0)
    monkeypatch.setattr(job_index, "load", _unexpected)
    job_id = add_job()
    original = store.get_job(job_id)
    digest = current_digest()
    key = job_match_digest(digest, original)
    store.update_job_match(job_id, 99, "synthetic decision", key)
    assert judgements.vote_on(job_id, -1)
    assert store.get_job(job_id)["rank_score"] <= 10
    assert judgements.vote_on(job_id, 0)
    current = store.get_job(job_id)
    assert current["rank_score"] > 70 and current["profile_hash"] == key
    assert current_digest() == digest and current["match_reason"] == "synthetic decision"
    store.update_job_match(job_id, 99, "older decision", "retired")
    assert judgements.vote_on(job_id, 0)
    stale = store.get_job(job_id)
    assert stale["rank_score"] < 70 and stale["match_score"] == 99 and stale["profile_hash"] == "retired"
    assert ranking.for_display(stale)["match_score"] is None
    assert tasks.open_count() == 1


def test_large_saved_status_requests_a_full_pass_without_loading_index(monkeypatch):
    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 0)
    monkeypatch.setattr(job_index, "load", _unexpected)
    job_id = add_job()
    store.update_job_status(job_id, "saved")
    ranking.after_vote(job_id)
    assert store.get_job(job_id)["status"] == "saved"
    assert tasks.open_count() == 1 and tasks.claim_next()["kind"] == "rerank"


@pytest.mark.parametrize("large", [True, False])
@pytest.mark.parametrize("action", ["daily", "reason"])
def test_failed_rerank_rolls_back_daily_answer_reason_and_round_state(monkeypatch, action, large):
    job_id = add_job()
    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 0 if large else 100)
    store.set_job_vote(job_id, -1)
    store.set_rank_scores({job_id: 7})
    key = f"judgement:{job_id}"
    original = '{"reason":"ver","answer":"nee","rank_before":66}'
    state = json.dumps({"ids": [job_id], "last_no": job_id, "done": 1})
    store.meta_set(key, original)
    store.meta_set(judgements.ROUND_KEY, state)
    with store.connect() as con:
        con.execute("CREATE TRIGGER broken BEFORE INSERT ON tasks BEGIN SELECT RAISE(FAIL,'offline'); END")
    with pytest.raises(sqlite3.IntegrityError):
        if action == "daily":
            judgements.answer(job_id, "ja")
        else:
            judgements.set_reason(job_id, "uren")
    assert store.meta_get(key) == original and store.meta_get(judgements.ROUND_KEY) == state
    assert feedback.revision() == "1"
    assert store.get_job(job_id)["rank_score"] == 7 and store.get_job(job_id)["vote"] == -1
    assert not store.list_job_events(job_id, kind="judgement")
    assert not store.list_job_events(job_id, kind="reason")
    assert not tasks.open_count()


def test_list_reload_while_worker_paused_skips_vote_and_corpus_scans(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(store, "WEB_WALK_LIMIT", 0)
    monkeypatch.setattr(feedback, "load", _unexpected)
    monkeypatch.setattr(feedback, "_compute_document_frequency", _unexpected)
    monkeypatch.setattr(store, "list_votes", _unexpected)
    job_id = add_job()
    store.set_feedback_profile({"revision": "0", "counts": {"up": 0, "down": 1}})
    response = client.post(f"/jobs/{job_id}/vote", data={"vote": "up"})
    assert response.status_code == 200 and "worden bijgewerkt" in response.text
    assert tasks.open_count() == 1
