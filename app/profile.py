"""Profile files: seeding, reading/writing, history and consolidation prompts."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from . import config, profile_drafts, store, tenancy
from .preference_models import (  # noqa: F401
    HardFilters,
    HomeBase,
    Keywords,
    PreferenceItem,
    Preferences,
    Track,
    Wishes,
    _neutral_preferences,
    _validate_preferences,
    public_preferences,
)
from .profile_sections import (
    ANSWERS_HEADING,
    is_conversation,
    is_hidden_heading,
    join_sections,
    partition_body,
    public_excerpt,
    section_body,
    split_sections,
)
from .util import now_iso, now_local, parse_json_object
from .workspace_edits import editing
from .workspace_paths import ensure_directory

PROFILE_FILE = config.PROFILE_DIR / "profile.md"
PREFERENCES_FILE = config.PROFILE_DIR / "preferences.json"
ANSWER_LOG_FILE = config.PROFILE_DIR / "answer-log.md"
INTERVIEW_PLAN_FILE = config.PROFILE_DIR / "interview-plan.md"
HISTORY_DIR = config.PROFILE_DIR / "history"
DRAFTS_DIR = config.PROFILE_DIR / "drafts"

HIDDEN_HEADINGS = ("Open vragen", "Privé")
CONSOLIDATION_COST_NOTE = "~$0.005–0.018 · 20–90 s"

INTERVIEW_PLAN_DEFAULT = """# Interview plan

Topic clusters to cover over time. The interviewer updates coverage by asking;
this file is a human-readable map, not a script.

