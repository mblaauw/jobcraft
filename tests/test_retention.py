"""Opt-in retention runs only on the synthetic workspace and never migrates it."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app import config, runtime_lock, store
from app.store.job_list_filters import source_overview
from app.store.retention import retain


def _ago(days):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _job(name, *, source="public", age=181, scan=10, status="ok"):
    job, _ = store.upsert_job({"title": name, "source_id": source, "url": f"https://example.test/{name}"})
    with store.connect() as con:
        con.execute(
            "INSERT OR IGNORE INTO sources(id,name,last_status,last_scan_at) VALUES (?,?,?,?)",
            (source, source, status, _ago(scan)),
        )
        con.execute("UPDATE jobs SET last_seen=?, first_seen=? WHERE id=?", (_ago(age), _ago(age), job))
    return job


def _usage():
    with store.connect() as con:
        con.executemany(
            "INSERT INTO usage_log(session_id,kind,created_at,owner) VALUES (?,'test',?,'other')",
            [(None, _ago(366)), ("reserved:ref", _ago(400)), ("unconfirmed", _ago(400)),
             (None, _ago(364)), (None, "invalid"), (None, "1")],
        )


def _cli(*args):
    return subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts" / "retention.py"), *args],
        env={"APP_DATA_DIR": str(config.DATA_DIR)}, text=True, capture_output=True, timeout=15,
    )


def test_cli_defaults_to_counts_without_changes_and_apply_is_idempotent():
    old = _job("never-output-this-title")
    fresh = _job("recent", age=179)
    _job("failed", source="broken", status="failed")
    _job("unchecked", source="unverified", scan=200)
    _job("private", source="Import:other")
    _usage()
    stamp = store.catalogue_stamp()
    store.save_token_df({"old": 1}, 1, stamp)
    with store.connect() as con:
        con.execute("INSERT INTO meta VALUES (?, '{}')", (f"job_facts:{old}",))
        con.execute("INSERT INTO meta VALUES (?, '{}')", (f"job_facts:{fresh}",))
    index = config.DATA_DIR / "index" / "public-vacancies.npz"
    index.parent.mkdir()
    index.write_bytes(b"synthetic cache")
    first = _cli()
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout) == {"mode": "preview", "expired_jobs": 1, "usage_rows": 1, "unfinished_tasks": 0}
    assert _cli("--a").returncode == 2  # applying requires the exact flag
    assert index.exists() and store.catalogue_stamp() == stamp and store.load_token_df()
    assert source_overview()[0]["public"] == 2
    applied = _cli("--apply")
    assert applied.returncode == 0 and json.loads(applied.stdout)["mode"] == "applied"
    assert retain(apply=True) == {"expired_jobs": 0, "usage_rows": 0, "unfinished_tasks": 0}
    assert not index.exists() and store.catalogue_stamp() != stamp and store.load_token_df() is None
    assert source_overview()[0]["public"] == 1
    with store.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 4
        assert con.execute("SELECT 1 FROM jobs WHERE id=?", (old,)).fetchone() is None
        keys = {row[0] for row in con.execute("SELECT key FROM meta")}
        assert {f"list:v1:{old}", f"job_facts:{old}"}.isdisjoint(keys)
        assert {f"list:v1:{fresh}", f"job_facts:{fresh}"} <= keys
        assert con.execute("SELECT COUNT(*) FROM usage_log").fetchone()[0] == 5
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []


def test_any_owner_history_document_metadata_or_task_link_preserves_posting():
    post = [_job(f"old-{number}") for number in range(14)]
    with store.connect() as con:
        con.execute("INSERT INTO job_states(owner,job_id,rank_score) VALUES ('other',?,0)", (post[0],))
        con.execute("INSERT INTO feedback(owner,job_id,vote,created_at) VALUES ('other',?,1,'past')", (post[1],))
        con.execute("INSERT INTO documents(owner,job_id,kind,version,created_at) VALUES ('other',?,'cv',1,'past')", (post[2],))
        con.execute("INSERT INTO job_events(owner,job_id,kind,value,at) VALUES ('x',?,'vote','1','now')", (post[3],))
        con.execute("UPDATE jobs SET match_score=1 WHERE id=?", (post[4],))
        con.execute("UPDATE jobs SET status='saved' WHERE id=?", (post[5],))
        con.executemany(
            "INSERT INTO user_meta(owner,key,value) VALUES ('other',?,?)",
            [(f"plan:{post[6]}", "{}"), (f"application:{post[7]}", "note"),
             (f"document_sequence:{post[8]}:cv", "2"), ("start_swipe", json.dumps([post[9]])),
             ("last_swipe", json.dumps({"job": post[10]}))],
        )
        con.execute(
            "INSERT INTO tasks(kind, payload_json, result_json, dedupe_key, status, created_at) "
            "VALUES ('document',?,?,?,'done','past')",
            (json.dumps({"job_id": post[11]}), json.dumps({"job_id": post[12]}), f"document:other:{post[13]}:cv"),
        )
    assert retain(apply=True)["expired_jobs"] == 0


@pytest.mark.parametrize("role", ["web", "worker"])
def test_busy_workspace_or_queued_task_refuses_apply_but_allows_preview(role):
    _usage()
    with runtime_lock.exclusive_data_dir(config.DATA_DIR, role):
        assert retain()["usage_rows"] == 1
        with pytest.raises(RuntimeError, match="already running"):
            retain(apply=True)
    with store.connect() as con:
        con.execute("INSERT INTO tasks(kind,status,created_at) VALUES ('scan','queued','now')")
    assert retain()["unfinished_tasks"] == 1
    with pytest.raises(RuntimeError, match="Unfinished tasks"):
        retain(apply=True)
    assert retain()["usage_rows"] == 1


def test_missing_or_outdated_database_is_never_created_or_upgraded(monkeypatch, tmp_path):
    with store.connect() as con:
        con.execute("PRAGMA user_version=1")
    with pytest.raises(RuntimeError, match="schema mismatch"):
        retain(apply=True)
    with store.connect() as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
    empty = tmp_path / "empty"
    monkeypatch.setattr(config, "DATA_DIR", empty)
    monkeypatch.setattr(config, "DB_PATH", empty / "app.db")
    assert _cli().returncode == 1 and not empty.exists()


def test_linked_index_or_external_writer_aborts_both_deletes(tmp_path):
    _job("old")
    _usage()
    with store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            retain(apply=True)
    external = tmp_path / "external"
    external.mkdir()
    (config.DATA_DIR / "index").symlink_to(external, target_is_directory=True)
    with pytest.raises(RuntimeError, match="linked"):
        retain(apply=True)
    assert retain() == {"expired_jobs": 1, "usage_rows": 1, "unfinished_tasks": 0}


def test_linked_database_or_sidecar_is_refused_before_opening(monkeypatch, tmp_path):
    root = tmp_path / "linked"
    root.mkdir()
    db = root / "app.db"
    db.hardlink_to(config.DB_PATH)
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "DB_PATH", db)
    with pytest.raises(RuntimeError, match="existing Jobcraft database"):
        retain(apply=True)
    db.unlink()
    db.touch()
    (root / "app.db-wal").symlink_to(tmp_path / "unused")
    with pytest.raises(RuntimeError, match="linked database sidecar"):
        retain(apply=True)
