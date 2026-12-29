"""The two AI jobs behind Mijn cv: reading a CV into parts, and the coach that reads along.

Both run in the background. Contact details are removed before anything is sent, and
the coach may only suggest what the person's own sources support.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3

from pydantic import BaseModel, ConfigDict, Field

from . import (
    application_plan,
    cv_model,
    cv_text,
    document_content,
    profile,
    runtime,
    store,
    tasks,
    tenancy,
)
from .ai_budget import budget_reached
from .runtime import get_manager
from .util import now_iso
from .workspace_edits import editing

log = logging.getLogger("jobcraft")

STATUS_KEY = "cv_status"
TEXT_KEY = "cv_import_text"  # the text to read waits here, not in the task queue
DRAFT_KEY = "cv_draft"
COACH_KEY = "cv_coach"
MAX_NOTES = 12
START_SOURCE = "start"  # a CV confirmed in the quick start needs no second approval
KINDS = ("vraag", "klopt_niet", "sterker", "niet_claimen")


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str
    kind: str
    text: str
    suggestion: str = ""


class CoachNotes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notes: list[Note] = Field(default_factory=list)


# ------------------------------------------------------------------ status


def status() -> dict:
    try:
        data = json.loads(store.meta_get(STATUS_KEY) or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    if data.get("state") == "running" and not tasks.waiting(
        f"cv_{data.get('kind')}", tenancy.user_id(), "cv:"
    ):
        data = {"state": "error", "kind": data.get("kind"), "error": "De taak is onderbroken. Probeer het opnieuw."}
    if data.get("state") == "error" and data.get("kind") == "import":
        waiting = pending_import()
        data["retry"] = bool(waiting)
        data["attempt"] = waiting.get("attempt", "")
    return data


def pending_import() -> dict:
    try:
        waiting = json.loads(store.meta_get(TEXT_KEY) or "{}")
    except ValueError:
        return {}
    return waiting if isinstance(waiting, dict) and waiting.get("text") else {}


def text_waiting() -> bool:
    return bool(pending_import())


def _set_status(state: str, kind: str, **extra) -> None:
    store.meta_set(STATUS_KEY, json.dumps({"state": state, "kind": kind, "updated_at": now_iso(), **extra}))


@editing()
def request(kind: str, text: str = "", source: str = "", contact: dict | None = None,
            *, after_import: int | None = None) -> str:
    """Serialize submissions for the shared CV slot, including the import-to-coach handoff."""
    if getattr(runtime.manager, "client", None) is None:
        return "De AI-dienst is nu niet beschikbaar. Probeer het later opnieuw."
    if budget_reached():
        return "Je daglimiet voor AI is bereikt. Morgen kan het weer."
    owner = tenancy.user_id()
    pending = {STATUS_KEY: json.dumps({"state": "running", "kind": kind, "updated_at": now_iso()})}
    if kind == "import":
        base = cv_model.profile_digest()
        waiting = ({"text": text, "source": source, "contact": contact, "base": base}
                   if text else pending_import())
        if not waiting or (waiting.get("base") and waiting["base"] != base):
            return "Je cv is intussen gewijzigd. Lees het opnieuw in."
        pending[TEXT_KEY] = json.dumps({**waiting, "attempt": secrets.token_hex(16)}, ensure_ascii=False)
    with store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        busy = con.execute(
            "SELECT 1 FROM tasks WHERE owner=? AND kind IN ('cv_import','cv_coach') "
            "AND status IN ('queued','running') AND id IS NOT ?", (owner, after_import),
        ).fetchone()
        if busy:
            return "Er loopt nog een cv-taak. Wacht tot die klaar is en probeer het opnieuw."
        tasks.enqueue_in(con, f"cv_{kind}", owner=owner, dedupe_key=f"cv:{owner}:{kind}", follow=False)
        con.executemany(
            "INSERT INTO user_meta(owner,key,value) VALUES(?,?,?) "
            "ON CONFLICT(owner,key) DO UPDATE SET value=excluded.value",
            ((owner, key, value) for key, value in pending.items()),
        )
    return ""


# ------------------------------------------------------------------ reading a CV


def source_text(choice: str, pasted: str = "", raw: bytes = b"", filename: str = "", *, contact: dict | None = None) -> str:
    """The text to read, without name and contact details. Raises ValueError with a message."""
    if choice == "profiel":
        # The answers people gave to help matching were promised to stay out of CVs.
        text = profile.read_document_excerpt(20000)
    elif choice == "bestand":
        text = cv_text.extract_text(raw, filename)
    else:
        text = pasted
    text = profile.public_excerpt(text, cv_text.MAX_CHARS, fill=True)
    found = cv_text.contact_of(text) if choice not in ("profiel", "controle") else {}
    if contact is not None and choice != "profiel":
        contact.update(found)
    text = cv_text.redact(text, [tenancy.display_name(), found.get("name", "")])
    if len(text.strip()) < 80:
        raise ValueError("Hier staat te weinig tekst in om een cv uit te halen.")
    return text


def read(mgr, text: str) -> dict:
    return application_plan.call_json(
        mgr,
        "## Tekst\n" + text + "\n\nZet dit om naar het cv-formaat. Geef JSON met: summary (de profieltekst bovenaan, "
        "letterlijk), roles (elk {title, organisation, place, period, points}; period zoals 'jun 2024 – heden'; "
        "points zijn de losse punten, letterlijk), education (elk {title, school, period}), skills, languages "
        "(zoals 'Engels — vloeiend'), extras (rijbewijs, certificaten, systemen), interests.",
        agent="cv_reader",
        model=cv_model.ReadCv,
        ref="cv-import",
    )


def draft() -> dict | None:
    try:
        data = json.loads(store.meta_get(DRAFT_KEY) or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def discard_draft() -> None:
    store.meta_set(DRAFT_KEY, "null")


# ------------------------------------------------------------------ the coach


def _compact(data: dict) -> str:
    """The CV with its ids, so every note can point at the exact part it is about."""
    out = [f"[summary] {data.get('summary') or '(leeg)'}"]
    for role in data.get("roles") or []:
        out.append(f"[{role['id']}] {cv_model.role_line(role)}")
        out.extend(f"  [{point['id']}] {point['text']}" for point in role["points"])
    for item in data.get("education") or []:
        out.append(f"[{item['id']}] Opleiding: {item['title']}, {item.get('school', '')}, {item.get('period', '')}")
    for key, heading in cv_model.LISTS.items():
        out.append(f"[{key}] {heading}: " + "; ".join(data.get(key) or []))
    return cv_text.strip_contact("\n".join(out))


def _other_sources() -> str:
    """What else the person told us, to find what contradicts or is missing."""
    rest = [
        f"## {item['heading']}\n{item['text']}"
        # Not the interview answers: what someone said to help matching is not for employers,
        # and a coach note built on it would carry it into the CV.
        for item in profile.split_sections(
            profile.public_excerpt(profile.read_profile(), 12000, skip=(profile.ANSWERS_HEADING,))
        )
        if item["heading"] and item["heading"] not in cv_model.SECTIONS and item["text"]
    ]
    answers = [f"- {story['question']}: {story['answer']}" for story in application_plan.stories()]
    return cv_text.strip_contact("\n\n".join(rest + (["## Eerdere antwoorden\n" + "\n".join(answers)] if answers else [])))


def _targets(data: dict) -> set[str]:
    ids = {"summary", *cv_model.LISTS}
    for role in data.get("roles") or []:
        ids.add(role["id"])
        ids.update(point["id"] for point in role["points"])
    ids.update(item["id"] for item in data.get("education") or [])
    return ids


def coach(mgr, data: dict) -> list[dict]:
    other = _other_sources()
    result = application_plan.call_json(
        mgr,
        f"## Cv (met id's)\n{_compact(data)}\n\n## Wat we verder over deze persoon weten\n{other or '(niets)'}\n\n"
        "Geef JSON met notes: hoogstens 12, de belangrijkste eerst. Elk {target, kind, text, suggestion}. "
        "target is precies één id uit het cv. kind is vraag, klopt_niet, sterker of niet_claimen.",
        agent="cv_coach",
        model=CoachNotes,
        ref="cv-coach",
    )
    targets = _targets(data)
    # Without the ids: a random id like "p3f40e2" must not make "40" a known number.
    sources = re.sub(r"\[[a-z]+[0-9a-f]*\] ?", "", _compact(data)) + "\n" + other
    notes = []
    for note in result["notes"]:
        if note["kind"] not in KINDS or note["target"] not in targets or not note["text"].strip():
            continue
        if note["kind"] == "sterker":
            found = cv_model.find_point(data, note["target"])
            if not found or not note["suggestion"].strip():
                continue
            if document_content.unsupported_facts([note["suggestion"]], sources):
                continue  # a rewrite may not add numbers or names nobody gave us
        notes.append({**note, "id": cv_model.new_id("n"), "state": "open"})
    return notes[:MAX_NOTES]


def notes() -> dict:
    try:
        data = json.loads(store.meta_get(COACH_KEY) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def open_count() -> int:
    """The coach's notes still waiting for an answer, for the navigation on every page."""
    try:
        return sum(1 for note in notes().get("notes", []) if note.get("state") == "open")
    except (AttributeError, sqlite3.OperationalError):
        return 0


