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
                "INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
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


def delete_job_facts(job_ids: list[int]) -> None:
    ids = json.dumps(job_ids)
    with connect() as con:
        con.execute(
            "DELETE FROM meta WHERE key IN (SELECT ?||id FROM jobs "
            f"WHERE id IN (SELECT value FROM json_each(?)) AND {PUBLIC_SOURCE})",
            (_PREFIX, ids),
        )
        if tenancy.current():
            con.execute(
                "DELETE FROM user_meta WHERE owner=? AND key IN (SELECT ?||id FROM jobs "
                "WHERE id IN (SELECT value FROM json_each(?)) AND source_id=?)",
                (tenancy.user_id(), _PREFIX, ids, import_source()),
            )
