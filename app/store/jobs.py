"""SQLite jobs operations."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

from .. import config, geo, source_policy, tenancy
from ..contracts import JobRow
from .accounts import get_preferences
from .connection import connect, stale_cutoff
from .job_dates import job_date as job_date
from .job_dates import normalize_posted_at as normalize_posted_at
from .job_dates import parse_job_date as parse_job_date
from .job_list_filters import FACT_JOIN, list_filter_clauses
from .sources import list_sources, list_user_sources, load_source_configs

# One key format for Python and SQL, so a whole list can be checked in one query.
TRAVEL_KEY_SQL = (
    "(? || ':' || COALESCE(j.content_hash,'') || ':' || COALESCE(j.location,'') "
    "|| ':' || CASE WHEN j.lat IS NULL THEN '' ELSE printf('%.6f',j.lat) END "
    "|| ':' || CASE WHEN j.lon IS NULL THEN '' ELSE printf('%.6f',j.lon) END)"
)


JOB_FIELDS = (
    "id", "source_id", "url", "title", "company", "location", "hours", "description",
    "posted_at", "first_seen", "last_seen", "content_hash", "lat", "lon", "search_text",
)
PUBLIC_SOURCE = "(source_id IS NULL OR source_id NOT LIKE 'import:%')"
VISIBLE_SOURCE = f"({PUBLIC_SOURCE} OR source_id=?)"


TRAVEL_FIELDS = ("content_hash", "location", "lat", "lon")


def travel_key(home_key: str, job: JobRow | dict) -> str:
    """Python twin of TRAVEL_KEY_SQL."""
    def coordinate(value: float | None) -> str:
        return "" if value is None else f"{float(value):.6f}"

    return ":".join([
        home_key, job["content_hash"] or "", job["location"] or "",
        coordinate(job["lat"]), coordinate(job["lon"]),
    ])


def _job_select(owner: str | None = None, *, check_travel: bool = False, indexed: bool = False) -> str:
    owner = owner or tenancy.user_id()
    defaults = {
        "status": "'new'",
        "vote": "0",
        "match_score": "NULL",
        "match_reason": "NULL",
        "profile_hash": "NULL",
        "rank_score": "NULL",
        "typed_signals": "NULL",
        "signals_key": "NULL",
        "signal_confidence": "NULL",
    }
    fields = ["j." + name for name in JOB_FIELDS]
    for name, default in defaults.items():
        fallback = "j." + name if owner == tenancy.LEGACY_ID else default
        fields.append(f"COALESCE(s.{name},{fallback}) AS {name}")
    travel = "s.travel_json"
    if check_travel:
        # A move, a new description or changed coordinates make the old estimate unknown.
        travel = f"CASE WHEN s.travel_key IS NOT NULL AND s.travel_key={TRAVEL_KEY_SQL} THEN s.travel_json END"
    fields.extend(["s.travel_key AS travel_key", travel + " AS travel_json"])
    if indexed:
        fields.append("f.value AS list_facts")
    return (
        "SELECT "
        + ",".join(fields)
        + " FROM jobs j LEFT JOIN job_states s ON s.job_id=j.id AND s.owner=?"
        + (FACT_JOIN if indexed else "")
    )


def _preferences() -> dict:
    preferences = get_preferences()
    if preferences is None:
        path = config.user_path(config.PROFILE_DIR / "preferences.json")
        preferences = json.loads(path.read_text()) if path.exists() else {}
    return preferences


def effective_user_sources(home: dict | None = None) -> dict[str, dict]:
    """The preview uses the proposed home for regional sources without saving it."""
    overrides = list_user_sources()
    configs = {item["id"]: item for item in load_source_configs()}
    if home is None:
        home = _preferences().get("home") or {}
    ids = set(source_policy.seed_metadata()) | set(configs) | set(overrides)
    ids.update(row["id"] for row in list_sources())
    return {
        source_id: source_policy.selection(
            configs.get(source_id, {"id": source_id}), home, overrides.get(source_id)
        )
        for source_id in ids
    }


def _disabled_user_sources(home: dict | None = None) -> list[str]:
    return [key for key, value in effective_user_sources(home).items() if not value["selected"]]


def import_source(owner: str | None = None) -> str:
    return f"import:{owner or tenancy.user_id()}"


def _travel_home_key(home: dict | None = None) -> str:
    from ..scoring.signals import _home_key

    return _home_key(home if home is not None else geo.home())


# The same vacancy on several sites counts once; the one you acted on stays visible.
_DUPLICATE = """CASE WHEN TRIM(COALESCE(company,''))='' THEN 'id:'||id
    ELSE LOWER(TRIM(title))||'|'||LOWER(TRIM(company))||'|'||
      LOWER(COALESCE(json_extract(travel_json,'$.place'),COALESCE(location,'')))||'|'||
      LOWER(TRIM(COALESCE(hours,'')))||'|'||{body} END"""
_DUP_KEY = _DUPLICATE.format(body="hex(body_id(search_text))")
_FAST_DUP_KEY = _DUPLICATE.format(body="COALESCE(json_extract(list_facts,'$.hash'),hex(body_id(search_text)))")


def _unique_jobs(clauses: list[str], *, copies: bool = False, count_copies: bool = True) -> str:
    # Today and the start preview need the representative, but never display
    # copies. Counting them would buffer a second frame over every vacancy.
    count = "COUNT(*) OVER duplicates" if copies or count_copies else "NULL"
    extra = ", json_group_array(id) OVER duplicates AS copy_ids" if copies else ""
    # Stream narrow rows into the sort. OFFSET 0 prevents SQLite from
    # flattening the subquery and evaluating the same fallback hash twice.
    return f"""SELECT * FROM (
      SELECT id, status, vote, rank_score, match_score, posted_at, first_seen, travel_json,
        ROW_NUMBER() OVER duplicates AS dup_rank, {count} AS dup_count{extra}
      FROM (
        SELECT id, status, vote, rank_score, match_score, posted_at, first_seen, travel_json,
          {_FAST_DUP_KEY} AS dup_key FROM ({_job_select(check_travel=True, indexed=True)})
        WHERE {" AND ".join(clauses)} LIMIT -1 OFFSET 0
      )
      WINDOW duplicates AS (PARTITION BY dup_key ORDER BY status='new', vote=0,
        COALESCE(rank_score,-1) DESC, id ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)
    ) WHERE dup_rank=1"""


MAX_SEARCH_WORDS = 8


# A bounded feed never proves absence. A confirmed detail closure applies only
# to the last_seen value it checked, so a later sighting revives the posting.
DISAPPEARED = """(
    EXISTS (SELECT 1 FROM sources src WHERE src.id=source_id AND src.last_status='ok'
            AND COALESCE(src.kind,'') NOT IN ('getro-html','eures-json')
            AND julianday(src.last_scan_at) > julianday(last_seen))
    OR EXISTS (SELECT 1 FROM meta WHERE key='closed:'||id AND value=last_seen)
)"""
VISIBLE_AGE = f"NOT (last_seen < ? AND status IN ('new','ignored') AND {DISAPPEARED})"


def _job_filters(
    status: str | None = None,
    query_text: str | None = None,
    source: str | None = None,
    include_stale: bool = False,
    only_unvoted: bool = False,
    list_filters: dict | None = None,
    preferences: dict | None = None,
    *, indexed: bool = False,
) -> tuple[list[str], list]:
    preferences = preferences if preferences is not None else _preferences()
    clauses = [VISIBLE_SOURCE]
    params = [import_source()]
    if status:
        clauses.append("status=?")
        params.append(status)
    if only_unvoted:
        clauses.append("COALESCE(vote, 0)=0")
    if source:
        clauses.append("source_id=?")
        params.append(source)
    # Every word must appear, in any order and also inside Dutch compounds.
    for word in (query_text or "").lower().split()[:MAX_SEARCH_WORDS]:
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clauses.append("search_text LIKE ? ESCAPE '\\'")
        params.append(f"%{escaped}%")
    disabled_sources = _disabled_user_sources(preferences.get("home") or {})
    if disabled_sources:
        # Never what someone is working on: a source that falls out of reach after a move, or
        # is switched off, must not take a running application off Sollicitaties and Vandaag.
        clauses.append(
            "(source_id IS NULL OR source_id NOT IN ("
            + ",".join("?" for _ in disabled_sources)
            + ") OR status NOT IN ('new','ignored'))"
        )
        params.extend(disabled_sources)
    if not include_stale:
        clauses.append(VISIBLE_AGE)
        params.append(stale_cutoff())
    # Run text parsers only on rows visible to this account.
    conditions, values = list_filter_clauses(list_filters, preferences, indexed=indexed)
    return clauses + conditions, params + values


def _job_order(sort: str) -> str:
    # Only internal SQL fragments, never user-supplied column names.
    if sort == "newest":
        return " ORDER BY COALESCE(posted_at, first_seen) DESC, id DESC"
    return (
        " ORDER BY COALESCE(rank_score, match_score, -1) DESC, "
        "COALESCE(posted_at, first_seen) DESC, id DESC"
    )


def list_jobs(
    limit: int | None = 200,
    status: str | None = None,
    query_text: str | None = None,
    source: str | None = None,
    sort: str = "rank",
    include_stale: bool = False,
    only_unvoted: bool = False,
) -> list:
    clauses, filters = _job_filters(status, query_text, source, include_stale, only_unvoted)
    if status and status != "new":  # start from the few states with this status (index m0009)
        clauses.append("id IN (SELECT job_id FROM job_states WHERE owner=? AND status=? AND status != 'new')")
        filters = [*filters, tenancy.user_id(), status]
    params: list = [tenancy.user_id(), *filters]
    sql = "SELECT * FROM (" + _job_select() + ")"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += _job_order(sort)
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    with connect() as con:
        return con.execute(sql, tuple(params)).fetchall()


def _too_far(reach: dict | None) -> tuple[str, list]:
    """Hide on distance by the account's own budgets, or by the ones a list was given."""
    return geo.too_far_sql(reach if reach is not None else geo.home())


