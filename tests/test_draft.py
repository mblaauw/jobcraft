from __future__ import annotations

import json

from app import config, profile, store


def test_draft_accept_writes_canon_and_cursor(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    profile_dir = data_dir / "profile"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DB_PATH", data_dir / "app.db")
    monkeypatch.setattr(config, "PROFILE_DIR", profile_dir)
    monkeypatch.setattr(profile, "PROFILE_FILE", profile_dir / "profile.md")
    monkeypatch.setattr(profile, "PREFERENCES_FILE", profile_dir / "preferences.json")
    monkeypatch.setattr(profile, "ANSWER_LOG_FILE", profile_dir / "answer-log.md")
    monkeypatch.setattr(profile, "INTERVIEW_PLAN_FILE", profile_dir / "interview-plan.md")
    monkeypatch.setattr(profile, "HISTORY_DIR", profile_dir / "history")
    monkeypatch.setattr(profile, "DRAFTS_DIR", profile_dir / "drafts")
    store.init_db()

    preferences = profile.Preferences().model_dump()
    path = profile.save_draft("# Nieuw profiel\n\n## Kern\nKern.", preferences, {"mode": "test"})
    pair = profile.pending_draft()
    assert pair is not None and pair[0] == path

    profile.accept_draft(pair[1]["draft_key"])
    assert (profile_dir / "profile.md").read_text().startswith("# Nieuw profiel")
    written = json.loads((profile_dir / "preferences.json").read_text())
    assert written["tracks"] == []
    assert profile.pending_draft() is None
    assert store.meta_get("bootstrap_status") == "done"
    assert store.meta_get("answer_log_offset") == "0"

    second = profile.save_draft("# Tweede", preferences, {})
    pair = profile.pending_draft()
    assert pair is not None and pair[0] == second
    profile.discard_draft(pair[1]["draft_key"])
    assert profile.pending_draft() is None
    assert store.meta_get("bootstrap_status") == "idle"
    assert (profile_dir / "profile.md").read_text().startswith("# Nieuw profiel")


def test_a_proposal_keeps_the_hard_wishes_its_reply_does_not_mention():
    current = profile.read_preferences()
    current["hard_filters"].update({"no_heavy_physical": True, "day_work_only": True, "wants_guidance": True})
    profile.write_preferences(current)
    reply = {"hard_filters": {"location": "x", "hours_min": 24, "hours_max": 32, "no_phone_main": True}}
    path = profile.save_draft("## Kern\nKern.", reply, {})
    kept = json.loads(path.read_text())["preferences"]["hard_filters"]
    assert kept["no_heavy_physical"] and kept["day_work_only"] and kept["wants_guidance"]
    assert kept["no_phone_main"] and kept["hours_max"] == 32  # what the reply does say still applies
