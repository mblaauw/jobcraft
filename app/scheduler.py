"""Minimal in-process scheduler for shared scans."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from . import activity, ai_log, config, digest, store, tasks, tenancy

log = logging.getLogger("jobcraft.scheduler")

_STOP = threading.Event()
_THREAD: threading.Thread | None = None


def slots(raw: str) -> list[tuple[int, int]]:
    result = set()
    for item in raw.split(","):
        try:
            hour, minute = item.strip().split(":")
            hour, minute = int(hour), int(minute)
            if 0 <= hour < 24 and 0 <= minute < 60:
                result.add((hour, minute))
        except ValueError:
            continue
    return sorted(result)


def due_slot(now: datetime, raw: str, last: str | None) -> str | None:
    """Use Amsterdam wall times and persist UTC instants, latest slot only.

    An ambiguous autumn time fires on its first occurrence, never twice.
    """
    local = now.astimezone(ZoneInfo("Europe/Amsterdam"))
    last_instant = datetime.fromisoformat(last).astimezone(UTC) if last else None
    candidates = [
        (local - timedelta(days=days))
        .replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
        .astimezone(UTC)
        for days in (0, 1)
        for hour, minute in slots(raw)
    ]
    due = [candidate for candidate in candidates if candidate <= now]
    latest = max(due) if due else None
    return (
        latest.isoformat() if latest and (last_instant is None or latest > last_instant) else None
    )


def _schedule_times() -> str:
    return store.meta_get("scan_schedule_times", os.environ.get("SCAN_TIMES", "07:30,17:30")) or ""


def _schedule_enabled() -> bool:
    value = store.meta_get("scan_schedule_enabled")
    if value is None:
        return bool(os.environ.get("SCAN_TIMES", "07:30,17:30").strip())
    return value == "1"


def run_due(now: datetime | None = None) -> str | None:
    if not _schedule_enabled():
        return None
    now = now or datetime.now(UTC)
    raw = _schedule_times()
    if not raw.strip():
        return None
    due = due_slot(now, raw, store.meta_get("scheduler_last_fire"))
    if due:
        tasks.enqueue("scan", owner=None, dedupe_key="scan")
        store.meta_set("scheduler_last_fire", due)
    return due


def run_digest_due(now: datetime | None = None) -> bool:
    """Once a day after DIGEST_TIME; each task decides by itself whether its owner opted in."""
    if not digest.smtp_configured():
        return False
    local = (now or datetime.now(UTC)).astimezone(ZoneInfo("Europe/Amsterdam"))
    moments = slots(os.environ.get("DIGEST_TIME", "08:30"))
    today = local.date().isoformat()
    if not moments or (local.hour, local.minute) < moments[0]:
        return False
    if store.meta_get("digest_last_tick") == today:
        return False
    for owner in store.active_owners_with_profile():
        tasks.enqueue("digest", owner=owner, dedupe_key=f"digest:{owner}", active_only=True)
    # Marked only once everyone is queued: an error halfway is retried at the next tick, and a
    # digest task never sends twice on one day.
    store.meta_set("digest_last_tick", today)
    return True


_last_prune_day: str | None = None


def _prune_workspace_logs(now: datetime) -> None:
    """Include inactive accounts, even when nobody writes another log entry."""
    owners = [tenancy.LEGACY_ID]
    users = config.DATA_DIR / "users"
    if not users.is_symlink() and users.is_dir():
        owners.extend(p.name for p in users.iterdir() if not p.is_symlink() and p.is_dir())
    for owner in owners:
        for module in (activity, ai_log):
            try:
                module.prune(owner, now)
            except OSError:
                log.warning("could not prune a workspace's %s logs", module.__name__)


def run_prune_due(now: datetime | None = None) -> bool:
    """Once a day, expire sign-in history, finished tasks, page reads and workspace logs."""
    global _last_prune_day
    now = (now or datetime.now(UTC)).astimezone(UTC)
    today = now.date().isoformat()
    if _last_prune_day == today:
        return False
    for prune in (store.prune_auth_events, store.prune_auth_sessions, tasks.prune, store.prune_detail_fetches):
        try:
            prune()
        except sqlite3.OperationalError as exc:  # one table busy or absent does not stop the others
            log.warning("prune %s skipped: %s", prune.__name__, exc)
    _prune_workspace_logs(now)
    _last_prune_day = today
    return True


def start() -> None:
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    _STOP.clear()

    def loop():
        while not _STOP.wait(60):
            # Each on its own, and never silent: a failing scan trigger must not also stop the
            # daily mail, and "no scans since Tuesday" needs a line in the log to be found.
            for step in (run_due, run_digest_due, run_prune_due):
                try:
                    step()
                except Exception:
                    log.exception("scheduler step %s failed", step.__name__)

    _THREAD = threading.Thread(target=loop, daemon=True)
    _THREAD.start()


def stop() -> None:
    """Finish an in-flight tick before the lifespan releases its process lock."""
    global _THREAD
    _STOP.set()
    if _THREAD:
        _THREAD.join()
        _THREAD = None
