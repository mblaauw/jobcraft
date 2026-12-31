"""Mijn cv: edit the CV part by part, read one in, and act on the coach's notes."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse

from .. import application_plan, cv_ai, cv_model, cv_text, cv_uploads, document_contact
from ..auth import require_user
from ..contracts import ProfileRole
from ..web import templates
from ..workspace_edits import editing

router = APIRouter(dependencies=[Depends(require_user)])

HERE = "/profile?tab=cv"


def _back(anchor: str = "", **params) -> RedirectResponse:
    query = urlencode({key: value for key, value in params.items() if value})
    query = f"&{query}" if query else ""
    return RedirectResponse(url=f"{HERE}{query}{'#' + anchor if anchor else ''}", status_code=303)


def _cv(base: str = "") -> cv_model.Snapshot:
    data = cv_model.load()
    if data is None:
        raise HTTPException(status_code=409, detail="Er is nog geen cv.")
    if base and base != cv_model.digest(data):
        raise cv_model.StaleEdit
    return data


async def edit_conflict(request: Request, exc: Exception):
    """Refused, so show what was typed: a redirect would throw it away."""
    from .profile import _render_profile  # the page this form came from

    form = await request.form()
    typed = "\n\n".join(str(form[name]).strip() for name in ("functie", "organisatie", "plaats", "periode", "punten", "tekst", "antwoord")
                         if str(form.get(name) or "").strip())
    problem = str(exc) or "Je cv is intussen gewijzigd. Controleer de huidige tekst en probeer het opnieuw."
    if not typed:
        return _back(probleem=problem)
    return await run_in_threadpool(_render_profile, request, cv_typed=typed, cv_refused=problem)


def _anchor(data: cv_model.Snapshot, target: str) -> str:
    """Where a note sits on the page, so acting on it keeps you in place."""
    if cv_model.find_role(data, target):
        return target
    if hit := cv_model.find_point(data, target):
        return hit[0]["id"]
    if target in cv_model.LISTS:
        return f"cv-{target}"
    return "cv-summary" if target == "summary" else "cv-education"


@router.post("/profile/cv/inlezen")
def read_in(
    request: Request,
    bron: str = Form("tekst"),
    tekst: str = Form(""),
    bestand: UploadFile | None = File(None),
    actie: str = Form("controle"),
    contact_token: str = Form(""),
    attempt: str = Form(""),
    base: str = Form(""),
):
    session = request.state.auth_session_id
    if actie == "annuleren":
        cv_uploads.take_contact(contact_token, session)
        return _back("inlezen")
    if actie == "delen":
        with editing():
            return _submit_import(request, base, tekst, bron, contact_token, session, attempt)
    if bron == "opnieuw":
        with editing():
            waiting = cv_ai.pending_import()
            if not waiting or waiting.get("attempt", "") != attempt:
                return _back("inlezen", probleem="Deze poging is al afgehandeld. Controleer je cv.")
            if waiting.get("base") and waiting["base"] != cv_model.profile_digest():
                return templates.TemplateResponse(request, "cv_preview.html", {
                    "text": waiting["text"], "source": waiting.get("source", "tekst"),
                    "base": cv_model.profile_digest(), "attempt": attempt or "legacy",
                    "contact_token": cv_uploads.stage_contact(waiting.get("contact") or {}, session),
                    "problem": "Je profiel is intussen gewijzigd. Controleer de bewaarde tekst opnieuw.",
                })
            return _back(probleem=cv_ai.request("import"))
    raw = bestand.file.read(cv_text.MAX_BYTES + 1) if bestand and bestand.filename else b""
    if len(raw) > cv_text.MAX_BYTES:
        return _back("inlezen", probleem="Het bestand mag maximaal 5 MB zijn.")
    choice = "bestand" if raw else ("profiel" if bron == "profiel" else "tekst")
    try:
        contact: dict = {}
        filtered: list[str] = []
        filename = bestand.filename if bestand else None
        text = cv_ai.source_text(choice, tekst, raw, filename or "", contact=contact, filtered=filtered)
    except ValueError as exc:
        if choice == "tekst" and tekst:
            return templates.TemplateResponse(request, "cv_preview.html", {
                "text": tekst, "source": choice, "retry_paste": True, "problem": str(exc),
            })
        return _back("inlezen", probleem=str(exc))
    return templates.TemplateResponse(
        request, "cv_preview.html",
        {"text": text, "filtered_lines": filtered, "source": choice, "base": cv_model.profile_digest(),
         "contact_token": cv_uploads.stage_contact(contact, session)},
    )


def _submit_import(
    request: Request, base: str, tekst: str, bron: str, contact_token: str, session: str, attempt: str,
):
    if attempt:
        waiting = cv_ai.pending_import()
        if not waiting or (waiting.get("attempt") or "legacy") != attempt:
            return _back("inlezen", probleem="Deze poging is al afgehandeld. Controleer je cv.")
    filtered: list[str] = []

    def review(problem: str, text: str = tekst):
        return templates.TemplateResponse(request, "cv_preview.html", {
            "text": text, "source": bron, "base": base, "contact_token": contact_token, "attempt": attempt,
            "problem": problem, "filtered_lines": filtered,
        })

    if cv_ai.status().get("state") == "running":
        return review("Er loopt nog een cv-taak. Wacht tot die klaar is en probeer het opnieuw.")
    current = cv_model.profile_digest()
    if base != current:
        base = current
        return review("Je profiel is intussen gewijzigd. Controleer je cv opnieuw.")
    try:
        text = cv_ai.source_text("controle", tekst, filtered=filtered)
    except ValueError as exc:
        return review(str(exc))
    if " ".join(text.split()) != " ".join(tekst.split()):
        return review("We hebben nog gegevens weggehaald. Controleer de tekst opnieuw voordat je die deelt.", text)
    source = bron if bron in ("tekst", "bestand", "profiel") else "tekst"
    contact = cv_uploads.take_contact(contact_token, session)
    problem = cv_ai.request("import", text=text, source=source, contact=contact)
    if problem:
        contact_token = cv_uploads.stage_contact(contact, session)
        return review(problem)
    return _back()


@router.post("/profile/cv/omzetting")
@editing()
def conversion(wat: str = Form(...), draft_key: str = Form("")):
    found = cv_ai.draft()
    if draft_key and draft_key != cv_model.digest(found):
        return _back(probleem="Het voorstel is intussen gewijzigd. Controleer het opnieuw.")
    if found and wat == "overnemen":
        if found.get("base") and found["base"] != cv_model.profile_digest():
            cv_ai.discard_draft()
            return _back(probleem="Je cv is intussen gewijzigd. Lees het opnieuw in.")
        cv_model.save(found["data"], note="cv ingelezen", replacing=True)
        document_contact.suggest(found.get("contact") or {})
        cv_ai.discard_draft()
        cv_ai.request("coach")  # the coach reads the new CV straight away
        return _back(opgeslagen="cv")
    cv_ai.discard_draft()
    return _back()


@router.post("/profile/cv/over-mij")
def save_summary(tekst: str = Form(""), base: str = Form("")):
    data = _cv(base)
    data["summary"] = tekst.replace("\r\n", "\n").strip()
    cv_model.save(data, note="cv: over mij")
    return _back("cv-summary", opgeslagen="deel")


@router.post("/profile/cv/functie")
def save_role(
    id: str = Form(""),
    functie: str = Form(...),
    organisatie: str = Form(""),
    plaats: str = Form(""),
    periode: str = Form(""),
    punten: str = Form(""),
    base: str = Form(""),
):
    data = _cv(base)
    if not functie.strip():
        return _back("cv-roles", probleem="Vul de functie in.")
    role = cv_model.find_role(data, id) if id else None
    if id and role is None:
        raise HTTPException(status_code=404, detail="unknown role")
    updated: ProfileRole = {
        "id": role["id"] if role is not None else cv_model.new_id("r"),
        "points": cv_model.points_from_lines(role["points"] if role is not None else [], punten),
        "title": functie.strip(),
        "organisation": organisatie.strip(),
        "place": plaats.strip(),
        "period": periode.strip(),
    }
    if role is None:
        data["roles"].insert(0, updated)
    else:
        role.update(updated)
    cv_model.save(data, note=f"cv: {updated['title']}"[:80])
    return _back(updated["id"], opgeslagen="deel")


@router.post("/profile/cv/functie/{role_id}/{actie}")
def role_action(role_id: str, actie: str, base: str = Form("")):
    data = _cv(base)
    roles = data["roles"]
    index = next((i for i, role in enumerate(roles) if role["id"] == role_id), None)
    if index is None or actie not in ("verwijderen", "omhoog", "omlaag"):
        raise HTTPException(status_code=404, detail="unknown role")
    if actie == "verwijderen":
        roles.pop(index)
    else:
        other = index - 1 if actie == "omhoog" else index + 1
        if 0 <= other < len(roles):
            roles[index], roles[other] = roles[other], roles[index]
    cv_model.save(data, note="cv: werkervaring")
    return _back("cv-roles", opgeslagen="deel")


@router.post("/profile/cv/opleiding")
def save_education(tekst: str = Form(""), base: str = Form("")):
    data = _cv(base)
    education = []
    for line in cv_model.lines(tekst):
        parts = [part.strip() for part in line.split("|")]
        education.append({"id": cv_model.new_id("e"), "title": parts[0], "school": parts[1] if len(parts) > 1 else "", "period": parts[2] if len(parts) > 2 else ""})
    data["education"] = education
    cv_model.save(data, note="cv: opleiding")
    return _back("cv-education", opgeslagen="deel")


@router.post("/profile/cv/lijst/{key}")
def save_list(key: str, tekst: str = Form(""), base: str = Form("")):
    if key not in cv_model.LISTS:
        raise HTTPException(status_code=404, detail="unknown list")
    data = _cv(base)
    data[key] = cv_model.lines(tekst)
    cv_model.save(data, note=f"cv: {cv_model.LISTS[key].lower()}")
    return _back(f"cv-{key}", opgeslagen="deel")


@router.post("/profile/cv/coach")
def ask_coach():
    _cv()
    return _back("coach", probleem=cv_ai.request("coach"))


@router.post("/profile/cv/coach/{note_id}")
def act_on_note(note_id: str, actie: str = Form(...), antwoord: str = Form("")):
    data = _cv()
    found = cv_ai.notes()
    if found.get("digest") and found["digest"] != cv_model.digest(data) and actie != "laat":
        return _back(probleem="Je cv is gewijzigd. Vraag de coach opnieuw om advies.")
    note = next((item for item in found.get("notes", []) if item["id"] == note_id), None)
    if note is None:
        raise HTTPException(status_code=404, detail="unknown note")
    target = note["target"]
    place = _anchor(data, target)  # before a removed point takes its place with it
    if note.get("state", "open") != "open":
        return _back(place)  # sent twice: the first time already did it
    changed = False
    if actie == "antwoord":
        answer = " ".join(antwoord.split())
        if not answer:
            return _back(place, probleem="Schrijf eerst je antwoord.")
        role = cv_model.find_role(data, target) or (cv_model.find_point(data, target) or (None, None))[0]
        if role is not None:
            role["points"].append({"id": cv_model.new_id("p"), "text": answer, "source": "antwoord"})
        elif target == "summary":
            data["summary"] = f"{data.get('summary', '').rstrip()} {answer}".strip()
        else:
            data.setdefault("extras", []).append(answer)
        application_plan.add_story(note["text"], answer)  # every next application can use it too
        changed = True
    elif actie == "overnemen" and note["kind"] == "sterker" and (hit := cv_model.find_point(data, target)):
        hit[1].update({"text": note["suggestion"].strip(), "source": "coach"})
        changed = True
    elif actie == "weghalen" and note["kind"] == "niet_claimen" and (hit := cv_model.find_point(data, target)):
        hit[0]["points"].remove(hit[1])
        changed = True
    elif actie != "laat":
        raise HTTPException(status_code=400, detail="unknown action")
    note["state"] = "done" if changed else "dismissed"
    if changed:
        cv_model.save(data, note="cv: coach")
    cv_ai.save_notes(found["notes"], cv_model.digest(data) if changed else found.get("digest", ""))
    return _back(place)

