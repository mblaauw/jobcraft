"""SQLite job_state operations."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

from .. import tenancy
from .connection import connect, now
from .job_events import _add as _add_event
from .jobs import VISIBLE_SOURCE, _job_select, import_source


def _set_job_state(con, job_id, **fields):
    allowed = {
        "status",
        "vote",
        "match_score",
        "match_reason",
        "profile_hash",
        "rank_score",
        "typed_signals",
        "signals_key",
        "signal_confidence",
        "travel_key",
        "travel_json",
    }
    if not fields or fields.keys() - allowed:
        raise ValueError("Unknown or empty job state column")
    names = list(fields)
    con.execute(
        "INSERT INTO job_states(owner,job_id,"
        + ",".join(names)
        + ") VALUES ("
        + ",".join("?" for _ in range(len(names) + 2))
        + ") ON CONFLICT(owner,job_id) DO UPDATE SET "
        + ",".join(f"{name}=excluded.{name}" for name in names),
        (tenancy.user_id(), job_id, *fields.values()),
    )


def update_job_signals(
    job_id: int,
    rank_score: float,
    signals_json: str,
    signals_key: str,
    confidence: float,
    *,
    expected_vote: int | None = None,
) -> None:
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            f"SELECT vote FROM ({_job_select()}) WHERE id=? AND {VISIBLE_SOURCE}",
            (tenancy.user_id(), job_id, import_source()),
        ).fetchone()
        if row is None:
            return
        # A vote made during the provider call owns the new rank. Retain the answer.
        unchanged = expected_vote is None or int(row["vote"] or 0) == expected_vote
        _set_job_state(
            con,
            job_id,
            **({"rank_score": rank_score} if unchanged else {}),
            typed_signals=signals_json,
            signals_key=signals_key,
            signal_confidence=confidence,
        )


def get_job_travel(job_id: int, key: str) -> str | None:
    with connect() as con:
        row = con.execute(
            "SELECT travel_json FROM job_states JOIN jobs ON jobs.id=job_id "
            f"WHERE owner=? AND job_id=? AND travel_key=? AND {VISIBLE_SOURCE}",
            (tenancy.user_id(), job_id, key, import_source()),
        ).fetchone()
    return row["travel_json"] if row else None


def set_job_travel(job_id: int, key: str, payload: str) -> None:
    with connect() as con:
        # Transient scoring inputs need no persisted cache or fabricated parent.
        if con.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
            _set_job_state(con, job_id, travel_key=key, travel_json=payload)


def set_job_travels(entries: dict[int, tuple[str, str]]) -> None:
    """Persist many travel estimates (job id -> key, payload) in one transaction."""
    if not entries:
        return
    with connect() as con:
        owner = tenancy.user_id()
        con.executemany(
            "INSERT INTO job_states(owner,job_id,travel_key,travel_json) VALUES(?,?,?,?) "
            "ON CONFLICT(owner,job_id) DO UPDATE SET travel_key=excluded.travel_key,travel_json=excluded.travel_json",
            ((owner, job_id, key, payload) for job_id, (key, payload) in entries.items()),
        )


def set_rank_scores(scores: dict[int, float], *, revision: str | None = None) -> bool:
    """Persist deterministic rank scores for many jobs in one transaction."""
    with connect() as con:
        owner = tenancy.user_id()
        if revision is not None:
            # A vote committed while this pass was computing has its own follow-up.
            # Do not let the older snapshot override the new vote in the meantime.
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT value FROM user_meta WHERE owner=? AND key='feedback_revision'", (owner,)).fetchone()
            if (row[0] if row else "0") != revision:
                return False
        con.executemany(
            "INSERT INTO job_states(owner,job_id,rank_score) VALUES(?,?,?) "
            "ON CONFLICT(owner,job_id) DO UPDATE SET rank_score=excluded.rank_score "
            "WHERE rank_score IS NOT excluded.rank_score",
            ((owner, job_id, score) for job_id, score in scores.items()),
        )
    return True


def light_job_states(*, changed: int | None = None) -> list:
    """Only what a vote re-rank needs, without the long texts, for every vacancy."""
    sql = (
        "SELECT id, content_hash, title, company, location, hours, source_id, url, lat, lon, "
        "status, vote, match_score, profile_hash, rank_score, signals_key FROM (" + _job_select() + ") "
        f"WHERE {VISIBLE_SOURCE}"
    )
    params: list[str | int] = [tenancy.user_id(), import_source()]
    if changed is not None:
        # Without semantic neighbours a plain, unvoted rule score cannot change.
        # Keep stale assessments, cleared votes and every affected rank in the pass.
        sql += (" AND (id=? OR vote!=0 OR signals_key IS NOT NULL OR match_score IS NOT NULL"
                " OR rank_score IS NULL OR rank_score<=10 OR rank_score>=80)")
        params.append(changed)
    with connect() as con:
        return con.execute(sql, params).fetchall()


def set_job_vote(job_id: int, vote: int) -> None:
    """Store the account's up/down vote (1, -1 or 0) plus a learning event."""
    with connect() as con:
        record_vote(con, job_id, vote)


