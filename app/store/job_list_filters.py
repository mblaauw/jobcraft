"""List filters that run in SQL on the words a vacancy actually uses."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ..scoring import eligibility
from .connection import connect

# Words a vacancy must contain to pass a filter; a vacancy that says nothing does not.
FILTER_TERMS = {
    "vast": ("vast contract", "vaste aanstelling", "vast dienstverband", "vaste baan", "permanent contract", "permanent position"),
    "tijdelijk": ("tijdelijk", "jaarcontract", "bepaalde tijd", "detachering", "fixed-term", "fixed term", "temporary"),
    "freelance": ("freelance", "zzp", "interim", "contractor"),
}


def list_filter_clauses(filters: dict | None, preferences: dict | None = None) -> tuple[list[str], list]:
    filters = filters or {}
    clauses: list[str] = []
    params: list = []
    # Account limits admit unknown facts. Explicit list filters require an actual mention.
    bounds = eligibility.limits(preferences or {})
    if any(bounds) and not filters.get("ruimer"):
        clauses.append("(status != 'new' OR meets_limits(hours,search_text,?,?,?))")
        params.extend(bounds)
    if filters.get("hours") in eligibility.HOURS and filters["hours"] != "any":
        clauses.append("hours_overlap(hours,search_text,?,?)")
        params.extend(eligibility.HOURS[filters["hours"]])
    if filters.get("salaris") == "salaris":
        clauses.append("monthly_salary(search_text) IS NOT NULL")
    if filters.get("remote") == "remote":
        clauses.append("remote_kind(search_text) IN ('Deels thuis','Volledig thuis')")
    terms = FILTER_TERMS.get(filters.get("contract"))
    if terms:
        clauses.append("(" + " OR ".join("search_text LIKE ?" for _ in terms) + ")")
        params.extend(f"%{term}%" for term in terms)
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


def full_text_share_by_source(minimum: int = 500) -> dict[str, int]:
    """Percentage of a source's vacancies with enough text to judge them on."""
    with connect() as con:
        rows = con.execute(
            "SELECT COALESCE(source_id,'?') AS source_id, "
            "ROUND(100.0 * SUM(LENGTH(COALESCE(description,'')) >= ?) / COUNT(*)) AS share "
            "FROM jobs WHERE source_id IS NULL OR source_id NOT LIKE 'import:%' GROUP BY source_id",
            (minimum,),
        ).fetchall()
    return {row["source_id"]: int(row["share"]) for row in rows}
