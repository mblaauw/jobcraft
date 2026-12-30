"""Small shared helpers used across the app."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Europe/Amsterdam")


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def now_local() -> datetime:
    return datetime.now(LOCAL_TZ)


def parse_json_object(text: str) -> dict:
    """Extract the first JSON object from a model reply, tolerating fences."""
    cleaned = text or ""
    start = cleaned.find("{")
    if start == -1:
        raise ValueError("no JSON object in model reply")
    # From the first brace to where that object ends: a remark or a fence after it does not matter.
    data, _end = json.JSONDecoder().raw_decode(cleaned, start)
    if not isinstance(data, dict):
        raise ValueError("model reply is not a JSON object")
    return data