def job_status_counts(
    query_text: str | None = None,
    source: str | None = None,
    include_stale: bool = False,
    list_filters: dict | None = None,
    only_unvoted: bool = False,
    reach: dict | None = None,
) -> dict[str, tuple[int, int]]:
    """Per status: (unique jobs, unique jobs known to be outside the travel range)."""
    from .catalogue import selection

    with selection(query_text, source, include_stale, list_filters) as selected:
        return selected.status_counts(reach, only_unvoted)


def list_jobs_page(
    limit: int,
    offset: int = 0,
    status: str | None = None,
    query_text: str | None = None,
    source: str | None = None,
    sort: str = "rank",
    include_stale: bool = False,
    within_travel: bool | dict = False,
    only_unvoted: bool = False,
    list_filters: dict | None = None,
) -> list:
    """One page of full rows; ordering touches no descriptions, so it stays cheap at scale."""
    from .catalogue import selection

    with selection(query_text, source, include_stale, list_filters) as selected:
        return selected.page(limit, offset, status, sort, within_travel, only_unvoted)


def cached_recommendations(ids: list[int]) -> list[sqlite3.Row]:
    """Recheck a small saved selection without changing its order or walking the catalogue."""
    if not ids:
        return []
    clauses, params = _job_filters("new", only_unvoted=True)
    far, minutes = _too_far(None)
    clauses.extend(["NOT " + far, "id IN (SELECT value FROM json_each(?))"])
    sql = "SELECT * FROM (" + _job_select(check_travel=True) + ") WHERE " + " AND ".join(clauses)
    with connect() as con:
        rows = con.execute(sql, (_travel_home_key(), tenancy.user_id(), *params, *minutes, json.dumps(ids)))
        by_id = {row["id"]: row for row in rows}
    return [by_id[i] for i in ids if isinstance(i, int) and i in by_id]


