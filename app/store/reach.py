"""Counts for the reach slider: how many vacancies each stop would show."""

from __future__ import annotations

from .catalogue import selection


def reach_counts(
    reaches: list[dict],
    status: str | None = None,
    query_text: str | None = None,
    source: str | None = None,
    include_stale: bool = False,
    list_filters: dict | None = None,
) -> list[int]:
    """Unique vacancies not too far, for each reach; one pass over the list's own filters."""
    with selection(query_text, source, include_stale, list_filters) as selected:
        return selected.reach_counts(reaches, status)
