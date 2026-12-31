"""Mijn cv: the person's CV as structured parts, and the profile text made from it.

The CV is stored per account as JSON. Every point remembers where it came from (the
imported CV, the person, an answer to the coach, a coach rewrite they accepted).
Saving writes the CV sections of the profile text, so matching, CVs and letters keep
reading the profile exactly as before; the other profile sections stay untouched.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import unicodedata
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import cv_text, profile, store
from .contracts import CvData, CvPoint, ProfileRole
from .util import now_iso
from .workspace_edits import editing

KEY = "cv_data"
PREVIOUS_KEY = "cv_previous"
SECTIONS = ("Over mij", "Werkervaring", "Opleiding", "Vaardigheden", "Talen", "Aanvullend", "Interesses")
LISTS: dict[Literal["skills", "languages", "extras", "interests"], str] = {
    "skills": "Vaardigheden", "languages": "Talen", "extras": "Aanvullend", "interests": "Interesses",
}
_KEYS = {"Over mij": "summary", "Werkervaring": "roles", "Opleiding": "education", **{label: key for key, label in LISTS.items()}}
# Every line end splitlines() knows becomes a plain one, as the profile stores it. Never a space:
# a label such as "Adres:" must stay at the start of its line, or the privacy rules no longer see it.
_ODD_BREAKS = re.compile("\r\n?|[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
_BULLET = re.compile(r"^\s*(?:•\s*|[-*](?:\s+|$))")  # one list marker; "-5 graden" and "**vet**" are text, not markers


def _plain(text: str) -> str:
    return _ODD_BREAKS.sub("\n", unicodedata.normalize("NFC", text))
SOURCES = {"cv": "Uit je cv", "eigen": "Door jou", "antwoord": "Jouw antwoord", "coach": "Herschreven"}


class ReadRole(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    organisation: str = ""
    place: str = ""
    period: str = ""
    points: list[str] = Field(default_factory=list)


class ReadEducation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    school: str = ""
    period: str = ""


class ReadCv(BaseModel):
    """What the AI returns when it reads a CV; ids and sources are added afterwards."""

    model_config = ConfigDict(extra="forbid")
    summary: str = ""
    roles: list[ReadRole] = Field(default_factory=list)
    education: list[ReadEducation] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    extras: list[str] = Field(default_factory=list)
    interests: list[str] = Field(default_factory=list)


def new_id(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(3)}"


def _clean(items) -> list[str]:
    return [str(item).strip() for item in items or [] if str(item).strip()]


def _heading_field(value: object) -> str:
    """The parts of a role heading each have to fit on one Markdown line."""
    return " ".join(str(value or "").split())


def from_read(read: dict, source: str = "cv") -> CvData:
    """The AI's reading, with an id on everything and a source on every point."""
    return {
        "summary": str(read.get("summary") or "").strip(),
        "roles": [
            {
                "id": new_id("r"),
                "title": _heading_field(role.get("title")),
                "organisation": _heading_field(role.get("organisation")),
                "place": _heading_field(role.get("place")),
                "period": _heading_field(role.get("period")),
                "points": [{"id": new_id("p"), "text": text, "source": source} for text in _clean(role.get("points"))],
            }
            for role in read.get("roles") or []
            if str(role.get("title") or "").strip()
        ],
        "education": [
            {
                "id": new_id("e"),
                "title": str(item.get("title") or "").strip(),
                "school": str(item.get("school") or "").strip(),
                "period": str(item.get("period") or "").strip(),
            }
            for item in read.get("education") or []
            if str(item.get("title") or "").strip()
        ],
        "skills": _clean(read.get("skills")),
        "languages": _clean(read.get("languages")),
        "extras": _clean(read.get("extras")),
        "interests": _clean(read.get("interests")),
    }