def count_catalogue(preferences: dict, preview: Callable[[JobRow], bool] | None = None) -> int:
    """Count in SQLite unless proposed choices require additional checks on the folded rows."""
    clauses, params = _job_filters(preferences=preferences, indexed=True)
    ids = "SELECT id FROM (" + _unique_jobs(clauses, count_copies=False) + ") WHERE status='new' AND COALESCE(vote,0)=0"
    owner = tenancy.user_id()
    home = preferences.get("home") or {}
    key = _travel_home_key(home)
    with connect() as con:
        if preview is None:
            return con.execute("SELECT COUNT(*) FROM (" + ids + ")", (key, owner, *params)).fetchone()[0]
        # Only unlocated or changed vacancies need the original text to estimate travel.
        fields = "title,search_text,company,hours,content_hash,location,typed_signals,signals_key"
        if home.get("lat") or home.get("lon"):
            fields += ",lat,lon,travel_json,travel_key,CASE WHEN travel_json IS NULL THEN description END AS description"
        sql = f"SELECT {fields} FROM ({_job_select(check_travel=True)}) WHERE id IN ({ids})"
        rows = con.execute(sql, (key, owner, key, owner, *params))
        return sum(1 for job in rows if preview(job))


def jobs_missing_travel(home_key: str, limit: int | None = None, *, after: int | None = None) -> list:
    """Jobs whose stored travel estimate belongs to another home or vacancy version.

    A page wants the highest ranks. A worker uses an ID cursor over bounded batches."""
    by_id = after is not None
    with connect() as con:
        return con.execute(
            "SELECT j.id,j.location,j.lat,j.lon,j.description,j.title,j.content_hash FROM jobs j "
            "LEFT JOIN job_states s ON s.job_id=j.id AND s.owner=? "
            f"WHERE {VISIBLE_SOURCE.replace('source_id', 'j.source_id')} "
            f"AND (s.travel_key IS NULL OR s.travel_key <> {TRAVEL_KEY_SQL})"
            + (" AND j.id > ? ORDER BY j.id" if by_id else " ORDER BY COALESCE(s.rank_score,-1) DESC, j.id DESC")
            + (" LIMIT ?" if limit else ""),
            (tenancy.user_id(), import_source(), home_key, *([after] if by_id else []), *([limit] if limit else [])),
        ).fetchall()


