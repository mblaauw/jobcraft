"""Atomic claim, completion and recovery of queued work."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import cast

from .. import store
from ..contracts import ClaimedTask
from .recovery import release_document
from .task_queries import INTERRUPTED
from .task_submission import AGAIN

RESUMABLE_KINDS = ("scan", "match", "rerank")


def _follow_up(con: sqlite3.Connection, task_id: int) -> None:
    """Queue the pass that was asked for while this one ran. Called once the row has ended."""
    row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None or row["status"] not in ("done", "error") or not row["dedupe_key"]:
        return
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except ValueError:
        return
    if not isinstance(payload, dict) or not payload.pop(AGAIN, None):
        return
    con.execute(
        "INSERT INTO tasks(owner, kind, payload_json, dedupe_key, created_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(dedupe_key) WHERE status IN ('queued','running') DO NOTHING",
        (row["owner"], row["kind"], json.dumps(payload, ensure_ascii=False), row["dedupe_key"], store.now()),
    )


def claim_next(background_room: int | None = None) -> ClaimedTask | None:
    """`background_room`: how many rounds nobody watches may run at once, so a worker stays free for
    what a person asked for on screen. None means no limit."""
    with store.connect() as con:
        row = con.execute(
            "UPDATE tasks SET status='running', started_at=?, heartbeat_at=?, "
            "attempts=attempts+1 WHERE id=("
            "SELECT id FROM tasks t WHERE status='queued' "
            "AND (kind != 'scan' OR NOT EXISTS ("
            "  SELECT 1 FROM tasks running WHERE running.kind='scan' AND running.status='running')) "
            "AND (kind NOT IN ('match','consolidate','document') OR owner IS NULL OR NOT EXISTS ("
            "  SELECT 1 FROM tasks running WHERE running.owner=t.owner "
            "  AND running.kind IN ('match','consolidate','document') AND running.status='running' "
            # Someone is watching the screen for a document; a background match round of
            # minutes must not hold it up. Spending is reserved per attempt, so both may run.
            "  AND NOT (t.kind='document' AND running.kind='match'))) "
            "AND (? IS NULL OR kind NOT IN ('scan','match','index','digest') OR ("
            "  SELECT COUNT(*) FROM tasks busy WHERE busy.status='running' "
            "  AND busy.kind IN ('scan','match','index','digest')) < ?) "
            # Rounds nobody watches go after anything a person is waiting for on screen.
            "ORDER BY kind IN ('scan','match','index','digest'), id LIMIT 1) AND status='queued' RETURNING *",
            (store.now(), store.now(), background_room, background_room),
        ).fetchone()
        # RETURNING * contains every task column, including the fields required by handlers.
        return cast(ClaimedTask, dict(row)) if row else None


def heartbeat(task_id: int) -> None:
    with store.connect() as con:
        con.execute(
            "UPDATE tasks SET heartbeat_at=? WHERE id=? AND status='running'",
            (store.now(), task_id),
        )


def finish(task_id: int, result: dict | None = None) -> None:
    with store.connect() as con:
        con.execute(
            "UPDATE tasks SET status='done', result_json=?, finished_at=? "
            "WHERE id=? AND status='running'",
            (json.dumps(result or {}, ensure_ascii=False), store.now(), task_id),
        )
        _follow_up(con, task_id)


def _release_status(con: sqlite3.Connection, task_id: int) -> None:
    """A claim can fail before the handler gets to clear the account's busy flag."""
    row = con.execute("SELECT kind,owner,payload_json FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        return
    if row["kind"] == "document":
        release_document(con, row["owner"], row["payload_json"])
        return
    key = {"consolidate": "bootstrap_status", "match": "match_status"}.get(row["kind"])
    if key:
        con.execute(
            "UPDATE user_meta SET value='interrupted' WHERE owner=? AND key=? AND value='running' "
            "AND NOT EXISTS (SELECT 1 FROM tasks WHERE owner=? AND kind=? AND status IN ('queued','running'))",
            (row["owner"], key, row["owner"], row["kind"]),
        )


def fail(task_id: int, error: str, result: dict | None = None) -> None:
    with store.connect() as con:
        changed = con.execute(
            "UPDATE tasks SET status='error', error=?, result_json=?, finished_at=? "
            "WHERE id=? AND status='running'",
            (error[:1000], json.dumps(result) if result is not None else None, store.now(), task_id),
        )
        if changed.rowcount:
            _follow_up(con, task_id)
            _release_status(con, task_id)


def _close_interrupted(con: sqlite3.Connection, row: sqlite3.Row, *, resume: bool = True) -> bool:
    """Requeue resumable rounds once after restart, carrying over the attempt count.

    Never queue a replacement for a stale heartbeat. Its handler may still be running.
    """
    again = resume and row["kind"] in RESUMABLE_KINDS and int(row["attempts"] or 0) < 2
    con.execute(
        "UPDATE tasks SET status=?, error=?, finished_at=? WHERE id=? AND status='running'",
        (
            "interrupted" if again else "error",
            INTERRUPTED + (" Staat opnieuw in de wachtrij." if again else " Probeer opnieuw."),
            store.now(),
            row["id"],
        ),
    )
    if again:
        # The round starts over and reads everything fresh, so a follow-up asked for during
        # the interrupted run is already served by it.
        con.execute(
            "INSERT INTO tasks(owner, kind, payload_json, dedupe_key, attempts, created_at) "
            f"VALUES (?,?,json_remove(?,'$.{AGAIN}'),?,?,?) "
            "ON CONFLICT(dedupe_key) WHERE status IN ('queued','running') DO NOTHING",
            (row["owner"], row["kind"], row["payload_json"], row["dedupe_key"], row["attempts"], store.now()),
        )
    elif resume:  # a re-rank cut off by a restart still owes the pass that was asked for
        _follow_up(con, row["id"])
    _release_status(con, row["id"])
    return again


def interrupted(task_id: int) -> bool:
    """A handler reported that a restart cut it off; True when the round is queued again."""
    with store.connect() as con:
        row = con.execute("SELECT * FROM tasks WHERE id=? AND status='running'", (task_id,)).fetchone()
        return bool(row) and _close_interrupted(con, row)


def recover_interrupted() -> int:
    """Only at startup while holding the exclusive data-directory process lock."""
    with store.connect() as con:
        rows = con.execute("SELECT * FROM tasks WHERE status='running'").fetchall()
        for row in rows:
            _close_interrupted(con, row)
    return len(rows)


def recover_stale(timeout_seconds: int = 120) -> int:
    cutoff = (datetime.now(UTC) - timedelta(seconds=timeout_seconds)).isoformat()
    with store.connect() as con:
        rows = con.execute(
            "SELECT * FROM tasks WHERE status='running' AND heartbeat_at < ?",
            (cutoff,),
        ).fetchall()
        for row in rows:
            _close_interrupted(con, row, resume=False)
    return len(rows)