def record_vote(con: sqlite3.Connection, job_id: int, vote: int, *, rank: float | None = None) -> None:
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    if not con.execute(f"SELECT 1 FROM jobs WHERE id=? AND {VISIBLE_SOURCE}", (job_id, import_source())).fetchone():
        raise ValueError("unavailable vacancy")
    fields: dict[str, float] = {"vote": vote}
    if rank is not None:
        fields["rank_score"] = rank
    _set_job_state(con, job_id, **fields)
    bump_feedback(con)
    # A reason explains only the previous negative vote. Keep the historical
    # pre-answer rank and event log when a vote is changed or cleared.
    con.execute(
        "UPDATE user_meta SET value=json_remove(value,'$.reason','$.reason_at') "
        "WHERE owner=? AND key=? AND json_valid(value)",
        (tenancy.user_id(), f"judgement:{job_id}"),
    )
    con.execute(
        "INSERT INTO feedback(job_id, vote, created_at,owner) VALUES (?,?,?,?)",
        (job_id, vote, now(), tenancy.user_id()),
    )


def record_reason(con: sqlite3.Connection, job_id: int, reason: str) -> bool:
    """Check the current vote under the write lock so a late reason cannot undo a clear."""
    owner, key = tenancy.user_id(), f"judgement:{job_id}"
    con.execute("BEGIN IMMEDIATE")
    row = con.execute(
        f"SELECT 1 FROM ({_job_select()}) WHERE id=? AND {VISIBLE_SOURCE} AND (vote<0 OR status='ignored')",
        (owner, job_id, import_source()),
    ).fetchone()
    if not row:
        return False
    stored = con.execute("SELECT value FROM user_meta WHERE owner=? AND key=?", (owner, key)).fetchone()
    try:
        record = json.loads(stored[0]) if stored else {}
    except (ValueError, TypeError):
        record = {}
    if not isinstance(record, dict):
        record = {}
    record.update(reason=reason, reason_at=now())
    con.execute("INSERT OR REPLACE INTO user_meta(owner,key,value) VALUES (?,?,?)",
                (owner, key, json.dumps(record)))
    bump_feedback(con)
    _add_event(con, job_id, "reason", reason)
    return True


def bump_feedback(con: sqlite3.Connection) -> None:
    con.execute(
        "INSERT INTO user_meta(owner,key,value) VALUES(?,'feedback_revision','1') "
        "ON CONFLICT(owner,key) DO UPDATE SET value=value+1", (tenancy.user_id(),)
    )


def large_catalogue(limit: int) -> bool:
    """Bound the probe even when the last ranking is missing or partial."""
    with connect() as con:
        return con.execute(
            f"SELECT 1 FROM jobs WHERE {VISIBLE_SOURCE} LIMIT 1 OFFSET ?", (import_source(), limit)
        ).fetchone() is not None


def list_votes() -> dict:
    """Jobs this account voted on, split into up/down, for the feedback learner."""
    with connect() as con:
        rows = con.execute(
            "SELECT id,title,company,source_id,description,vote FROM ("
            + _job_select()
            + f") WHERE vote != 0 AND {VISIBLE_SOURCE} ORDER BY id DESC",
            (tenancy.user_id(), import_source()),
        ).fetchall()
    return {
        "up": [row for row in rows if row["vote"] > 0],
        "down": [row for row in rows if row["vote"] < 0],
    }


def update_job_status(job_id: int, status: str) -> None:
    """Every status change lands here, so this is also where its history is kept."""
    with connect() as con:
        row = con.execute(
            "SELECT status FROM job_states WHERE owner=? AND job_id=?", (tenancy.user_id(), job_id)
        ).fetchone()
        previous = (row["status"] if row else None) or "new"
        _set_job_state(con, job_id, status=status)
        if status != previous:
            _add_event(con, job_id, "status", status, previous=previous)


def update_job_match(job_id: int, score: float, reason: str, profile_hash: str) -> None:
    with connect() as con:
        _set_job_state(
            con, job_id, match_score=score, match_reason=reason, profile_hash=profile_hash
        )
        _add_event(con, job_id, "verdict", f"{score:g}")  # the score only; the reason stays in job_states


def restamp_verdicts(old_key: Callable[[sqlite3.Row], str], new_key: Callable[[sqlite3.Row], str]) -> int:
    """Give this account's verdicts stored under ``old_key(job)`` the key ``new_key(job)``."""
    with connect() as con:
        rows = con.execute(
            "SELECT id, content_hash, title, company, location, hours, source_id, url, lat, lon, "
            "profile_hash FROM (" + _job_select() + f") WHERE match_score IS NOT NULL AND {VISIBLE_SOURCE}",
            (tenancy.user_id(), import_source()),
        ).fetchall()
        changed = [row for row in rows if row["profile_hash"] == old_key(row)]
        for row in changed:
            _set_job_state(con, row["id"], profile_hash=new_key(row))
    return len(changed)
