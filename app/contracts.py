"""Shared row interface for persisted SQLite jobs and synthetic mapping inputs."""

import sqlite3
from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict

type JobRow = sqlite3.Row | Mapping[str, Any]


class ClaimedTask(TypedDict):
    """Minimum row handed to a queue handler, after the atomic claim."""
    id: int
    owner: str | None
    kind: str
    payload_json: str
    dedupe_key: str | None
    attempts: int
    status: str


class RankDetail(TypedDict):
    rule: float
    fit: float | None
    llm: float | None
    taste: float | None
    notes: list[str]


class CvPoint(TypedDict):
    id: str
    text: str
    source: str


class ProfileRole(TypedDict):
    """Editable work history with stable local IDs and provenance for each point."""

    id: str
    title: str
    organisation: str
    place: str
    period: str
    points: list[CvPoint]


class CvEducation(TypedDict):
    id: str
    title: str
    school: str
    period: str


class CvData(TypedDict):
    summary: str
    roles: list[ProfileRole]
    education: list[CvEducation]
    skills: list[str]
    languages: list[str]
    extras: list[str]
    interests: list[str]
    updated_at: NotRequired[str]