def save_notes(found: list[dict], digest: str) -> None:
    store.meta_set(COACH_KEY, json.dumps({"notes": found, "digest": digest, "created_at": now_iso()}, ensure_ascii=False))


# ------------------------------------------------------------------ background tasks


def _scoped(task, work) -> dict | tasks.Failed:
    tenancy.require_owner(task)
    try:
        outcome = work()
        if isinstance(outcome, tasks.Failed):
            return outcome
    except Exception:
        log.exception("cv %s failed", task["kind"])
        kind = task["kind"].removeprefix("cv_")
        action = "Je cv inlezen" if kind == "import" else "Je cv laten nakijken"
        _set_status("error", kind, error=f"{action} is mislukt. Probeer het opnieuw.")
        return tasks.Failed("De cv-taak is mislukt.")
    return {}


def _stale_import() -> tasks.Failed:
    message = "Je cv is intussen gewijzigd. Controleer de tekst opnieuw."
    _set_status("error", "import", error=message)
    return tasks.Failed(message)


@tasks.handler("cv_import")
def _task_import(task):
    def work():
        waiting = json.loads(store.meta_get(TEXT_KEY) or "{}")
        if not waiting.get("text"):
            raise RuntimeError("nothing to read")
        if waiting.get("base") and waiting["base"] != cv_model.profile_digest():
            return _stale_import()
        read_back = read(get_manager(), waiting["text"])
        data = cv_model.from_read(read_back)
        with editing():
            if waiting.get("base") and waiting["base"] != cv_model.profile_digest():
                return _stale_import()
            if waiting.get("source") == START_SOURCE and cv_model.load() is None:
                # Already checked in the quick start ("Klopt dit?"): straight into Mijn cv.
                cv_model.save(data, note="cv uit de snelle start")
                store.meta_set(TEXT_KEY, "{}")
                _set_status("done", "import")
                request("coach", after_import=task["id"])
                return
            store.meta_set(DRAFT_KEY, json.dumps({"data": data, "contact": waiting.get("contact"), "base": waiting.get("base"), "source": waiting.get("source", ""), "created_at": now_iso()}, ensure_ascii=False))
            store.meta_set(TEXT_KEY, "{}")
            _set_status("done", "import")

    return _scoped(task, work)


@tasks.handler("cv_coach")
def _task_coach(task):
    def work():
        data = cv_model.load()
        if not data:
            raise RuntimeError("no cv")
        save_notes(coach(get_manager(), data), cv_model.digest(data))
        _set_status("done", "coach")

    return _scoped(task, work)


def view(data: dict | None) -> dict:
    """The coach's open notes, placed next to what they are about."""
    found = notes()
    open_notes = [note for note in found.get("notes", []) if note.get("state") == "open"]
    by_place: dict[str, list[dict]] = {}
    for note in open_notes:
        place = note["target"]
        hit = cv_model.find_point(data or {}, place)
        if hit:
            place = hit[0]["id"]
            note = {**note, "point": hit[1]["text"]}
        elif place.startswith("e"):
            place = "education"
        by_place.setdefault(place, []).append(note)
    return {
        "by_place": by_place,
        "open": len(open_notes),
        "ran": bool(found),
        "stale": bool(found) and bool(data) and found.get("digest") != cv_model.digest(data),
    }
