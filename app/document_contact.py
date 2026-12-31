"""Name and contact details for the top of a document. These never enter a prompt."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from contextlib import suppress
from urllib.parse import urlsplit
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError

from . import cv_templates, cv_text, docs, profile, store, tenancy
from .workspace_edits import editing
from .workspace_paths import document_file

CONTACT_CHANGED = "Je gegevens zijn intussen gewijzigd. Controleer ze en kies 'Gegevens opslaan' om je invoer te gebruiken."
SETTING = "cv_contact"
SUGGESTED = "cv_contact_suggested"  # only prefill the contact editor
FIELDS = ("name", "email", "phone", "place", "linkedin")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?:\+|00)?\d(?:[\s().-]*\d){8,13}")
_LINKEDIN = re.compile(r"(?:https?://)?(?:www\.)?linkedin\.com/\S+", re.I)


def _from_cv() -> dict:
    """What we can read from the header of someone's own Word CV."""
    try:
        identity = docs.cv_identity()
    except (OSError, ValueError, KeyError):
        return {}
    found = {"name": (identity.get("name") or [""])[0]}
    lines = " | ".join(identity.get("contact") or [])
    for key, pattern in (("email", _EMAIL), ("linkedin", _LINKEDIN), ("phone", _PHONE)):
        match = pattern.search(lines)
        if match:
            found[key] = match.group(0).strip()
    return found


def suggest(found: dict) -> None:
    """Remember how a CV says to reach someone. It never replaces what the person saved."""
    clean = {key: " ".join(str(found.get(key) or "").split())[:160] for key in FIELDS if found.get(key)}
    if clean:
        store.meta_set(SUGGESTED, json.dumps(clean, ensure_ascii=False))


def _suggested() -> dict:
    with suppress(ValueError):
        saved = json.loads(store.meta_get(SUGGESTED) or "{}")
        if saved:
            return saved
    # Older accounts pasted their CV into the profile before suggestions were kept.
    return cv_text.contact_of(profile.read_document_excerpt()) if profile.profile_exists() else {}


def adopt(found: dict) -> None:
    """Save what was found, keeping every field the person already filled in."""
    current = for_document()
    merged = {key: current[key] or str(found.get(key) or "") for key in FIELDS}
    save(merged)


def load() -> dict:
    saved = {}
    with suppress(ValueError):
        saved = json.loads(store.meta_get(SETTING) or "{}")
    suggested, from_word = _suggested(), _from_cv()
    known = {**suggested, **{key: value for key, value in from_word.items() if value}}
    home = profile.read_preferences().get("home", {}).get("label", "")
    # A username often ends up as "name"; the first one that is a full name wins.
    names = [str(item or "") for item in (saved.get("name"), from_word.get("name"), suggested.get("name"))]
    name = next((item for item in names if len(item.split()) >= 2), next((item for item in names if item), ""))
    contact = {
        "name": name or tenancy.display_name(),
        "email": saved.get("email", known.get("email") or ""),
        "phone": saved.get("phone", known.get("phone", "")),
        "place": saved.get("place", "" if home == "Nog niet ingesteld" else home),
        "linkedin": saved.get("linkedin", known.get("linkedin", "")),
    }
    link = str(contact["linkedin"] or "")
    if _LINKEDIN.fullmatch(link) and "://" not in link:
        contact["linkedin"] = f"https://{link}"
    return {key: str(contact.get(key) or "") for key in FIELDS}


def validation_errors(values: dict[str, str]) -> dict[str, str]:
    """Validate the contact editor before saving a plan or regenerating documents."""
    errors = {}
    email = values.get("email", "").strip()
    local, _, domain = email.rpartition("@")
    try:
        labels = domain.encode("idna").decode("ascii").split(".")
    except UnicodeError:
        labels = []
    if email and not (
        re.fullmatch(r"[\w!#$%&'*+/=?^_`{|}~-]+(?:\.[\w!#$%&'*+/=?^_`{|}~-]+)*", local)
        and len(labels) >= 2
        and all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label) for label in labels)
    ):
        errors["email"] = "Vul een geldig e-mailadres in, bijvoorbeeld naam@voorbeeld.nl."
    link = values.get("linkedin", "").strip()
    if link:
        try:
            parts = urlsplit(link)
            valid = parts.scheme in {"http", "https"} and parts.hostname and parts.username is None
            valid = valid and parts.port != 0 and not re.search(r"[\s\\]", link)
        except ValueError:
            valid = False
        if not valid:
            errors["linkedin"] = "Vul een volledige link in die begint met https:// of http://."
    for key in FIELDS:
        if len(values.get(key, "").strip()) > 160:
            errors[key] = "Gebruik maximaal 160 tekens."
    return errors


def save(values: dict[str, str]) -> None:
    clean = {key: " ".join(str(values.get(key) or "").split())[:160] for key in FIELDS}
    store.meta_set(SETTING, json.dumps(clean, ensure_ascii=False))


def for_document() -> dict:
    """Only fields explicitly saved for publication. Suggestions belong to the editor."""
    with suppress(ValueError):
        values = json.loads(store.meta_get(SETTING) or "{}")
        if isinstance(values, dict):
            return {key: str(values.get(key) or "") for key in FIELDS}
    return dict.fromkeys(FIELDS, "")


@editing()
def check_submission(form: Mapping) -> str:
    """Only complete, reviewed first-use details can travel with a write request."""
    if not any(field in form for field in FIELDS):
        return ""
    carried = {field: str(form.get(field) or "") for field in FIELDS}
    if validation_errors(carried):
        return "Controleer je contactgegevens."
    saved = for_document()
    if "contact_key" in form and form["contact_key"] != key(saved):
        return CONTACT_CHANGED
    if carried != saved and (missing(carried) or not missing(saved) or "review_contact" in form):
        return "Kies eerst 'Gegevens opslaan' om je wijzigingen te bevestigen."
    if not missing(carried) and missing(saved):
        save(carried)
    return ""


def confirmed() -> bool:
    return bool(store.meta_get(SETTING))


def from_cv_unconfirmed(contact: dict) -> bool:
    """Shown with a request to check: details taken from the CV that nobody saved yet."""
    return not confirmed() and any(contact.get(key) for key in ("email", "phone")) and not missing(contact)


def missing(contact: dict) -> bool:
    """An employer must be able to reach someone, and needs a real name to call them by."""
    return not (contact.get("email") or contact.get("phone")) or len(contact.get("name", "").split()) < 2


def key(contact: dict) -> str:
    """Which details a document carries, to notice when they have changed since."""
    raw = json.dumps({field: contact.get(field, "") for field in FIELDS}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def export_check(document) -> dict:
    """Preview the selected immutable version, never substitute today's address."""
    path = document_file(document["docx_path"], "docx")
    lines, margins = [], []
    if path is not None:
        try:
            doc = Document(str(path))
            margins = cv_templates.margin_text(doc)
            for paragraph in docs._all_paragraphs(doc):
                if paragraph.text.strip():
                    lines.append(paragraph.text.strip()[:260])
                if len(lines) == 4:
                    break
        except (OSError, ValueError, BadZipFile, PackageNotFoundError, KeyError):
            pass
    meta = {}
    with suppress(ValueError):
        meta = json.loads(document["meta_json"] or "{}")
    contact = for_document()
    return {
        "lines": lines,
        "margins": margins,
        "stale": bool(margins) or meta.get("contact_key") != key(contact),
        "blank": missing(contact),
        "warnings": bool((meta.get("review") or {}).get("warnings") or (meta.get("review") or {}).get("unsupported")),
    }