def _stored() -> CvData | None:
    try:
        data: CvData | None = json.loads(store.meta_get(KEY) or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _profile_sections() -> dict[str, str]:
    text = profile.read_profile()
    public = profile.read_document_excerpt(len(text) * 2 + 100)
    return {item["heading"]: item["text"] for item in profile.split_sections(public)
            if item["heading"] in SECTIONS}


def profile_digest() -> str:
    return digest(_profile_sections())


def _plain_roles(text: str, stored: list[ProfileRole] | None = None) -> list[ProfileRole]:
    """Free text from a replacement or restore. Never infer employers or dates.

    A job whose heading is unchanged keeps its stored parts: a line the privacy rules
    hide further down changes the visible text without the person editing anything."""
    known: dict[str, list[ProfileRole]] = {}
    for item in stored or ():  # compared as the profile stores text; two jobs can share a heading
        known.setdefault(_plain(f"### {role_line(item)}"), []).append(item)
    first = re.search(r"^### ", text, re.M)
    loose, headed = (text[:first.start()], text[first.start():]) if first else (text, "")
    if "\n\n" in loose.strip():
        blocks = loose.split("\n\n")
    else:  # shortcut: a CV pasted without blank lines; only a line that starts with a year opens a job
        blocks = re.split(r"\n(?=(?:19|20)\d{2}\b)", loose)
    blocks += re.split(r"\n+(?=### )", headed) if headed else []
    roles: list[ProfileRole] = []
    for block in blocks:
        items = [line.strip() for line in block.splitlines() if line.strip()]
        if not items:
            continue
        uid = hashlib.sha256(f"{len(roles)}:{block}".encode()).hexdigest()[:10]
        role = known[items[0]].pop(0) if known.get(items[0]) else None
        kept = {_plain(point["text"]): point for point in role["points"]} if role else {}
        points: list[CvPoint] = [kept.get(line) or {"id": f"p{uid}{i}", "text": line, "source": "eigen"}
                  for i, line in enumerate(_BULLET.sub("", item) for item in items[1:])]
        roles.append({**role, "points": points} if role else
                     {"id": "r" + uid, "title": items[0].removeprefix("### "),
                      "organisation": "", "place": "", "period": "", "points": points})
    return roles


class Snapshot(dict):
    """Keep the original section text in memory only, even when the caller edits in place."""

    def __init__(self, data: CvData):
        super().__init__(data)
        self.original = sections(data)


class StaleEdit(ValueError):
    """Another edit changed the same section after this form was opened."""


def load() -> Snapshot | None:
    """Markdown wins when another editor or restore changed a CV section."""
    stored = _stored()
    if stored is None:
        return None
    data = Snapshot(stored)
    current = _profile_sections()
    before = json.loads(store.meta_get(PREVIOUS_KEY) or "null")
    was = sections(before) if before else {}
    for heading, prior in data.original.items():
        text = current.get(heading, "")
        if text == prior:
            continue
        if text == was.get(heading):
            data[_KEYS[heading]] = before[_KEYS[heading]]  # an earlier version put back: its parts as they were
        elif heading == "Werkervaring":
            data["roles"] = _plain_roles(text, data.get("roles") or [])
        elif heading == "Over mij":
            data["summary"] = text
        elif heading == "Opleiding":
            data["education"] = [{"id": f"e{i}", "title": line, "school": "", "period": ""}
                                 for i, line in enumerate(lines(text))]
        else:
            data[_KEYS[heading]] = lines(text)
    data.original = sections(data)
    return data


def digest(data: Mapping[str, object] | None) -> str:
    content = {key: value for key, value in (data or {}).items() if key != "updated_at"}
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def role_line(role: ProfileRole) -> str:
    where = ", ".join(part for part in (role.get("organisation"), role.get("place")) if part)
    head = " — ".join(part for part in (role.get("period"), role.get("title")) if part)
    return f"{head} | {where}" if where else head


def sections(data: CvData | Snapshot) -> dict[str, str]:
    """The profile text for each CV section, in the markdown the rest of the app reads."""
    work = "\n\n".join(
        f"### {role_line(role)}\n" + "\n".join(f"- {point['text']}" for point in role["points"])
        for role in data.get("roles") or []
    )
    education = "\n".join(
        "- " + " — ".join(part for part in (item["title"], ", ".join(p for p in (item.get("school"), item.get("period")) if p)) if part)
        for item in data.get("education") or []
    )
    texts = {"Over mij": data.get("summary") or "", "Werkervaring": work, "Opleiding": education}
    for key, heading in LISTS.items():
        texts[heading] = "\n".join(f"- {item}" for item in data.get(key) or [])
    # The profile stores composed accents and plain line ends; compare and write the same, or every load differs.
    return {heading: _plain(texts[heading]).strip() for heading in SECTIONS}


def _last_id(data: Mapping) -> str:
    return (data.get("roles") or [{}])[-1].get("id", "")


def _tail_mid_job() -> bool:
    """Hidden text that continues the last visible job would end up under another one."""
    work = next((item for item in profile.split_sections(profile.read_profile())
                 if item["heading"] == "Werkervaring" and not item.get("private")), None)
    tail = profile.partition_body(work["text"])[1].strip() if work else ""
    return bool(tail) and not tail.startswith("### ")


@editing()
def save(data: CvData | Snapshot, note: str, *, replacing: bool = False) -> None:
    """Store the CV and write its sections into the profile text as a new version."""
    editing = "updated_at" in data and not replacing
    previous = load()
    updates = sections(data)
    saved: dict[str, object] = dict(data)
    if previous and editing:
        current = sections(previous)
        before = data.original if isinstance(data, Snapshot) else current
        updates = {key: value for key, value in updates.items() if value != before[key]}
        if any(current[key] not in (before[key], value) for key, value in updates.items()):
            raise StaleEdit
        if "Werkervaring" in updates and _last_id(data) != _last_id(previous) and _tail_mid_job():
            raise StaleEdit("Onder je werkervaring staat tekst die Jobcraft verborgen houdt. Hier een functie toevoegen, "
                            "verplaatsen of verwijderen kan daardoor niet: pas eerst die tekst aan bij Notities.")
        saved = {**previous, **{key: saved[key] for heading, key in _KEYS.items() if heading in updates}}
        # Jobs below a hidden line are not on screen: their parts stay stored for when the line is reworded.
        # A job whose heading is gone from the profile was deleted there and goes here too.
        seen = {role["id"] for role in previous.get("roles") or []}
        lines = {line.strip() for line in _plain(profile.read_profile()).splitlines()}
        stored = _stored()
        visible = data["roles"] if "Werkervaring" in updates else previous["roles"]
        saved["roles"] = [*visible, *(r for r in (stored["roles"] if stored else [])
                                     if r["id"] not in seen and _plain(f"### {role_line(r)}").strip() in lines)]
    saved["updated_at"] = now_iso()
    if previous and digest(previous) != digest(saved):
        store.meta_set(PREVIOUS_KEY, json.dumps(previous, ensure_ascii=False))
    if updates:
        profile.merge_sections(updates, note=note)
    store.meta_set(KEY, json.dumps(saved, ensure_ascii=False))


def find_role(data: CvData | Snapshot, role_id: str) -> ProfileRole | None:
    return next((role for role in data.get("roles") or [] if role["id"] == role_id), None)


def find_point(data: CvData | Snapshot, point_id: str) -> tuple[ProfileRole, CvPoint] | None:
    for role in data.get("roles") or []:
        for point in role["points"]:
            if point["id"] == point_id:
                return role, point
    return None


def points_from_lines(old: list[CvPoint], text: str) -> list[CvPoint]:
    """Edited lines keep their source when unchanged; new or changed lines are the person's own."""
    known = {point["text"]: point for point in old}
    result = []
    for line in text.replace("\r\n", "\n").split("\n"):
        line = _BULLET.sub("", line).strip()
        if not line:
            continue
        kept = known.get(line)
        result.append(kept if kept else {"id": new_id("p"), "text": line, "source": "eigen"})
    return result


def lines(text: str) -> list[str]:
    return [item for item in (_BULLET.sub("", line).strip() for line in text.replace("\r\n", "\n").split("\n")) if item]


def without_contact(data: CvData | Snapshot) -> CvData:
    """The CV without phone numbers, e-mail or LinkedIn in its text; those belong in Jouw gegevens."""
    clean: CvData = json.loads(json.dumps(data))
    clean["summary"] = cv_text.strip_contact(clean.get("summary") or "")
    for role in clean.get("roles") or []:
        for point in role["points"]:
            point["text"] = cv_text.strip_contact(point["text"])
        role["points"] = [point for point in role["points"] if point["text"]]
    for key in LISTS:
        clean[key] = [text for text in (cv_text.strip_contact(item) for item in clean.get(key) or []) if text]
    return clean