- [ ] Dagelijkse werkzaamheden die energie geven
- [ ] Werkzaamheden en omstandigheden die energie kosten
- [ ] Uren, ritme en voorspelbaarheid
- [ ] Binnen/buiten, lawaai, sociale intensiteit
- [ ] Autonomie versus begeleiding
- [ ] Fysieke belasting
- [ ] Reistijd, fiets/OV, bedrijfsauto
- [ ] Inkomen en zekerheid
- [ ] Leren, groei en ontwikkelpad
- [ ] Persoonlijke grenzen en afknappers
- [ ] Betekenis, teamcultuur en leiderschap
"""


def ensure_dirs() -> None:
    ensure_directory(config.user_path(HISTORY_DIR))
    ensure_directory(config.user_path(DRAFTS_DIR))


def seeker(user: dict) -> bool:
    """Whether an account looks for work: the original workspace and every plain user do;
    an administrator only when a profile exists. Scoped to that account, so it also works
    before the request runs as them (the redirect after sign-in)."""
    role = dict(user).get("role", "")  # a sqlite row or a plain dict
    if user["id"] == tenancy.LEGACY_ID or role != "admin":
        return True
    try:
        with tenancy.scope({"id": user["id"], "username": user["username"], "role": role}):
            return profile_exists()
    except Exception:
        return False


def needs_start() -> bool:
    return tenancy.user_id() != tenancy.LEGACY_ID and not profile_exists()


def profile_exists() -> bool:
    return store.profile_updated() is not None or config.user_path(PROFILE_FILE).exists()


def read_profile() -> str:
    stored = store.get_profile()
    if stored is not None:
        return stored
    path = config.user_path(PROFILE_FILE)
    return path.read_text() if path.exists() else ""


def read_answer_log() -> str:
    rows = store.list_answers()
    if rows:
        return "\n".join(
            f"## {row['created_at']}\n**Vraag:** {row['question']}\n\n"
            f"**Antwoord:** {row['answer']}\n"
            for row in rows
        )
    path = config.user_path(ANSWER_LOG_FILE)
    return path.read_text() if path.exists() else ""


def read_preferences() -> dict:
    data = store.get_preferences()
    if data is None:
        path = config.user_path(PREFERENCES_FILE)
        data = json.loads(path.read_text()) if path.exists() else {}
        if not data:
            data = {"home": {"unlimited": True, "bike_minutes": 0, "transit_minutes": 0}}
    return _validate_preferences(data).model_dump()


def seed_available() -> bool:
    return all(config.seed_file(name).exists() for name in config.seed_files().values())


def read_seed(key: str) -> str:
    name = config.seed_files().get(key)
    if not name:
        return ""
    path = config.seed_file(name)
    if not path.exists():
        return ""
    if path.suffix.lower() == ".docx":
        return ""  # binary seed, used only by document generation
    return path.read_text(errors="replace")


def seed_status() -> dict:
    missing = [
        name for name in config.seed_files().values() if not config.seed_file(name).exists()
    ]
    return {"dir": str(config.seed_dir()), "missing": missing, "ready": not missing}


@editing()
def write_profile(markdown: str, note: str) -> Path:
    """Archive the previous version, then write the new canon."""
    ensure_dirs()
    path = config.user_path(PROFILE_FILE)
    previous = read_profile()
    archive = None
    if previous:
        digest = hashlib.sha256(previous.encode()).hexdigest()[:10]
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        archive = config.user_path(HISTORY_DIR) / f"{stamp}-{digest}-{uuid4().hex}.md"
        with archive.open("x") as output:
            output.write(previous)
    text = markdown.rstrip() + "\n"
    try:
        store.set_profile(text, archive=archive.relative_to(config.profile_dir().parent).as_posix() if archive else "", note=note)
    except Exception:
        if archive:
            archive.unlink(missing_ok=True)
        raise
    # SQLite is authoritative. A failed local export cannot undo a committed edit.
    temp = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temp.write_text(text)
        temp.replace(path)
    except OSError:
        logging.getLogger(__name__).warning("Profiel opgeslagen, lokale kopie niet bijgewerkt.")
        temp.unlink(missing_ok=True)
    return path


@editing()
def merge_sections(updates: dict[str, str], note: str = "snelle start") -> None:
    """Replace or add named profile sections, leaving every other section as it is."""
    sections = split_sections(read_profile())
    for heading, text in updates.items():
        text = section_body(text)
        private = is_hidden_heading(heading)
        existing = next((item for item in sections if item["heading"] == heading and item["private"] == private
                         and (not item["conversation"] or is_conversation(heading))), None)
        if existing:
            # Generated updates replace only the public portion of a mixed section.
            hidden = "" if private else partition_body(existing["text"], skip=(ANSWERS_HEADING.casefold(),))[1]
            existing["text"] = "\n\n".join(filter(None, (text, hidden)))
        else:
            at = len(sections)
            if not private:
                # A trailing level-one private block also covers level-two headings.
                while at and (sections[at - 1].get("private") or sections[at - 1].get("conversation")):
                    at -= 1
            sections.insert(at, {"heading": heading, "text": text, "private": private})
    write_profile(join_sections(sections), note=note)


@editing()
def add_private(text: str, note: str = "snelle start") -> None:
    """Add to the private section; `merge_sections` alone would replace what is already there."""
    own = next((item["text"] for item in split_sections(read_profile()) if item["heading"] == "Privé"), "")
    merge_sections({"Privé": "\n\n".join(filter(None, (own, text)))}, note=note)


@editing()
def append_answer(question: str, answer: str) -> None:
    """Deterministically record one interview exchange in the answer log."""
    ensure_dirs()
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
    question = " ".join(question.split())
    answer = " ".join(answer.split())
    with config.user_path(ANSWER_LOG_FILE).open("a") as handle:
        handle.write(f"\n## {stamp}\n**Vraag:** {question}\n\n**Antwoord:** {answer}\n")
    store.append_answer(question, answer)


def read_public_excerpt(max_chars: int = 6000) -> str:
    return public_excerpt(read_profile(), max_chars)


def read_document_excerpt(max_chars: int = 12000) -> str:
    """For CVs and letters: what someone told us to help matching is not for employers."""
    return public_excerpt(read_profile(), max_chars, skip=(ANSWERS_HEADING,), fill=True)


def answer_log_size() -> int:
    path = config.user_path(ANSWER_LOG_FILE)
    return path.stat().st_size if path.exists() else 0


def new_answer_log() -> str:
    """Only the answer-log text added since the last accepted consolidation."""
    if not config.user_path(ANSWER_LOG_FILE).exists():
        return ""
    size = answer_log_size()
    offset = int(store.meta_get("answer_log_offset", "0") or 0)
    if offset <= 0 or offset > size:
        return config.user_path(ANSWER_LOG_FILE).read_text()
    with config.user_path(ANSWER_LOG_FILE).open("rb") as handle:
        handle.seek(offset)
        return handle.read().decode("utf-8", "replace")


@editing()
def write_preferences(data: dict) -> dict:
    ensure_dirs()
    model = _validate_preferences(data)
    config.user_path(PREFERENCES_FILE).write_text(
        json.dumps(model.model_dump(), indent=2, ensure_ascii=False) + "\n"
    )
    store.set_preferences(model.model_dump())
    return model.model_dump()


def build_consolidation_prompt(full: bool = False) -> str:
    template = (config.PROMPTS_DIR / "consolidation.md").read_text()
    incremental_ready = profile_exists() and store.meta_get("answer_log_offset") is not None
    if full or not incremental_ready:
        mode = "volledige bootstrap"
        answers = public_excerpt(read_answer_log(), 100000) or "(geen antwoorden)"
        dossier = public_excerpt(read_seed("dossier"), 100000) or "(ontbreekt)"
        sketch = public_excerpt(read_seed("profile_sketch"), 100000) or "(ontbreekt)"
        strategy = public_excerpt(read_seed("strategy"), 100000) or "(ontbreekt)"
    else:
        mode = "incrementele update"
        answers = (
            public_excerpt(new_answer_log(), 100000)
            or "(geen nieuwe antwoorden sinds de laatste consolidatie)"
        )
        note = "(al geïncorporeerd in het bestaande profiel; niet opnieuw toevoegen)"
        dossier = sketch = strategy = note
    return (
        template.replace("{{MODE}}", mode)
        .replace("{{PROFILE_MD}}", read_public_excerpt(100000) or "(nog geen profiel)")
        .replace("{{ANSWER_LOG}}", answers)
        .replace("{{DOSSIER}}", dossier)
        .replace("{{PROFILE_SKETCH}}", sketch)
        .replace("{{STRATEGY}}", strategy)
        + "\n## Existing public matching preferences\n"
        + json.dumps(public_preferences(read_preferences()), ensure_ascii=False)
    )


@editing()
def save_draft(
    profile_md: str, preferences: dict, meta: dict | None = None, *, source: dict | None = None,
) -> Path:
    """Persist a consolidation proposal; nothing becomes canon until accepted."""
    ensure_dirs()
    if source is None:
        source = profile_drafts.source()
    elif not profile_drafts.current(source):
        raise profile_drafts.StaleDraft
    stamp = now_local().strftime("%Y%m%dT%H%M%S")
    path = config.user_path(DRAFTS_DIR) / f"consolidation-{stamp}-{uuid4().hex}.json"
    existing = read_preferences()
    preferences = {
        **preferences,
        "home": existing["home"],
        "notes": existing["notes"],
        "wishes": existing["wishes"],
    }
    # The prompt shows only some of these. A wish the reply leaves out stays as the person set it.
    preferences["hard_filters"] = {
        **existing["hard_filters"],
        **(preferences.get("hard_filters") or {}),
        "location": existing["hard_filters"]["location"],
    }
    for kind in ("likes", "dislikes"):
        evidence = {item["tag"]: item.get("evidence", "") for item in existing[kind]}
        preferences[kind] = [
            {**item, **({"evidence": evidence[item["tag"]]} if item["tag"] in evidence else {})}
            for item in preferences.get(kind, [])
        ]
    sections = split_sections(profile_md)
    for local in split_sections(read_profile()):
        if local["private"] and not is_hidden_heading(local["heading"]):
            local = {"heading": "Privé", "text": f"### {local['heading']}\n{local['text']}"}
        elif not local["private"]:
            _, private = partition_body(local["text"], conversation=local["conversation"])
            if not private:
                continue
            local = {"heading": "Privé", "text": private}
        matching_section = next(
            (section for section in sections if section["heading"] == local["heading"]), None
        )
        if matching_section is None:
            sections.append(local)
        elif local["text"] and local["text"] not in matching_section["text"]:
            matching_section["text"] += "\n\n" + local["text"]
    profile_md = "\n\n".join(
        (f"## {section['heading']}\n" if section["heading"] else "") + section["text"]
        for section in sections
    )
    payload = {
        **(meta or {}),
        "source": source,
        "status": "pending",
        "created_at": now_iso(),
        "profile_md": profile_md.rstrip() + "\n",
        "preferences": _validate_preferences(preferences).model_dump(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    store.meta_set("consolidation_draft", path.relative_to(config.profile_dir().parent).as_posix())
    return path


@editing()
def pending_draft() -> tuple[Path, dict] | None:
    return profile_drafts.pending(config.user_path(DRAFTS_DIR))


@editing()
def update_draft(draft_key: str, profile_md: str, preferences: dict) -> dict:
    path, data = profile_drafts.checked(draft_key)
    if not isinstance(preferences, dict):
        raise ValueError("Gebruik een JSON-object voor de voorkeuren.")
    data["revision"] = uuid4().hex
    data["profile_md"] = profile_md.rstrip() + "\n"
    data["preferences"] = _validate_preferences(preferences).model_dump()
    data["edited_at"] = now_iso()
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    return data


@editing()
def accept_draft(draft_key: str) -> dict:
    path, data = profile_drafts.checked(draft_key)
    _validate_preferences(data["preferences"])
    write_profile(data["profile_md"], note="consolidation accepted")
    write_preferences(data["preferences"])
    store.meta_set("answer_log_offset", str(data["source"]["through"]))
    data.update(status="accepted", accepted_at=now_iso())
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    store.meta_set("bootstrap_status", "done")
    store.meta_set("profile_bootstrapped_at", now_iso())
    store.meta_set("consolidation_draft", "")
    return data


@editing()
def discard_draft(draft_key: str) -> None:
    path, data = profile_drafts.checked(draft_key, discard=True)
    data.update(status="discarded", discarded_at=now_iso())
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    store.meta_set("consolidation_draft", "")
    store.meta_set("bootstrap_status", "idle")


def parse_consolidation(text: str) -> dict:
    data = parse_json_object(text)
    if "profile_md" not in data or "preferences" not in data:
        raise ValueError("JSON is missing profile_md or preferences")
    _validate_preferences(data["preferences"])
    return data
