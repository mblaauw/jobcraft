"""SQLite-backed task queue primitives."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import account_lifecycle, memory, store, tenancy
from .contracts import ClaimedTask
from .store.recovery import release_document
from .task_queries import INTERRUPTED as INTERRUPTED
from .task_queries import failure_kinds as failure_kinds
from .task_queries import failures_overview as failures_overview
from .task_queries import get as get
from .task_queries import latest as latest
from .task_queries import list_for_owner as list_for_owner
from .task_queries import open_count as open_count
from .task_queries import prune as prune
from .task_queries import waiting as waiting
from .task_submission import AGAIN
from .task_submission import enqueue as enqueue
from .task_submission import enqueue_in as enqueue_in

# Whole rounds that are safe to start over, so a restart puts them back in the queue once.
RESUMABLE_KINDS = ("scan", "match", "rerank")
HEARTBEAT_INTERVAL = 30.0
log = logging.getLogger("jobcraft.tasks")


class Interrupted(RuntimeError):
    """Raised by a handler that was cut off by a restart: the work did not fail, it did not finish."""


@dataclass(frozen=True)
class Failed:
    """A handled failure, with safe details for the owner when part of the task succeeded."""
    message: str
    result: dict | None = None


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


def claim_next() -> ClaimedTask | None:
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
            # Rounds nobody watches go after anything a person is waiting for on screen.
            "ORDER BY kind IN ('scan','match','index','digest'), id LIMIT 1) AND status='queued' RETURNING *",
            (store.now(), store.now()),
        ).fetchone()
        return dict(row) if row else None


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


def cancel(task_id: int, *, owner: str | None) -> bool:
    """Cancel queued work only; running Python handlers cannot be preempted safely."""
    with store.connect() as con:
        cursor = con.execute(
            "UPDATE tasks SET status='cancelled', finished_at=? "
            "WHERE id=? AND owner IS ? AND status='queued'",
            (store.now(), task_id, owner),
        )
        if cursor.rowcount:
            _release_status(con, task_id)
    return cursor.rowcount > 0


type Handler = Callable[[ClaimedTask], dict | Failed | None]
_HANDLERS: dict[str, Handler] = {}
_STOP = threading.Event()
_WORKERS: list[threading.Thread] = []
_HEARTBEAT_STOP = threading.Event()
_HEARTBEAT_THREAD: threading.Thread | None = None
# Only retry terminal writes for handlers known to have exited locally.
# A late heartbeat alone cannot prove it is safe to replace a running job.
_UNFINISHED: set[int] = set()
_RUNNING: set[int] = set()
_RUNNING_GUARD = threading.Lock()


def handler(kind: str) -> Callable[[Handler], Handler]:
    def register(function: Handler) -> Handler:
        _HANDLERS[kind] = function
        return function

    return register


def _retry_terminal_writes() -> None:
    with _RUNNING_GUARD:
        pending = tuple(_UNFINISHED)
    for task_id in pending:
        try:
            fail(task_id, "De taak is gestopt. De laatste wijziging kon niet worden bevestigd.")
        except sqlite3.Error:
            continue
        with _RUNNING_GUARD:
            _UNFINISHED.discard(task_id)


def stopping() -> bool:
    return _STOP.is_set() and bool(_WORKERS)


def run_one(*, resolve_owner: Callable[[str], dict | None] | None = None) -> bool:
    if stopping():  # a round requeued at shutdown waits for the next start
        return False
    task = claim_next()
    if task is None:
        return False
    try:
        _execute(task, resolve_owner)
    except sqlite3.Error:
        with _RUNNING_GUARD:
            _UNFINISHED.add(task["id"])
        log.warning("Task status unavailable. The heartbeat will retry the final write.")
    return True


def _execute(task: ClaimedTask, resolve_owner: Callable[[str], dict | None] | None) -> None:
    function = _HANDLERS.get(task["kind"])
    if function is None:
        fail(task["id"], f"geen handler voor {task['kind']}")
        return
    with _RUNNING_GUARD:
        _RUNNING.add(task["id"])
    try:
        with account_lifecycle.access(task["owner"], wait=True):
            principal = None
            if task["owner"] is not None:
                principal = resolve_owner(task["owner"]) if resolve_owner else None
                if principal is None or principal.get("id") != task["owner"]:
                    raise RuntimeError("Taakeigenaar bestaat niet of is niet actief.")
            with tenancy.scope(principal):
                result = function(task)
        if isinstance(result, Failed):
            fail(task["id"], result.message, result.result)
        else:
            finish(task["id"], result if isinstance(result, dict) else {})
    except Interrupted:
        interrupted(task["id"])
    except Exception as exc:
        fail(task["id"], f"{type(exc).__name__}: {exc}")
    finally:
        with _RUNNING_GUARD:
            _RUNNING.discard(task["id"])
        memory.release()  # what the task freed counts against the container limit until then


def start_workers(
    count: int = 2, *, resolve_owner: Callable[[str], dict | None] | None = None
) -> None:
    global _HEARTBEAT_THREAD
    if _WORKERS or _HEARTBEAT_THREAD is not None:
        raise RuntimeError("task workers are already running")
    _STOP.clear()
    _HEARTBEAT_STOP.clear()

    def loop() -> None:
        memory.mark_task_thread()
        while not _STOP.is_set():
            try:
                worked = run_one(resolve_owner=resolve_owner)
            except sqlite3.OperationalError:
                log.warning("Task queue temporarily unavailable; retrying.")
                worked = False
            if not worked:
                _STOP.wait(0.5)

    def keep_alive() -> None:
        while not _HEARTBEAT_STOP.wait(HEARTBEAT_INTERVAL):
            with _RUNNING_GUARD:
                running = tuple(_RUNNING)
            _retry_terminal_writes()
            for task_id in running:
                try:
                    heartbeat(task_id)
                except sqlite3.OperationalError:
                    log.warning("Task heartbeat temporarily unavailable.")

    _HEARTBEAT_THREAD = threading.Thread(target=keep_alive, daemon=True)
    _HEARTBEAT_THREAD.start()
    for _ in range(max(1, count)):
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        _WORKERS.append(thread)


def stop_workers() -> None:
    """Finish current handlers before clients and the process lock are released."""
    global _HEARTBEAT_THREAD
    _STOP.set()
    for thread in _WORKERS:
        thread.join()
    _WORKERS.clear()
    _HEARTBEAT_STOP.set()
    if _HEARTBEAT_THREAD is not None:
        _HEARTBEAT_THREAD.join()
        _HEARTBEAT_THREAD = None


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
