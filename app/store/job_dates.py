"""Vacancy date parsing; feeds use ISO and RFC formats, some Dutch boards day-month-year."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

from ..contracts import JobRow


def parse_job_date(raw: str | None) -> datetime | None:
    if not raw or not str(raw).strip():
        return None
    try:
        text = str(raw).strip()
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            for form in ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
                try:
                    parsed = datetime.strptime(text, form)
                    break
                except ValueError:
                    continue
            else:
                parsed = parsedate_to_datetime(text)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        return None


def normalize_posted_at(raw: str | None) -> str | None:
    """Store one comparable ISO-8601 UTC form; absent or invalid becomes NULL."""
    parsed = _published(raw)
    return parsed.isoformat().replace("+00:00", "Z") if parsed else None


def _published(raw: str | None) -> datetime | None:
    """A publication date in the future is a feed's mistake (an end date, a wrong year); it would sort first for ever."""
    parsed = parse_job_date(raw)
    return parsed if parsed and parsed <= datetime.now(UTC) + timedelta(days=2) else None


def job_date(job: JobRow | dict) -> datetime:
    """Publication date, otherwise discovery date; feeds may use ISO or RFC dates."""
    for parsed in (_published(job["posted_at"]), parse_job_date(job["first_seen"])):
        if parsed:
            return parsed
    return datetime.min.replace(tzinfo=UTC)
