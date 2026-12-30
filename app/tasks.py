"""SQLite-backed task queue primitives."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass

from . import account_lifecycle, memory, tenancy
from .contracts import ClaimedTask
from .store.task_queries import INTERRUPTED as INTERRUPTED
from .store.task_queries import failure_kinds as failure_kinds
from .store.task_queries import failures_overview as failures_overview
from .store.task_queries import get as get
from .store.task_queries import latest as latest
from .store.task_queries import list_for_owner as list_for_owner
from .store.task_queries import open_count as open_count
from .store.task_queries import prune as prune
from .store.task_queries import waiting as waiting
from .store.task_state import claim_next as claim_next
from .store.task_state import fail as fail
from .store.task_state import finish as finish
from .store.task_state import heartbeat as heartbeat
from .store.task_state import interrupted as interrupted
from .store.task_state import recover_interrupted as recover_interrupted
from .store.task_state import recover_stale as recover_stale
from .store.task_submission import AGAIN as AGAIN
from .store.task_submission import enqueue as enqueue
from .store.task_submission import enqueue_in as enqueue_in

HEARTBEAT_INTERVAL = 30.0
log = logging.getLogger("jobcraft.tasks")


class Interrupted(RuntimeError):
    """Raised by a handler that was cut off by a restart: the work did not fail, it did not finish."""


@dataclass(frozen=True)
class Failed:
    """A handled failure, with safe details for the owner when part of the task succeeded."""
    message: str
    result: dict | None = None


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


def run_one(*, resolve_owner: Callable[[str], dict | None] | None = None, background_room: int | None = None) -> bool:
    if stopping():  # a round requeued at shutdown waits for the next start
        return False
    task = claim_next(background_room)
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
                # Leave a worker free for what a person asks for on screen: rounds for several accounts took them all.
                worked = run_one(resolve_owner=resolve_owner, background_room=max(1, count - 1))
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
