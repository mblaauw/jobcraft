"""Reproducible, offline index upgrades, model changes and failure recovery."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from app import config, job_index, store, taste
from tests.test_job_index import add, fake_embed, world  # noqa: F401


@pytest.mark.parametrize("damage", ["retired", "truncated", "nan", "wrong-shape", "wrong-width", "duplicates", "untrusted"])
def test_corrupt_index_is_inert_and_worker_rebuilds(world, damage):  # noqa: F811
    ids = [add("Planner", "weg", i) for i in range(2)]
    assert job_index.refresh() == 2
    path = job_index._index_file()
    assert not path.stat().st_mode & 0o077
    with np.load(path, allow_pickle=False) as archive:
        arrays = dict(archive)
    if damage == "truncated":
        path.write_bytes(path.read_bytes()[:50])
    else:
        if damage == "retired":
            del arrays["model"]
        if damage == "nan":
            arrays["vectors"][0, 0] = np.nan
        if damage == "wrong-shape":
            arrays["vectors"] = np.ones(2)
        if damage == "wrong-width":
            arrays["vectors"] = arrays["vectors"][:, :-1]
        if damage == "duplicates":
            arrays["ids"][1] = ids[0]
        if damage == "untrusted":
            arrays["hashes"] = np.asarray([{}, {}], dtype=object)
        np.savez(path, **arrays)
    assert job_index.load() is None
    assert not taste.scores(store.list_jobs_for_matching(), {}, lambda _: False)
    assert job_index.refresh() == 2
    assert job_index.load().ids.tolist() == ids


def test_replacing_weights_or_tokenizer_invalidates_both_caches(world, tmp_path, monkeypatch):  # noqa: F811
    root = tmp_path / "model"
    root.mkdir()
    monkeypatch.setenv("EMBED_MODEL", str(root))
    weights = root / "model.safetensors"
    weights.write_bytes(b"old")
    add("Planner", "project", 1)
    job_index.refresh()
    prefs = {"tracks": [{"name": "Planner", "id": "irrelevant"}]}
    assert taste.wish_text(prefs) == "Planner"
    assert taste.wish_vector(prefs).shape == (64,)
    weights.write_bytes(b"different dimensions")
    monkeypatch.setattr(job_index, "model_available", lambda: False)
    assert job_index.load() is None and taste.wish_vector(prefs) is None
    monkeypatch.setattr(job_index, "model_available", lambda: True)
    monkeypatch.setattr(job_index, "embed", lambda texts: np.ones((len(texts), 8)))
    add("Adviseur", "project", 2)
    assert job_index.refresh() == 2 and job_index.load().vectors.shape == (2, 8)
    assert taste.wish_vector(prefs).shape == (8,)
    (root / "tokenizer.json").write_text("different")
    assert job_index.load() is None and job_index.refresh() == 2


def test_incremental_rebuild_matches_fresh_when_other_jobs_change_word_frequency(world):  # noqa: F811
    add("Planner", "specialisatie", 1)
    for i in range(2, 11):
        add("Adviseur", "algemeen", i)
    assert job_index.refresh() == 10
    add("Ander", "specialisatie", 11)
    assert job_index.refresh() == 2
    updated = job_index.load().vectors
    job_index._index_file().unlink()
    assert job_index.refresh() == 11
    np.testing.assert_array_equal(updated, job_index.load().vectors)


def test_failed_refresh_leaves_previous_file_but_ignores_changed_or_private_rows(world, monkeypatch):  # noqa: F811
    first = add("Planner", "project", 1)
    second = add("Adviseur", "project", 2)
    job_index.refresh()
    path = job_index._index_file()
    original = path.read_bytes()
    with store.connect() as con:
        con.execute("UPDATE jobs SET content_hash='different' WHERE id=?", (first,))
        con.execute("UPDATE jobs SET source_id='import:legacy' WHERE id=?", (second,))
    monkeypatch.setattr(job_index, "embed", lambda _: np.array([[np.nan]]))
    with pytest.raises(ValueError):
        job_index.refresh()
    assert path.read_bytes() == original
    monkeypatch.setattr(job_index, "embed", fake_embed)
    assert not taste.scores(store.list_jobs_for_matching(), {"tracks": [{"name": "Planner"}]}, lambda _: False)
    monkeypatch.setattr(job_index.os, "replace", lambda *_: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        job_index.refresh()
    assert path.read_bytes() == original and list(path.parent.iterdir()) == [path]


def test_index_ignores_linked_directories(world, tmp_path):  # noqa: F811
    add("Planner", "project", 1)
    job_index.refresh()
    path = job_index._index_file()
    external = tmp_path / "outside"
    path.parent.rename(external)
    path.parent.symlink_to(external)
    assert not job_index.load()
    with pytest.raises(ValueError):
        job_index.refresh()
    assert (external / path.name).is_file()


@pytest.mark.parametrize("corrupt", [None, [], [[1]], ["bad"], [float("nan")]])
def test_invalid_saved_wish_is_not_a_score(world, monkeypatch, corrupt):  # noqa: F811
    prefs = {"tracks": [{"name": "Planner"}]}
    taste.wish_vector(prefs)
    current = json.loads(store.meta_get(taste.WISH_KEY))
    store.meta_set(taste.WISH_KEY, json.dumps({**current, "vector": corrupt}))
    monkeypatch.setattr(job_index, "model_available", lambda: False)
    assert taste.wish_vector(prefs) is None


def _bench(*args):
    script = Path(__file__).parents[1] / "scripts" / "bench_vote.py"
    return subprocess.run(
        [sys.executable, str(script), "--route", "--jobs", "20", "--repeat", "2", *args],
        capture_output=True, text=True, timeout=60, env={**os.environ, "HF_HUB_OFFLINE": "1"},
    )


def test_truly_local_benchmark_builds_vectors_reuses_them_and_votes_without_touching_workspace(tmp_path):
    from model2vec import StaticModel
    from tokenizers import Tokenizer, models, pre_tokenizers

    tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "Planner": 1, "Adviseur": 2}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    model = tmp_path / "model"
    StaticModel(np.eye(3, dtype=np.float32), tokenizer).save_pretrained(str(model))
    before = config.DB_PATH.read_bytes()
    on = _bench("--model", str(model), "--labels", "5")
    assert on.returncode == 0, on.stderr
    result = json.loads(on.stdout)
    assert result["embeddings"] and result["dimensions"] == 3 and result["embedded_rows"] == 20
    assert result["routed_rows"] == 20 and result["vote_post_ms"] > 0
    assert result["unchanged_index_ms"] > 0 and result["model_child_peak_mib"] > 0
    off = json.loads(_bench("--labels", "5").stdout)
    assert "embedded_rows" not in off and off["matches"] == result["matches"]
    assert _bench("--model", str(tmp_path / "missing")).returncode != 0
    assert _bench("--labels", "20").returncode != 0
    assert before == config.DB_PATH.read_bytes()


def test_embedding_normalization_is_offline_in_place_and_bounded(monkeypatch):
    from types import SimpleNamespace

    vectors = np.full((5000, 4), 2, dtype=np.float32)
    vectors[100] = 0

    def child(*args, **kwargs):
        assert kwargs["env"]["HF_HUB_OFFLINE"] == "1"
        return SimpleNamespace(stdout=b"simulated")

    monkeypatch.setattr(job_index.subprocess, "run", child)
    monkeypatch.setattr(np, "load", lambda *a, **k: vectors)
    batches = []
    norm = np.linalg.norm

    def measure(chunk, **kwargs):
        batches.append(len(chunk))
        return norm(chunk, **kwargs)

    monkeypatch.setattr(np.linalg, "norm", measure)
    assert job_index.embed(["test"] * len(vectors)) is vectors
    assert sum(batches) == 5000 and max(batches) <= 2048
    assert not vectors[100].any()
    assert np.all(vectors[-1] == 0.5)
