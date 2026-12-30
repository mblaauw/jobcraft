"""Settings that are read as numbers."""

from __future__ import annotations

import pytest

from app import config


def test_an_empty_number_setting_is_the_default_and_a_wrong_one_is_named(monkeypatch):
    monkeypatch.setenv("TASK_WORKERS", "")
    assert config.number("TASK_WORKERS") == 4
    monkeypatch.setenv("LLM_TIMEOUT", " ")
    assert config.number("LLM_TIMEOUT", float) == 120.0
    monkeypatch.setenv("TASK_WORKERS", "vier")
    with pytest.raises(ValueError, match="TASK_WORKERS"):
        config.number("TASK_WORKERS")
