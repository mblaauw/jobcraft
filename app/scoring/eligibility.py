"""Known conflicts with the user's hours and monthly pay. Missing facts stay eligible."""

from __future__ import annotations

from functools import lru_cache

from ..contracts import JobRow
from . import wishes

HOURS = {"any": (None, None), "tot24": (1, 24), "24-32": (24, 32), "32-40": (32, 40)}


@lru_cache(maxsize=256)
def _explicit_hours(hours: str):
    return wishes.hours_range(hours)


def offered_hours(hours: str | None, text: str) -> tuple[float, float] | None:
    """A source's explicit range takes priority over incidental hours in the description."""
    explicit = str(hours or "").strip()
    if explicit and explicit[-1].isdigit():
        explicit += " uur"
    offered = (_explicit_hours(explicit) if len(explicit) <= 80 else wishes.hours_range(explicit))
    return offered or wishes.hours_range(text or "")


def overlapping_hours(hours: str | None, text: str, low: float | None, high: float | None) -> bool | None:
    offered = offered_hours(hours, text)
    if not offered:
        return None
    return (high is None or offered[0] <= high) and (low is None or offered[1] >= low)


def limits(preferences: dict) -> tuple[float | None, float | None, int | None]:
    bounds = preferences.get("hard_filters") or {}
    return bounds.get("hours_min"), bounds.get("hours_max"), (preferences.get("wishes") or {}).get("salary_min")


def reasons(hours: str | None, text: str, low: float | None, high: float | None, minimum: int | None, *, normalized: bool = False) -> list[str]:
    problems = []
    if (low or high) and overlapping_hours(hours, text, low, high) is False:
        problems.append("uren buiten je voorkeur")
    if minimum:
        pay = wishes.monthly_salary(text or "", normalized=normalized)
        if pay is not None and pay < minimum:
            problems.append("salaris onder je minimum")
    return problems


def conflicts(job: JobRow, preferences: dict) -> list[str]:
    bounds = limits(preferences)
    if not any(bounds):
        return []
    keys = job.keys()
    text = job["search_text"] if "search_text" in keys else None
    if not text:
        text = " ".join(str(job[key] or "") for key in ("title", "description") if key in keys).lower()
    return reasons(job["hours"] if "hours" in keys else None, text, *bounds)
