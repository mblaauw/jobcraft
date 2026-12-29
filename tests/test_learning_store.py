"""The public learning corpus and account-specific judgement writes use distinct scopes."""

import json

from app import feedback, job_index, store, tasks, tenancy
from app.store import learning


def _insert(source_id, title):
    job_id, _ = store.upsert_job({
        "source_id": source_id,
        "url": f"https://example.test/{title}",
        "title": title,
        "description": title,
        "content_hash": title,
    })
    return job_id


def test_learning_and_embedding_share_only_public_rows(world):
    public = [_insert("board", "hovenier"), _insert(None, "aardbeien")]
    _insert(store.import_source(), "privewoord")
    _insert("import:another", "verborgenwoord")
    with learning.public_texts(for_index=True) as rows:
        assert iter(rows) is rows
        assert [row["id"] for row in rows] == public
    counts, total = feedback._compute_document_frequency()
    assert total == 2 and set(counts) == {"hovenier", "aardbeien"}
    assert job_index.refresh() == 2
    assert job_index.load().ids.tolist() == public


def test_skips_and_reasons_stay_with_the_owner():
    private = _insert(store.import_source(), "privaat")
    key = learning.reason_key(private)
    store.meta_set(key, json.dumps({"reason": "ver"}))
    assert feedback.negative_reasons() == {private: "ver"}
    with tenancy.scope({"id": "another", "username": "another"}):
        learning.save_skip(private, "twijfel", {})
        assert not store.list_job_events(private)
        assert not store.meta_get(key) and not learning.round_state()
        assert feedback.negative_reasons() == {}
    learning.save_skip(private, "twijfel", {})
    assert learning.round_state()["skipped"] == [private]
    assert len(store.list_job_events(private, kind="judgement")) == 1
    assert tasks.open_count() == 0
