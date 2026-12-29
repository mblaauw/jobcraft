"""Offline, opt-in retention. Preview and apply use the same consistent database snapshot."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta

from .. import config, runtime_lock
from ..migrations import MIGRATIONS
from .connection import stale_cutoff
from .ingestion import bump_catalogue
from .job_list_filters import _OVERVIEW
from .jobs import PUBLIC_SOURCE

JOB_DAYS = 180
USAGE_DAYS = 365

# Match the catalogue's stale rule. An old disappearance during a failed scan
# is not evidence that a posting has closed. Keep all legacy or owned signals.
_EXPIRED = f"""
    SELECT j.id FROM sources src JOIN jobs j ON j.source_id=src.id
    WHERE {PUBLIC_SOURCE} AND src.last_status='ok'
      AND j.last_seen GLOB '????-??-??*' AND src.last_scan_at GLOB '????-??-??*'
      AND j.last_seen < ? AND julianday(j.last_seen) < julianday(?)
      AND julianday(src.last_scan_at) > julianday(j.last_seen)
      AND j.status='new' AND j.vote=0 AND j.match_score IS NULL
      AND j.match_reason IS NULL AND j.profile_hash IS NULL AND j.rank_score IS NULL
      AND j.typed_signals IS NULL AND j.signals_key IS NULL AND j.signal_confidence IS NULL
    EXCEPT SELECT job_id FROM job_states
    EXCEPT SELECT job_id FROM feedback
    EXCEPT SELECT job_id FROM documents
    EXCEPT SELECT job_id FROM job_events
"""
# Keep outstanding charges even when their timestamps predate the normal window.
_OLD_USAGE = """
    created_at < ? AND created_at GLOB '????-??-??*' AND julianday(created_at) < julianday(?)
    AND (session_id IS NULL OR (session_id NOT GLOB 'reserved:*' AND session_id <> 'unconfirmed'))
"""
_LISTS = {
    "start_swipe", "last_swipe", "judge_round", "new_matches", "new_matches_shown",
    "match_alerted", "verdict_failed",
}
_NUMBERS = re.compile(r"(?<!\d)\d{1,19}(?!\d)")
_DERIVED = re.compile(r"(?:list:v\d+|job_facts):(\d{1,19})")


def _protect(candidates: set[int], text: str | None) -> None:
    for number in _NUMBERS.findall(text or ""):
        candidates.discard(int(number))


def _unreferenced(con: sqlite3.Connection, cutoff: str) -> set[int]:
    ids = {row[0] for row in con.execute(_EXPIRED, (cutoff, cutoff))}
    if not ids:
        return ids
    # A missing foreign key must not discard a plan, note, document sequence,
    # judgement, onboarding queue, saved assessment or historical task link.
    for key, value, shared in con.execute(
        "SELECT key,value,1 FROM meta UNION ALL SELECT key,value,0 FROM user_meta"
    ):
        if shared and _DERIVED.fullmatch(key):
            continue
        for number in re.findall(r"(?:^|:)(\d{1,19})(?=:|$)", key):
            ids.discard(int(number))
        if key in _LISTS:
            _protect(ids, value)
        else:
            for number in re.findall(r'(?:/jobs/|"job(?:_id)?"\s*:\s*"?)(\d{1,19})', value):
                ids.discard(int(number))
    for task in con.execute("SELECT payload_json,result_json,dedupe_key FROM tasks"):
        for value in task:
            _protect(ids, value)
    return ids


def _remove_jobs(con: sqlite3.Connection, ids: set[int]) -> None:
    index = config.DATA_DIR / "index" / "public-vacancies.npz"
    if index.parent.is_symlink() or index.is_symlink():
        raise RuntimeError("Refusing to remove a linked embedding index.")
    con.execute("DELETE FROM jobs WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(list(ids)),))
    keys = [
        (key,) for (key,) in con.execute("SELECT key FROM meta WHERE key GLOB 'list:v*:*' OR key GLOB 'job_facts:*'")
        if (match := _DERIVED.fullmatch(key)) and int(match[1]) in ids
    ]
    con.executemany("DELETE FROM meta WHERE key=?", keys)
    con.execute("DELETE FROM token_df")
    con.execute(
        "DELETE FROM meta WHERE key IN (?, 'token_df_total','token_df_public_total','token_df_catalogue')",
        (_OVERVIEW,),
    )
    con.execute("UPDATE user_meta SET value='' WHERE key='queue_depth_digest'")
    bump_catalogue(con)
    # This file is disposable. If its removal fails, roll back the database.
    index.unlink(missing_ok=True)


def retain(*, apply: bool = False) -> dict[str, int]:
    """Counts only, across all owners. Never bootstrap, migrate, or create a missing database."""
    db = config.DB_PATH
    if db.parent != config.DATA_DIR or db.is_symlink() or not db.is_file() or db.stat().st_nlink != 1:
        raise RuntimeError("An existing Jobcraft database in APP_DATA_DIR is required.")
    if any(db.with_name(db.name + suffix).is_symlink() for suffix in ("-wal", "-shm", "-journal")):
        raise RuntimeError("Refusing to use a linked database sidecar.")
    mode = "rw" if apply else "ro"
    now = datetime.now(UTC)
    jobs_before = min(stale_cutoff(), (now - timedelta(days=JOB_DAYS)).isoformat())
    usage_before = (now - timedelta(days=USAGE_DAYS)).isoformat()
    lock = runtime_lock.exclusive_data_dir(config.DATA_DIR) if apply else nullcontext()
    with lock, closing(sqlite3.connect(f"{db.as_uri()}?mode={mode}", uri=True, timeout=0)) as con, con:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        if con.execute("PRAGMA user_version").fetchone()[0] != len(MIGRATIONS):
            raise RuntimeError("Database schema mismatch. Retention never runs migrations.")
        pending = con.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('queued','running')").fetchone()[0]
        if pending and apply:
            raise RuntimeError("Unfinished tasks remain. Finish or resolve them before retention.")
        ids = _unreferenced(con, jobs_before)
        args = (usage_before, usage_before)
        usage = con.execute("SELECT COUNT(*) FROM usage_log WHERE " + _OLD_USAGE, args).fetchone()[0]
        if apply:
            if usage:
                con.execute("DELETE FROM usage_log WHERE " + _OLD_USAGE, args)
            if ids:
                _remove_jobs(con, ids)
    return {"expired_jobs": len(ids), "usage_rows": usage, "unfinished_tasks": pending}
