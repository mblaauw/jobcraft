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
    monkeypatch.setattr(job_index, "embed", lambda texts, **kw: np.ones((len(texts), 8)))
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
    monkeypatch.setattr(job_index, "embed", lambda _, **kw: np.array([[np.nan]]))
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
    assert result["routed_rows"] == result["worker_routes"] == 20 and result["vote_post_ms"] > 0
    assert result["vote_worker_ms"] > 0 and result["before_worker_peak_mib"] <= result["peak_mib"]
    assert len(result["final_ranks"]) == len(result["route_history"]) == 64
    assert result["index_peak_mib"] <= result["peak_mib"]
    assert result["top_wait"]["of"] <= 20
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


@pytest.mark.parametrize("dtype", [np.float16, np.float32])
@pytest.mark.parametrize("unigram", [True, False])
def test_mapped_encoder_matches_model2vec_for_empty_unknown_truncated_and_batched_text(
    tmp_path, monkeypatch, dtype, unigram
):
    import io

    from model2vec import StaticModel
    from tokenizers import Tokenizer, models, pre_tokenizers

    from app import embed_child

    tokens = ["[UNK]", "groen", "analist", "x", "é"]
    raw = (models.Unigram([(word, -1.0) for word in tokens], unk_id=0) if unigram else
           models.WordLevel({word: i for i, word in enumerate(tokens)}, unk_token="[UNK]"))
    tokenizer = Tokenizer(raw)
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    vectors = np.random.default_rng(42).normal(size=(len(tokens), 16)).astype(dtype)
    StaticModel(vectors, tokenizer, normalize=True, max_length=4).save_pretrained(str(tmp_path))
    standard = StaticModel.from_pretrained(str(tmp_path), force_download=False)
    mapped = embed_child.load_model(tmp_path)
    assert isinstance(mapped.embedding, np.memmap) and not mapped.embedding.flags.writeable
    assert mapped.unk_token_id == standard.unk_token_id
    assert mapped.median_token_length == standard.median_token_length
    texts = ["", "onbekend", "groen analist", "é 🌳 groen", "x " * 22 + "groen"] * 3
    monkeypatch.setattr(embed_child, "BATCH", 4)
    calls, encode = [], mapped.encode

    def track(items, **kwargs):
        calls.append(len(items))
        assert not kwargs["use_multiprocessing"]
        return encode(items, **kwargs)

    monkeypatch.setattr(mapped, "encode", track)
    buffer = io.BytesIO()
    embed_child.encode(mapped, texts, buffer)
    assert calls == [4, 4, 4, 3]
    buffer.seek(0)
    actual = np.load(buffer, allow_pickle=False)
    assert actual.dtype == np.float32
    np.testing.assert_array_equal(actual, standard.encode(texts).astype(np.float32))

    calls.clear()
    compact = io.BytesIO()
    embed_child.encode(mapped, texts, compact, catalogue=True)
    assert calls == [4, 4, 4, 3]
    compact.seek(0)
    saved = np.load(compact, allow_pickle=False)
    assert saved.dtype == np.float16
    expected = actual / (np.linalg.norm(actual, axis=1, keepdims=True) + 1e-9)
    np.testing.assert_array_equal(saved, expected.astype(np.float16))


def test_weighted_model_uses_standard_loader_and_vocab_mismatch_fails(tmp_path):
    from model2vec import StaticModel
    from safetensors.numpy import save_file
    from tokenizers import Tokenizer, models

    from app import embed_child

    tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "title": 1}, unk_token="[UNK]"))
    table = np.eye(2, dtype=np.float32)
    StaticModel(table, tokenizer, weights=np.array([1., 0.5], dtype=np.float32)).save_pretrained(str(tmp_path))
    assert type(embed_child.load_model(tmp_path)) is StaticModel
    save_file({"embeddings": table[:1]}, str(tmp_path / "model.safetensors"))
    with pytest.raises(ValueError, match="vocabulary"):
        embed_child.load_model(tmp_path)
    with pytest.raises(ValueError, match="local"):
        embed_child.load_model(tmp_path / "missing")


def test_index_stays_half_precision_without_changing_wish_or_neighbour_scores(world, monkeypatch):  # noqa: F811
    ids = [add(f"Planner {i}", "project", i) for i in range(16)]
    for i, job_id in enumerate(ids[:9]):
        store.set_job_vote(job_id, 1 if i % 2 else -1)
    job_index.refresh()
    index = job_index.load()
    assert index.vectors.dtype == np.float16
    jobs = store.list_jobs_for_matching()
    prefs = {"tracks": [{"name": "Planner"}]}
    taste.wish_vector(prefs)
    current = taste.scores(jobs, prefs, lambda _: False)
    monkeypatch.setattr(job_index, "load", lambda: (index.ids, index.vectors.astype(np.float32)))
    assert current == taste.scores(jobs, prefs, lambda _: False)


def test_compact_keys_reuse_existing_unicode_snapshots(world):  # noqa: F811
    add("Planner", "Test", 1)
    assert job_index.refresh() == 1
    path = job_index._index_file()
    with np.load(path, allow_pickle=False) as data:
        prior = dict(data)
    assert prior["keys"].dtype == np.dtype("S64")
    previous = job_index.load().keys
    prior["keys"] = prior["keys"].astype("U64")
    np.savez(path, **prior)
    assert job_index.load().keys == previous
    assert job_index.refresh() == 0


def test_validation_never_allocates_a_catalogue_sized_mask(monkeypatch):
    sizes = []
    finite = np.isfinite
    monkeypatch.setattr(np, "isfinite", lambda batch: sizes.append(len(batch)) or finite(batch))
    rows = np.zeros((5000, 4), dtype=np.float16)
    rows[-1, -1] = np.inf
    assert not job_index._finite(rows)
    assert sum(sizes) == len(rows) and max(sizes) <= 2048
