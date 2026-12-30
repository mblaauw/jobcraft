"""List filters that run in SQL on the words a vacancy actually uses."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta

from .. import tenancy
from ..scoring import eligibility, wishes
from .connection import connect

# Words a vacancy must contain to pass a filter; a vacancy that says nothing does not.
FILTER_TERMS = {
    "vast": ("vast contract", "vaste aanstelling", "vast dienstverband", "vaste baan", "permanent contract", "permanent position"),
    "tijdelijk": ("tijdelijk", "jaarcontract", "bepaalde tijd", "detachering", "fixed-term", "fixed term", "temporary"),
    "freelance": ("freelance", "zzp", "interim", "contractor"),
}


# Only public rows. Imports are always evaluated from the visible row itself.
# Increment the version if a parser, the normalization or a term set changes.
_PREFIX = "list:v1:"
FACT_JOIN = (
    f" LEFT JOIN meta f ON f.key='{_PREFIX}'||j.id "
    "AND (j.source_id IS NULL OR j.source_id NOT LIKE 'import:%')"
)


def save_list_facts(con: sqlite3.Connection, job_id: int, hours: str | None, text: str, length: int) -> None:
    """Save only fast comparisons, never the description or account preferences."""
    low, high = eligibility.offered_hours(hours, text) or (None, None)
    pay = wishes.monthly_salary(text, normalized=True)
    facts = {
        "hash": hashlib.sha256(text.encode()).hexdigest().upper(),
        "low": low, "high": high, "pay": pay, "length": length,
        "salary": pay is not None or wishes.monthly_salary(text, normalized=True, include_starting=True) is not None,
        "remote": wishes.remote_kind(text) in ("Deels thuis", "Volledig thuis"),
        **{kind: any(term in text for term in words) for kind, words in FILTER_TERMS.items()},
    }
    con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                (f"{_PREFIX}{job_id}", json.dumps(facts, separators=(",", ":"))))


def backfill_list_facts() -> int:
    """Worker startup. Short transactions allow simultaneous scans and edits between batches."""
    last = total = 0
    with connect() as con:
        con.execute(
            "DELETE FROM meta WHERE key GLOB 'list:v*:*' AND "
            "(key NOT GLOB ? OR NOT EXISTS (SELECT 1 FROM jobs WHERE id=CAST(substr(meta.key,?) AS INTEGER)"
            " AND (source_id IS NULL OR source_id NOT LIKE 'import:%')))",
            (_PREFIX + "*", len(_PREFIX) + 1),
        )
    while True:
        with connect() as con:
            con.execute("BEGIN IMMEDIATE")
            rows = con.execute(
                "SELECT j.id, j.hours, j.search_text, length(coalesce(j.description,'')) FROM jobs j"
                + FACT_JOIN + " WHERE j.id>? AND (j.source_id IS NULL OR j.source_id NOT LIKE 'import:%') "
                "AND f.key IS NULL ORDER BY j.id LIMIT 100", (last,),
            ).fetchall()
            if not rows:
                # Final snapshot includes changes that arrived between batches.
                _write_overview(con, _overview(con, 500))
                return total
            for last, hours, text, length in rows:
                save_list_facts(con, last, hours, text or "", length)
            total += len(rows)


def list_filter_clauses(
    filters: dict | None, preferences: dict | None = None, *, indexed: bool = False,
) -> tuple[list[str], list]:
    filters = filters or {}
    clauses: list[str] = []
    params: list = []

    def _choose(raw, fast, values=()):
        if not indexed:
            return raw
        params.extend(values)
        return f"CASE WHEN list_facts IS NULL THEN {raw} ELSE {fast} END"

    # Account limits admit unknown facts. Explicit list filters require an actual mention.
    bounds = eligibility.limits(preferences or {})
    if any(bounds) and not filters.get("ruimer"):
        params.extend(bounds)
        checks, values = [], []
        for field, op, bound in zip(("high", "low", "pay"), (">=", "<=", ">="), bounds, strict=True):
            if bound:
                checks.append(f"COALESCE(json_extract(list_facts,'$.{field}') {op} ?,1)")
                values.append(bound)
        allowed = _choose("meets_limits(hours,search_text,?,?,?)", " AND ".join(checks), values)
        clauses.append(f"(status != 'new' OR {allowed})")
    if filters.get("hours") in eligibility.HOURS and filters["hours"] != "any":
        hours = eligibility.HOURS[filters["hours"]]
        params.extend(hours)
        clauses.append(_choose("hours_overlap(hours,search_text,?,?)",
                              "json_extract(list_facts,'$.high')>=? AND json_extract(list_facts,'$.low')<=?", hours))
    if filters.get("salaris") == "salaris":
        clauses.append(_choose("monthly_salary(search_text) IS NOT NULL", "json_extract(list_facts,'$.salary')"))
    if filters.get("remote") == "remote":
        clauses.append(_choose("remote_kind(search_text) IN ('Deels thuis','Volledig thuis')",
                              "json_extract(list_facts,'$.remote')"))
    contract = filters.get("contract")
    terms = FILTER_TERMS.get(contract or "")
    if terms:
        params.extend(f"%{term}%" for term in terms)
        raw = "(" + " OR ".join("search_text LIKE ?" for _ in terms) + ")"
        clauses.append(_choose(raw, f"json_extract(list_facts,'$.{contract}')"))
    if filters.get("auto"):
        # The travel estimate already read the text, negations ("geen bedrijfsauto") included.
        clauses.append("json_extract(travel_json,'$.auto') = 1")
    days = filters.get("days")
    if days:
        cutoff = (datetime.now(UTC) - timedelta(days=int(days))).isoformat()
        clauses.append("COALESCE(posted_at, first_seen) >= ?")
        params.append(cutoff)
    seen_after = filters.get("seen_after")
    if seen_after:
        clauses.append("first_seen > ?")
        params.append(seen_after)
    return clauses, params


_OVERVIEW = "source_full_text:v1"


def _overview(con, minimum):
    # Compute lengths before grouping. Otherwise SQLite copies every full
    # description into a temporary sort, even on a hit in the facts cache.
    rows = con.execute(
        "WITH lengths AS MATERIALIZED (SELECT COALESCE(j.source_id,'?') AS source, "
        "COALESCE(json_extract(f.value,'$.length'),LENGTH(j.description),0) AS size "
        "FROM jobs j" + FACT_JOIN + " WHERE j.source_id IS NULL OR j.source_id NOT LIKE 'import:%') "
        "SELECT source, COUNT(*), SUM(size >= ?) FROM lengths GROUP BY source", (minimum,),
    )
    return {source: [count, full] for source, count, full in rows}


def _write_overview(con, data):
    con.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (_OVERVIEW, json.dumps(data)))


def update_overview(con: sqlite3.Connection, job: dict, existing: sqlite3.Row | None = None) -> None:
    """Keep the worker's public source totals atomic with imports from feeds."""
    def _contribution(row):
        return row["source_id"] or "?", int(len(row["description"] or "") >= 500)

    new = _contribution(job)
    old = _contribution(existing) if existing else None
    if old == new:
        return
    row = con.execute("SELECT value FROM meta WHERE key=?", (_OVERVIEW,)).fetchone()
    if not row:
        return  # the worker hasn't finished the initial pass yet
    data = json.loads(row[0])
    if old:
        values = data[old[0]]
        values[0] -= 1
        values[1] -= old[1]
        if not values[0]:
            del data[old[0]]
    values = data.setdefault(new[0], [0, 0])
    values[0] += 1
    values[1] += new[1]
    _write_overview(con, data)


def _source_stats(con, minimum):
    row = con.execute("SELECT value FROM meta WHERE key=?", (_OVERVIEW,)).fetchone()
    stats = json.loads(row[0]) if row and minimum == 500 else _overview(con, minimum)
    return ({source: n for source, (n, _) in stats.items()},
            {source: (200 * full + n) // (2 * n) for source, (n, full) in stats.items()})


def source_overview() -> tuple[dict[str, int], dict[str, int], int]:
    """The list of sources stays public. Only the local total includes one's own imports."""
    with connect() as con:
        con.execute("BEGIN")
        counts, share = _source_stats(con, 500)
        imported = con.execute("SELECT COUNT(*) FROM jobs WHERE source_id=?", (f"import:{tenancy.user_id()}",)).fetchone()[0]
    return counts, share, sum(counts.values()) + imported


def full_text_share_by_source(minimum: int = 500) -> dict[str, int]:
    with connect() as con:
        return _source_stats(con, minimum)[1]
