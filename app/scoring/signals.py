"""Signal decoding, account travel snapshots and shared exclusion rules."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from functools import lru_cache

from .. import geo, store
from ..contracts import JobRow
from .route import HANDLED_STATUSES


def signals_of(job: JobRow) -> dict | None:
    try:
        raw = job["typed_signals"]
    except (IndexError, KeyError):
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _job_value(job, key):
    try:
        return job[key]
    except (KeyError, IndexError):
        return None


def _home_key(settings: dict) -> str:
    """Stored times change with where you live, never with how far you would travel."""
    where = {name: settings.get(name) for name in ("label", "lat", "lon")}
    raw = json.dumps({"version": geo.TRAVEL_VERSION, "home": where}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


def _times(job, settings: dict) -> dict:
    return geo.times(
        _job_value(job, "location"),
        _job_value(job, "lat"),
        _job_value(job, "lon"),
        description=_job_value(job, "description"),
        title=_job_value(job, "title"),
        home_settings=settings,
    )


def travel_of(job: JobRow, settings: dict | None = None, *, persist: bool = True) -> dict:
    """Stored minutes for this vacancy, judged against your budgets (or the ones given)."""
    settings = settings if settings is not None else geo.home()
    home_key = _home_key(settings)
    job_id = _job_value(job, "id")
    key = store.travel_key(home_key, {name: _job_value(job, name) for name in store.TRAVEL_FIELDS})
    found = None
    if job_id is not None:
        same_row = _job_value(job, "travel_key") == key
        cached = _job_value(job, "travel_json") if same_row else store.get_job_travel(job_id, key)
        if cached:
            try:
                parsed = json.loads(cached)
                found = parsed if isinstance(parsed, dict) else None
            except ValueError:
                found = None
    if found is None:
        found = _times(job, settings)
        if job_id is not None and persist:
            store.set_job_travel(job_id, key, json.dumps(found, ensure_ascii=False))
    return geo.judge(found, settings)


def batch_travel() -> Callable[[JobRow], dict]:
    """Reuse identical estimates only within this account and home snapshot."""
    settings = geo.home()
    home_key = _home_key(settings)

    @lru_cache(maxsize=256)
    def judge(raw: str) -> dict:
        times = json.loads(raw)
        if not isinstance(times, dict):
            raise ValueError("Malformed travel cache")
        return geo.judge(times, settings)

    def travel(job: JobRow) -> dict:
        raw = _job_value(job, "travel_json")
        if raw and _job_value(job, "travel_key") == store.travel_key(home_key, job):
            try:
                return judge(raw)
            except ValueError:
                pass
        return travel_of(job, settings)

    return travel


TRAVEL_CURRENT = "travel_current"
PAGE_TRAVEL_BATCH = 400


def refresh_travel(limit: int | None = None) -> int:
    """Bring stored travel estimates up to date, so lists can filter on them in SQL.

    Everything for the worker; a page passes a limit, because a whole catalogue takes tens of
    seconds after a move or a new account. Once all are current nothing is looked up again
    until vacancies arrive: that lookup alone read every row, on every list and Vandaag."""
    settings = geo.home()
    home_key = _home_key(settings)
    marker = f"{home_key}|{store.catalogue_stamp()}"
    if store.meta_get(TRAVEL_CURRENT) == marker:
        return 0
    after, total = 0, 0
    size = limit or WORKER_TRAVEL_BATCH
    while True:
        missing = (store.jobs_missing_travel(home_key, limit) if limit else
                   store.jobs_missing_travel(home_key, size, after=after))
        entries = {row["id"]: _entry(row, settings, home_key) for row in missing}
        store.set_job_travels(entries)
        total += len(entries)
        if len(entries) < size:
            store.meta_set(TRAVEL_CURRENT, marker)
            break
        if limit:
            break
        after = missing[-1]["id"]
    return total


WORKER_TRAVEL_BATCH = 512


def _entry(row: JobRow, settings: dict, home_key: str) -> tuple[str, str]:
    return store.travel_key(home_key, row), json.dumps(_times(row, settings), ensure_ascii=False)


def prepare_travel(rows: list[JobRow]) -> list[JobRow]:
    """Fill just the selected rows, once, without an extra database read per rule."""
    settings = geo.home()
    home_key = _home_key(settings)
    entries = {}
    ready = []
    for row in rows:
        if _job_value(row, "travel_json") and _job_value(row, "travel_key") == store.travel_key(home_key, row):
            ready.append(row)
        else:
            key, value = entries[row["id"]] = _entry(row, settings, home_key)
            ready.append({**row, "travel_key": key, "travel_json": value})
    store.set_job_travels(entries)
    return ready


def excluded_from_matching(job: JobRow) -> bool:
    """One shared skip rule for the Jev gate and LLM escalation."""
    if job["vote"] or job["status"] in HANDLED_STATUSES:
        return True
    return geo.too_far(travel_of(job))
