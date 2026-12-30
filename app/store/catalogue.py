"""One private, consistent selection for the list, totals and travel controls."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

from .. import geo, tenancy
from ..contracts import JobRow
from .connection import connect
from .jobs import (
    _DUP_KEY,
    _job_filters,
    _job_order,
    _job_select,
    _travel_home_key,
    _unique_jobs,
)

# Only narrow sort keys, dates and travel estimates go through the window.
# Keep SQLite's spill-to-disk option on larger catalogues.
MEMORY_SORT_LIMIT = 30_000


@contextmanager
def _snapshot(con: sqlite3.Connection) -> Iterator[None]:
    # Changing temp_store drops existing TEMP objects. Respect both a caller's
    # explicit setting and any objects already on this request's connection.
    memory = (
        con.execute("PRAGMA temp_store").fetchone()[0] == 0
        and not con.execute("SELECT 1 FROM sqlite_temp_master LIMIT 1").fetchone()
        and con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] <= MEMORY_SORT_LIMIT
    )
    if memory:
        con.execute("PRAGMA temp_store=MEMORY")
    try:
        con.execute("BEGIN")
        yield
    finally:
        con.rollback()  # Read-only snapshot. Also removes the temporary shortlist.
        if memory:
            con.execute("PRAGMA temp_store=DEFAULT")


@contextmanager
def selection(
    query_text: str | None = None, source: str | None = None, include_stale: bool = False,
    list_filters: dict | None = None, *, reuse: bool = False, count_copies: bool = True,
) -> Iterator[Selection]:
    """Reuse a narrow temporary table only for pages that query the selection several times."""
    options = dict(list_filters or {})
    seen_after = options.pop("seen_after", None)
    clauses, values = _job_filters(None, query_text, source, include_stale, False, options, indexed=True)
    sql = _unique_jobs(clauses, copies=reuse, count_copies=count_copies)
    params = [_travel_home_key(), tenancy.user_id(), *values]
    # Only the representative counts towards "new since", just as with votes.
    if seen_after:
        sql += " AND first_seen > ?"
        params.append(seen_after)
    with connect() as con, _snapshot(con):
        if reuse:
            # The slider asks about many travel budgets. Parse the estimate once
            # per selected vacancy for the counts, visible page and each stop.
            fields = ", ".join(
                f"json_extract(travel_json,'$.{key}') AS trip_{key}"
                for key in ("transit_min", "car_min", "fiets_min", "ebike_min", "auto", "remote")
            )
            con.execute(f"CREATE TEMP TABLE shortlist AS SELECT id,status,vote,rank_score,match_score,"
                        f"posted_at,first_seen,dup_count,copy_ids,{fields} FROM ({sql})", params)
            sql, params = "SELECT * FROM shortlist", []
        yield Selection(con, sql, params, reuse)


@dataclass
class Selection:
    con: sqlite3.Connection
    sql: str
    params: list
    copies: bool

    def _distance(self, reach):
        return geo.too_far_sql(reach if reach is not None else geo.home(), projected=self.copies)

    def status_counts(self, reach: dict | None = None, only_unvoted: bool = False) -> dict[str, tuple[int, int]]:
        far, minutes = self._distance(reach)
        sql = f"SELECT status, COUNT(*), COALESCE(SUM({far}),0) FROM ({self.sql})"
        if only_unvoted:
            sql += " WHERE COALESCE(vote,0)=0"
        rows = self.con.execute(sql + " GROUP BY status", (*minutes, *self.params))
        return {key: (count, distant) for key, count, distant in rows}

    def reach_counts(self, reaches: list[dict], status: str | None = None) -> list[int]:
        if not reaches:
            return []
        sums, params = [], []
        for reach in reaches:
            far, minutes = self._distance(reach)
            sums.append(f"COALESCE(SUM(NOT {far}),0)")
            params.extend(minutes)
        sql = f"SELECT {', '.join(sums)} FROM ({self.sql})"
        params.extend(self.params)
        if status:
            sql += " WHERE status=?"
            params.append(status)
        return list(self.con.execute(sql, params).fetchone())

    def page(
        self, limit: int, offset: int = 0, status: str | None = None, sort: str = "rank",
        within_travel: bool | dict = False, only_unvoted: bool = False,
    ) -> list[dict]:
        clauses, params = [], list(self.params)
        if status:
            clauses.append("status=?")
            params.append(status)
        if only_unvoted:
            clauses.append("COALESCE(vote,0)=0")
        if within_travel:
            far, minutes = self._distance(within_travel if isinstance(within_travel, dict) else None)
            clauses.append("NOT " + far)
            params.extend(minutes)
        fields = "id, dup_count, copy_ids" if self.copies else "id, dup_count"
        sql = f"SELECT {fields} FROM ({self.sql})"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += _job_order(sort) + " LIMIT ? OFFSET ?"
        picked = self.con.execute(sql, (*params, limit, offset)).fetchall()
        return self._cards(picked)

    def new_matches(self, limit: int, since: str | None) -> tuple[list[dict], int]:
        """One pass over the unvoted, reachable representatives for both figures."""
        if not since:
            return self.page(limit, status="new", within_travel=True, only_unvoted=True), 0
        far, minutes = self._distance(None)
        fields = "id, dup_count, copy_ids" if self.copies else "id, dup_count"
        sql = f"""SELECT {fields}, SUM(first_seen > ?) OVER () AS fresh
            FROM ({self.sql}) WHERE status='new' AND COALESCE(vote,0)=0 AND NOT {far}
            {_job_order("rank")} LIMIT ?"""
        picked = self.con.execute(sql, (since, *self.params, *minutes, limit)).fetchall()
        return self._cards(picked), int(picked[0]["fresh"] or 0) if picked else 0

    def _cards(self, picked):
        if not picked:
            return []
        # Read bodies only for visible cards. The filtered ids and their copies
        # belong to this same read transaction, even if a scan finishes meanwhile.
        ids = [row["id"] for row in picked]
        by_id = self._rows(ids, "*")
        copies = {
            row["id"]: [i for i in json.loads(row["copy_ids"]) if i != row["id"]]
            for row in picked if self.copies and row["dup_count"] > 1
        }
        urls = self._rows([i for group in copies.values() for i in group], "id,url,source_id")
        result = []
        for row in picked:
            item = dict(by_id[row["id"]], dup_count=row["dup_count"])
            if self.copies:
                item["alternatives"] = _links(urls[i] for i in copies.get(row["id"], ()))
            result.append(item)
        return result

    def _rows(self, ids, fields):
        if not ids:
            return {}
        sql = f"SELECT {fields} FROM ({_job_select()}) WHERE id IN (SELECT value FROM json_each(?))"
        rows = self.con.execute(sql, (tenancy.user_id(), json.dumps(ids)))
        return {row["id"]: row for row in rows}


def web_link(url: str | None, source_id: str | None = None) -> dict | None:
    """Only show web addresses that name a real destination, never a pasted-text placeholder."""
    if not url or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
        return None
    if source_id and source_id.startswith("import:"):
        owner = hashlib.sha256(source_id.removeprefix("import:").encode()).hexdigest()[:12]
        url = url.removesuffix(f"#jobcraft-{owner}")
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return None
        if parts.hostname == "import.jobcraft.invalid" or parts.port == 0:
            return None
    except ValueError:
        return None
    return {"url": url, "host": parts.hostname}


def _links(rows):
    return [link for row in rows if (link := web_link(row["url"], row["source_id"]))]


def alternate_postings(job: JobRow) -> list[dict]:
    """The same identity and account visibility as the default list, even on a direct visit."""
    if not (job["company"] or "").strip():
        return []
    clauses, params = _job_filters()
    # Restrict the expensive text comparison to matching titles and employers.
    clauses[:0] = ["LOWER(TRIM(title))=LOWER(TRIM(?))", "LOWER(TRIM(company))=LOWER(TRIM(?))"]
    sql = f"""WITH candidates AS MATERIALIZED (
        SELECT id,url,source_id,{_DUP_KEY} AS duplicate FROM ({_job_select(check_travel=True)})
        WHERE {" AND ".join(clauses)})
        SELECT url,source_id FROM candidates WHERE id<>? AND duplicate=(SELECT duplicate FROM candidates WHERE id=?)
        ORDER BY id"""
    with connect() as con:
        rows = con.execute(sql, (
            _travel_home_key(), tenancy.user_id(), job["title"], job["company"], *params, job["id"], job["id"],
        ))
        return _links(rows)
