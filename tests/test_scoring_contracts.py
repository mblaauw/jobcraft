"""Boundary cases for the local encoder and provider adapters."""

import numpy as np
import pytest

from app import ai_budget, llm, store, systemone


def test_sparse_vocabulary_cannot_be_used_as_a_dense_embedding_table(tmp_path):
    from tokenizers import Tokenizer, models

    from app.embed_child import _MappedModel

    tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "job": 2}, unk_token="[UNK]"))
    tokenizer.save(str(tmp_path / "tokenizer.json"))
    with pytest.raises(ValueError, match="contiguous token IDs"):
        _MappedModel(tmp_path, np.eye(2, dtype=np.float32), {})


def test_admin_probe_without_a_client_raises_provider_error():
    manager = llm.ServerManager()
    with pytest.raises(llm.LLMError, match="not configured"):
        manager._logged_complete("matcher", [], model="local", ref="admin-test")


def test_bad_grade_probability_preserves_single_answer_confidence():
    fit = {"score": 4, "confidence": 0.6, "probabilities": {"0": "bad", "4": 1}}
    signals = systemone.signals_from_answers({"fit": fit, "category": []})
    assert signals["confidence"] == 0.6
    assert signals["category"] is None


def test_zero_reported_price_releases_the_reservation_but_counts_tokens(monkeypatch):
    monkeypatch.setenv("MATCH_DAILY_BUDGET_USD", "0.10")
    monkeypatch.setenv("LLM_MAX_CALL_USD", "0.10")
    monkeypatch.setenv("LLM_MAX_CALL_TOKENS", "500")
    monkeypatch.setenv("AI_DAILY_TOKEN_LIMIT", "1000")
    monkeypatch.setenv("SYSTEMONE_DAILY_LIMIT", "0")
    ai_budget.reserve("writer").settle({"cost_usd": 0, "input_tokens": 40, "output_tokens": 3})
    assert store.daily_usage_cost() == 0
    assert store.daily_usage_tokens() == 43
    assert store.usage_overview()["kinds"][0]["held"] == 0
