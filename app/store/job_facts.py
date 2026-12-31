"""Public vacancy facts are reusable. An import's facts stay in its owner's metadata."""

from __future__ import annotations

import json

from .. import tenancy
from .connection import connect
from .jobs import PUBLIC_SOURCE, import_source

_PREFIX = "job_facts:"


def load_job_facts(ids: list[int] | None = None) -> dict[int, dict]:
    """Resolve visibility from the job, never from a historical cache entry."""
    owner = tenancy.user_id() if tenancy.current() else None
    limit = "" if ids is None else " AND j.id IN (SELECT value FROM json_each(:ids))"
    # Walk the batch first, then probe each metadata key. An unbound scan has
    # no private source and cannot read imports even via old shared keys.
    with connect() as con:
        rows = con.execute(
            "SELECT j.id, m.value FROM jobs j CROSS JOIN meta m ON m.key=:prefix||j.id "
            f"WHERE {PUBLIC_SOURCE}{limit} UNION ALL "
            "SELECT j.id, m.value FROM jobs j CROSS JOIN user_meta m ON m.owner=:owner AND m.key=:prefix||j.id "
            f"WHERE j.source_id=:source{limit}",
            {"prefix": _PREFIX, "owner": owner, "source": import_source(owner) if owner else None,
             "ids": json.dumps(ids)},
        )
        facts = {}
        for row in rows:
            try:
                entry = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            if isinstance(entry, dict) and isinstance(entry.get("answers"), dict):
                facts[row["id"]] = entry
    return facts


def get_job_facts(job_id: int) -> dict | None:
    return load_job_facts([job_id]).get(job_id)


def claim_fact_retry(job_id: int, key: str) -> bool:
    """Consume the single shared retry before dispatch, even if the worker crashes."""
    with connect() as con:
        return con.execute(
            "UPDATE meta SET value=json_set(value, '$.retried', 1) "
            "WHERE key=? AND json_valid(value) AND json_extract(value,'$.key')=? "
            "AND json_extract(value,'$.answers')='{}' AND json_extract(value,'$.retried') IS NULL "
            f"AND EXISTS (SELECT 1 FROM jobs WHERE id=? AND {PUBLIC_SOURCE})",
            (f"{_PREFIX}{job_id}", key, job_id),
        ).rowcount == 1


def release_fact_retry(job_id: int, key: str) -> None:
    """Undo a claim only on a confirmed denial before transport admission."""
    with connect() as con:
        con.execute(
            "UPDATE meta SET value=json_remove(value, '$.retried') "
            "WHERE key=? AND json_extract(value,'$.key')=? AND json_extract(value,'$.answers')='{}'",
            (f"{_PREFIX}{job_id}", key),
        )


def save_job_facts(job_id: int, key: str, answers: dict) -> None:
    name = f"{_PREFIX}{job_id}"
    value = json.dumps({"key": key, "answers": answers}, ensure_ascii=False)
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            f"SELECT source_id, {PUBLIC_SOURCE} AS public FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if row and row["public"]:
            con.execute(
                # Keep the once-per-vacancy bound across real source edits too.
                "INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value="
                "CASE WHEN NOT json_valid(meta.value) THEN excluded.value "
                "WHEN json_extract(meta.value,'$.retried')=1 "
                "THEN json_set(excluded.value,'$.retried',1) ELSE excluded.value END",
                (name, value),
            )
        elif row and tenancy.current() and row["source_id"] == import_source():
            con.execute(
                "INSERT INTO user_meta(owner,key,value) VALUES (?,?,?) "
                "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
                (tenancy.user_id(), name, value),
            )
        else:
            raise ValueError("Vacancy unavailable")