def catalogue_stamp() -> str:
    """Changes whenever a vacancy arrives or changes where or what it is; cheap to ask."""
    with connect() as con:
        row = con.execute("SELECT value FROM meta WHERE key='catalogue_version'").fetchone()
    return row["value"] if row else "0"


def get_job(job_id: int, *, for_matching: bool = False) -> sqlite3.Row | None:
    clauses, values = ([VISIBLE_SOURCE], [import_source()])
    if for_matching:
        # Keep the same source, ownership and expiry rules as discovery. A
        # deliberately opened wider search can still include a pay mismatch.
        clauses, values = _job_filters(list_filters={"ruimer": True})
    with connect() as con:
        return con.execute(
            "SELECT * FROM ("
            + _job_select()
            + ") WHERE id=? AND " + " AND ".join(clauses),
            (tenancy.user_id(), job_id, *values),
        ).fetchone()


# Include all fields used to check the assessment keys without loading long vacancy bodies.
ASSESSMENT_COLUMNS = (
    "id,rank_score,match_score,profile_hash,typed_signals,signals_key,"
    "content_hash,title,company,location,hours,source_id,url,lat,lon"
)


def list_scored_jobs(owner: str | None = None) -> list:
    """Owner-scoped rows for offline quality checks, not for request handlers."""
    owner = owner or tenancy.user_id()
    with connect() as con:
        sql = (f"SELECT {ASSESSMENT_COLUMNS} FROM ({_job_select(owner)}) "
               f"WHERE match_score IS NOT NULL AND {VISIBLE_SOURCE}")
        return con.execute(sql, (owner, import_source(owner))).fetchall()


def count_jobs() -> dict:
    with connect() as con:
        row = con.execute(
            "SELECT COUNT(*) AS total, SUM(status='new') AS fresh, SUM(match_score IS NOT NULL) AS matched,"
            " SUM(typed_signals IS NOT NULL) AS signaled FROM (" + _job_select() + ") "
            f"WHERE {VISIBLE_SOURCE}",
            (tenancy.user_id(), import_source()),
        ).fetchone()
    total = row["total"]
    matched = row["matched"] or 0
    return {"total": total, "new": row["fresh"] or 0, "matched": matched,
            "signaled": row["signaled"] or 0, "unmatched": total - matched}


def has_jobs() -> bool:
    """Whether there is anything at all, without counting it."""
    with connect() as con:
        return bool(con.execute(
            f"SELECT EXISTS(SELECT 1 FROM jobs WHERE {VISIBLE_SOURCE})",
            (import_source(),),
        ).fetchone()[0])


def count_jobs_by_source() -> dict[str, int]:
    with connect() as con:
        rows = con.execute(
            "SELECT COALESCE(source_id, '?') AS source_id, COUNT(*) AS n FROM jobs "
            f"WHERE {PUBLIC_SOURCE} GROUP BY source_id"
        ).fetchall()
    return {row["source_id"]: row["n"] for row in rows}
