"""The one walk over an account's live vacancies that ranking, System One and routing share."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from .. import tenancy
from .connection import connect, stale_cutoff
from .jobs import _disabled_user_sources, _job_select, import_source

log = logging.getLogger("jobcraft")

# A memory safety net, not a working limit. The walk is newest first, so a cap that
# binds leaves the oldest live vacancies unranked and unassessed. In the worker 28,318
# rows peak near 760 MB (2026-11-14); keep full walks out of the 768 MB web process.
MATCHING_LIMIT = 60000
# First swipe only. Keep the synchronous walk as small as the list it supplies.
WEB_WALK_LIMIT = 400


def save_rank_markers(markers: dict[int, str]) -> None:
    """Remember ranks computed without old assessments, in one transaction per pass."""
    if not markers:
        return
    with connect() as con:
        con.executemany(
            "INSERT INTO user_meta(owner,key,value) VALUES (?,?,?) "
            "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value WHERE value<>excluded.value",
            ((tenancy.user_id(), f"clean_rank:{job_id}", marker) for job_id, marker in markers.items()),
        )


def _ids(con, limit=None, *, ranked=False) -> list[int]:
    disabled = _disabled_user_sources()
    params: list = [tenancy.user_id(), stale_cutoff(), import_source(), *disabled]
    source_sql = (
        " AND (source_id IS NULL OR source_id NOT IN (" + ",".join("?" for _ in disabled)
        + ") OR status IN ('saved','applied','interview','offer','rejected', 'accepted', 'declined', 'withdrawn'))"
        if disabled
        else ""
    )
    cap = limit or MATCHING_LIMIT
    rows = con.execute(
        "SELECT id,rank_score FROM ("
        + _job_select()
        + ") WHERE NOT (last_seen < ? AND status NOT IN ('saved','applied','interview','offer','rejected', 'accepted', 'declined', 'withdrawn') "
        "AND EXISTS (SELECT 1 FROM sources src WHERE src.id=source_id "
        "AND src.last_status='ok' AND src.last_scan_at > last_seen)) "
        "AND (source_id IS NULL OR source_id NOT LIKE 'import:%' OR source_id=?)"
        + source_sql
        + " ORDER BY COALESCE(posted_at, first_seen) DESC, id DESC LIMIT ?",
        (*params, cap + 1),  # one more, to know whether the cap left anything out
    ).fetchall()
    if len(rows) > cap and limit is None:
        log.warning("matching walk capped at %d vacancies: older live ones are left out", cap)
    rows = rows[:cap]
    if ranked:
        rows.sort(key=lambda row: row["rank_score"] if row["rank_score"] is not None else -1, reverse=True)
    return [row["id"] for row in rows]


# Keep the sorter narrow. Walking json_each first preserves ties and streams
# the associated bodies by primary key instead of sorting or retaining them.
def _rows(con, ids: str, fields="job.*", where="", params=()):
    return con.execute(
        f"SELECT {fields} FROM json_each(?) AS picked CROSS JOIN ({_job_select()}) AS job "
        f"ON job.id=picked.value {where}",
        (ids, tenancy.user_id(), *params),
    )


_META = ("job.id, content_hash, title, company, location, hours, source_id, url, lat, lon, "
         "status, vote, match_score, profile_hash, signals_key")


@contextmanager
def ranking_inputs(limit: int | None = None) -> Iterator[tuple[sqlite3.Cursor, sqlite3.Cursor, sqlite3.Cursor]]:
    """Three views of one snapshot. Never retain all descriptions for calibration or taste."""
    with connect() as con:
        con.execute("BEGIN")
        ids = json.dumps(_ids(con, limit))
        pairs = _rows(con, ids, _META + ",typed_signals",
                      "WHERE match_score IS NOT NULL AND typed_signals IS NOT NULL")
        # A label only needs vacancy fingerprint fields for a stored verdict.
        identity = ("title", "company", "location", "hours", "url", "lat", "lon")
        labels = _rows(con, ids, "job.id, content_hash, source_id, status, vote, match_score, profile_hash, "
                       + ", ".join(f"CASE WHEN match_score IS NOT NULL THEN {key} END AS {key}" for key in identity))
        yield pairs, labels, _rows(con, ids)


def matching_batches(*, ranked: bool = False, size: int = 256) -> Iterator[list[sqlite3.Row]]:
    """Bound the working set. Close each read before awaiting a provider response."""
    with connect() as con:
        ids = _ids(con, ranked=ranked)
    for start in range(0, len(ids), size):
        with connect() as con:
            batch = _rows(con, json.dumps(ids[start:start + size]), where=(
                "WHERE source_id IS NULL OR source_id NOT LIKE 'import:%' OR source_id=?"
            ), params=(import_source(),)).fetchall()
        yield batch


def list_jobs_for_matching(limit: int | None = None) -> list:
    with connect() as con:
        con.execute("BEGIN")
        return _rows(con, json.dumps(_ids(con, limit))).fetchall()
