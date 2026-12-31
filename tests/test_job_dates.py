"""Publication dates of vacancies."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app import store


def test_day_first_dates_are_read_and_a_future_publication_date_counts_as_missing():
    assert store.parse_job_date("31-12-2025") == datetime(2025, 12, 31, tzinfo=UTC)
    assert store.parse_job_date("31/12/2025") == store.parse_job_date("31.12.2025") == datetime(2025, 12, 31, tzinfo=UTC)
    assert store.normalize_posted_at("2025-12-31") == "2025-12-31T00:00:00Z"
    assert store.normalize_posted_at("geen datum") is None
    # An end date or a wrong year in the publication field would keep a vacancy on top for ever.
    assert store.normalize_posted_at("2999-01-01") is None
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    assert store.normalize_posted_at(tomorrow) is not None  # time zones may put "today" a little ahead
    seen = "2026-11-02T08:00:00+00:00"
    assert store.job_date({"posted_at": "2999-01-01T00:00:00Z", "first_seen": seen}) == datetime.fromisoformat(seen)
    assert store.parse_job_date("2999-01-01") is not None  # an end date may lie far ahead
