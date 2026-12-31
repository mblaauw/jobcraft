"""Minimal in-process scheduler for shared scans."""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from . import activity, ai_log, config, digest, store, tasks, tenancy
from .config import env

log = logging.getLogger("jobcraft.scheduler")

_STOP = threading.Event()
_THREAD: threading.Thread | None = None


def slots(raw: str) -> list[tuple[int, int]]:
    result = set()
    for item in raw.split(","):
        try:
            hour, minute = map(int, item.strip().split(":"))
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


def schedule_times() -> str:
    return store.meta_get("scan_schedule_times", env("SCAN_TIMES")) or ""


def schedule_enabled() -> bool:
    value = store.meta_get("scan_schedule_enabled")
    if value is None:
        return bool(env("SCAN_TIMES").strip())
    return value == "1"


def _moment(value: str | None) -> datetime | None:
    """A stored time; one that cannot be read counts as absent, so it can never stop the scans."""
    try:
        return datetime.fromisoformat(value or "").astimezone(UTC)
    except ValueError:
        return None


def run_due(now: datetime | None = None) -> str | None:
    if not schedule_enabled():
        return None
    now = now or datetime.now(UTC)
    raw = schedule_times()
    if not raw.strip():
        return None
    last = store.meta_get("scheduler_last_fire")
    fired_at = _moment(last)
    if fired_at is None or fired_at > now:
        # A new installation has no missed runs to catch up on. A time in the future comes from a
        # clock that once ran ahead: waiting for that date would stop every scan until then.
        store.meta_set("scheduler_last_fire", now.isoformat())
        return None
    changed = store.meta_get("scheduler_not_before")  # the schedule was saved then: earlier times do not count
    changed_at = _moment(changed)
    if changed_at is not None and fired_at < changed_at <= now:
        last = changed
    due = due_slot(now, raw, last)
    if due:
        tasks.enqueue("scan", owner=None, dedupe_key="scan", follow=True)
        store.meta_set("scheduler_last_fire", due)
    return due


DIGEST_RETRY = timedelta(minutes=15)


def run_digest_due(now: datetime | None = None) -> bool:
    """Queue only outstanding digests. A delivery failure leaves the owner eligible."""
    if not digest.smtp_configured():
        return False
    local = (now or datetime.now(UTC)).astimezone(ZoneInfo("Europe/Amsterdam"))
    moments = slots(env("DIGEST_TIME"))
    today = local.date().isoformat()
    if not moments or (local.hour, local.minute) < moments[0]:
        return False
    # A mail server that is down is tried again after a pause, not every minute for the rest of the day.
    owners = store.digest_recipients(today, (local - DIGEST_RETRY).astimezone(UTC).isoformat())
    # A worker may finish after selection. The unique queue key and owner-scoped
    # daily marker in send_if_due protect against another send.
    for owner in owners:
        tasks.enqueue("digest", owner=owner, dedupe_key=f"digest:{owner}", active_only=True)
    return bool(owners)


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
    if schedule_enabled() and not slots(schedule_times()):
        log.warning("The scan times hold no valid time (use HH:MM, for example 07:30): nothing is scheduled.")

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
