"""routers profile responsibilities extracted without route changes."""

from __future__ import annotations

import json
import logging
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    RedirectResponse,
)

from .. import (
    career_position,
    cv_ai,
    cv_model,
    cv_text,
    document_contact,
    onboarding,
    private_notes,
    profile,
    profile_check,
    profile_drafts,
    profile_versions,
    profile_visibility,
    reach,
    store,
    tasks,
    tenancy,
)
from ..ai_budget import budget_reached
from ..auth import require_user
from ..runtime import get_manager
from ..submitted_form import SubmittedForm
from ..web import templates
from ..web_helpers import _jobs_return_target, _profile_context
from ..workspace_edits import editing
from ..workspace_paths import profile_file
from . import preference_forms

log = logging.getLogger("jobcraft")

router = APIRouter(dependencies=[Depends(require_user)])


TABS = ("cv", "zoek", "positie", "notities", "versies")
OLD_TABS = {"meer": "notities"}  # links from before the advanced tab was folded away
# Parts of the profile text that say what someone looks for, edited on Wat ik zoek.
WISH_HEADINGS = ("Zoekprofiel", "Werkvoorkeuren", "Energie en ritme", "Afknappers")


def _assess_soon(kind: str = "match") -> None:
    """Votes and travel only rerank for free; a changed profile also earns new assessments."""
    if profile.profile_exists():
        owner = tenancy.user_id()
        tasks.enqueue(kind, owner=owner, dedupe_key=f"{kind}:{owner}", follow=True)


@router.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request):
    return _render_profile(request)


def _render_profile(request: Request, *, rejected_wishes: dict | None = None, **edits):
    query = request.query_params
    saved, error = query.get("saved", ""), query.get("error", "")
    tab = query.get("tab") or ("notities" if saved or error else "cv")
    tab = "cv" if "cv_typed" in edits else "notities" if edits else OLD_TABS.get(tab, tab)
    if rejected_wishes:
        saved, error, tab = "", rejected_wishes["error"], "zoek"
    tab = tab if tab in TABS else "cv"
    data = cv_model.load()
    current = profile.read_profile()
    wishes: dict = {}
    if tab == "versies":
        wishes["history"] = profile_versions.history(500 if query.get("alles") else 15)
    if tab == "zoek":
        original = profile.read_preferences()
        shown = rejected_wishes["preferences"] if rejected_wishes else original
        submitted = rejected_wishes["form"] if rejected_wishes else {}
        sections = [item for item in profile.split_sections(current) if not item["private"] and item["heading"] in WISH_HEADINGS]
        wishes = {
            "preferences": shown,
            "choices": onboarding.choices_context(shown),
            "home_revision": preference_forms.revision(original["home"]),
            "words_revision": preference_forms.revision(sections),
            "wish_sections": sections,
            "submitted": submitted,
        }
    return templates.TemplateResponse(
        request,
        "profile.html",
        _profile_context(
            saved=saved,
            error=error,
            tab=tab,
            section_revision=preference_forms.revision,
            visibility_revision=preference_forms.revision([tenancy.user_id(), current]),
            unread=profile_visibility.review(current) if tab == "cv" else [],
            filtered_lines=cv_text.filtered_lines(profile.read_document_excerpt()) if tab == "cv" else [],
            **wishes,
            **edits,
            elsewhere=(*cv_model.SECTIONS, *WISH_HEADINGS, onboarding.ROLES_HEADING, *profile.HIDDEN_HEADINGS),
            cv=data,
            cv_base=cv_model.digest(data),
            cv_draft=(draft_cv := cv_ai.draft()),
            cv_draft_key=cv_model.digest(draft_cv),
            cv_status=cv_ai.status(),
            coach=cv_ai.view(data),
            cv_sources=cv_model.SOURCES,
            cv_problem=query.get("probleem", "")[:300],
            cv_saved=query.get("opgeslagen", ""),
            has_profile_text=bool(profile.public_excerpt(current, 400).strip()),
        ),
    )



@router.post("/profile/positie")
def profile_position():
    """Paid, on request: runs in the background, so nobody has to wait on this page."""
    if profile.profile_exists() and budget_reached():
        return RedirectResponse(url="/profile?tab=positie&fout=limiet", status_code=303)
    if profile.profile_exists():
        career_position.request()
    return RedirectResponse(url="/profile?tab=positie", status_code=303)


@router.post("/profile/consolidate")
def profile_consolidate(full: str = Form("0")):
    get_manager()
    if tenancy.user_id() == tenancy.LEGACY_ID and not profile.seed_available():
        return RedirectResponse(url="/profile?error=seed", status_code=303)
    if tenancy.user_id() != tenancy.LEGACY_ID and not profile.read_answer_log().strip():
        return RedirectResponse(url="/start", status_code=303)
    if profile.pending_draft():
        return RedirectResponse(url="/profile?error=draft", status_code=303)
    if store.meta_get("bootstrap_status") == "running":
        return RedirectResponse(url="/profile", status_code=303)
    owner = tenancy.user_id()
    tasks.enqueue(
        "consolidate", owner=owner, dedupe_key=f"consolidate:{owner}",
        pending={"bootstrap_status": "running", "consolidation_full": "1" if full == "1" else "0"},
    )
    return RedirectResponse(url="/profile", status_code=303)



def _stale_proposal():
    return RedirectResponse(url="/profile?tab=notities&error=stale", status_code=303)


@router.post("/profile/consolidate/accept")
def profile_accept(draft_key: str = Form("")):
    try:
        profile.accept_draft(draft_key)
    except profile_drafts.StaleDraft:
        return _stale_proposal()
    _assess_soon()
    return RedirectResponse(url="/profile?saved=accepted", status_code=303)


@router.post("/profile/consolidate/discard")
def profile_discard(draft_key: str = Form("")):
    try:
        profile.discard_draft(draft_key)
    except profile_drafts.StaleDraft:
        return _stale_proposal()
    return RedirectResponse(url="/profile?saved=discarded", status_code=303)


@router.post("/profile/consolidate/save-draft")
@editing()
def profile_save_draft(
    request: Request, profile_md: str = Form(...), preferences: str = Form(...), draft_key: str = Form(""),
):
    try:
        profile_drafts.checked(draft_key)
        profile.update_draft(draft_key, profile_md, json.loads(preferences))
    except profile_drafts.StaleDraft:
        return _stale_proposal()
    except (ValueError, TypeError):
        return _render_profile(
            request,
            draft_error="Controleer de voorkeuren. Gebruik geldige JSON met de juiste velden.",
            draft_profile_text=profile_md,
            draft_preferences_text=preferences,
        )
    return RedirectResponse(url="/profile?saved=draft", status_code=303)


@router.post("/profile/home")
def profile_home(request: Request, form: SubmittedForm):
    """Still accept travel-only submissions from older tabs."""
    return _save_profile_home(form)


def _save_profile_home(form):
    with editing():
        preferences = profile.read_preferences()
        home, error = preference_forms.profile_home(form, preferences["home"])
        if error:
            return RedirectResponse(url=f"/profile?tab=zoek&error={error}#reisbereik", status_code=303)
        preferences["home"] = home
        profile.write_preferences(preferences)
    _assess_soon("rerank")
    return RedirectResponse(url="/profile?tab=zoek&saved=home#reisbereik", status_code=303)


@router.post("/jobs/reisbereik")
def jobs_reach_save(request: Request, form: SubmittedForm):
    """Keep the reach tried on the vacancy list as your own, then show the list with it."""
    return _save_reach(form)


def _save_reach(form):
    raw = str(form.get("reis") or "")
    minutes = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 3 else 0
    picked = {part for value in form.getlist("met") for part in str(value).split(",")}
    modes = [value for value, _, _ in reach.MODES if value in picked]
    if not modes or (not minutes and raw != "0"):
        raise HTTPException(status_code=400, detail="Kies een vervoermiddel en een geldige reistijd.")
    with editing():
        preferences = profile.read_preferences()
        preferences["home"] |= reach.budgets(minutes, modes)
        profile.write_preferences(preferences)
    _assess_soon("rerank")
    target = urlsplit(_jobs_return_target(str(form.get("next") or "/jobs")))
    kept = [(key, value) for key, value in parse_qsl(target.query) if key not in reach.LIST_PARAMS]
    return RedirectResponse(url=target.path + ("?" + urlencode(kept) if kept else ""), status_code=303)


@router.post("/profile/zoek")
def profile_wishes(request: Request, form: SubmittedForm):
    """Wat ik zoek: the choices that steer matching, saved together and ranked again soon."""
    return _save_profile_wishes(request, form)


def _save_profile_wishes(request: Request, form):
    with editing():
        preferences = profile.read_preferences()
        roles, tracks_changed = preference_forms.apply_choices(preferences, form)
        sections = profile.split_sections(profile.read_profile())
        editable = [part for part in sections if not part["private"] and part["heading"] in WISH_HEADINGS]
        if "original_words" in form and form["original_words"] != preference_forms.revision(editable):
            raise HTTPException(status_code=409, detail="Je eigen woorden zijn intussen gewijzigd. Controleer ze opnieuw.")
        if "place" in form:
            home, error = preference_forms.profile_home(form, preferences["home"])
            if error:
                return _render_profile(request, rejected_wishes={
                    "preferences": preferences, "form": form if error == "place" else {
                        key: value for key, value in form.items() if key.startswith("words_")
                    }, "error": error,
                })
            preferences["home"] = home
        changed = False
        if "original_words" in form:
            for index, part in enumerate(editable):
                key = f"words_{index}"
                if key in form:
                    text = str(form[key]).replace("\r\n", "\n").strip()
                    if text != part["text"]:
                        part["text"] = profile.section_body(text)
                        changed = True
        profile.write_preferences(preferences)
        if changed:
            profile.write_profile(profile.join_sections(sections), note="wat ik zoek")
        onboarding.save_roles(roles, tracks_changed, "wat ik zoek")
    _assess_soon("match" if tracks_changed or changed else "rerank")
    return RedirectResponse(url="/profile?tab=zoek&saved=zoek", status_code=303)



STALE_PROFILE = "Je profiel is intussen op een andere plek gewijzigd. Vergelijk je tekst met de nieuwste versie voordat je opslaat."
STALE_NOTES = "Je notities zijn intussen op een andere plek opgeslagen. Vergelijk de twee versies voordat je opslaat."


@router.post("/profile/werkregels")
@editing()
def share_work_lines(form: SubmittedForm):
    current = profile.read_profile()
    if form.get("original") != preference_forms.revision([tenancy.user_id(), current]):
        return RedirectResponse("/profile?tab=cv&error=visibility", status_code=303)
    updated = profile_visibility.share(current, {str(value) for value in form.getlist("line")})
    if not updated or form.get("confirm") != "yes":
        return RedirectResponse("/profile?tab=cv&error=selection#werkregels", status_code=303)
    profile.write_profile(updated, note="Werkregels openbaar gemaakt")
    _assess_soon()
    return RedirectResponse("/profile?tab=cv&saved=visibility#werkregels", status_code=303)


@router.post("/profile/save")
@editing()
def profile_save(request: Request, content: str = Form(...), original: str = Form(""), reviewed: str = Form("")):
    if original and (reviewed or original) != preference_forms.revision([profile.read_profile()]):
        return _render_profile(request, profile_text=content, profile_error=STALE_PROFILE, profile_conflict=original)
    if len(content.strip()) < 50:
        return _render_profile(request, profile_error="Het profiel is leeg of te kort.", profile_text=content)
    profile.write_profile(content, note=profile_check.MANUAL_NOTE)
    _assess_soon()
    return RedirectResponse(url="/profile?tab=notities&saved=profile#bewerken", status_code=303)



@router.post("/profile/sectie")
@editing()
def profile_section(heading: str = Form(...), text: str = Form(""), terug: str = Form(""), original: str = Form("")):
    """One part of the profile at a time; the rest stays exactly as it was."""
    sections = profile.split_sections(profile.read_profile())
    matches = [item for item in sections if item["heading"] == heading]
    if not matches or not heading:
        raise HTTPException(status_code=404, detail="unknown section")
    if original:
        matches = [item for item in matches if preference_forms.revision(item) == original]
    if len(matches) != 1:
        raise HTTPException(status_code=409, detail="Dit onderdeel is intussen gewijzigd. Open je profiel opnieuw.")
    matches[0]["text"] = profile.section_body(text.strip())
    profile.write_profile(profile.join_sections(sections), note=f"aangepast: {heading}"[:80])
    _assess_soon()
    if terug == "zoek":
        return RedirectResponse(url="/profile?tab=zoek&saved=woorden#woorden", status_code=303)
    if terug == "notities":
        return RedirectResponse(url="/profile?tab=notities&saved=profile#prive", status_code=303)
    return RedirectResponse(url="/profile?tab=cv&opgeslagen=deel#overzicht", status_code=303)


@router.post("/profile/notities")
@editing()
def profile_notes(request: Request, tekst: str = Form(""), original: str = Form(""), reviewed: str = Form("")):
    """Notities live outside the profile text, so nothing ever sends them to the AI."""
    if original and (reviewed or original) != preference_forms.revision(private_notes.load()):
        return _render_profile(request, notes_text=tekst, notes_error=STALE_NOTES, notes_conflict=original)
    try:
        private_notes.save(tekst)
    except private_notes.TooLong as exc:
        return _render_profile(request, notes_text=tekst, notes_error=str(exc))
    return RedirectResponse(url="/profile?tab=notities&saved=notes#notities", status_code=303)


@router.post("/profile/aantekeningen-apart")
@editing()
def profile_notes_apart():
    """Working notes move to Notities, where the AI never reads them as facts."""
    current = profile.read_profile()
    updated, moved = profile_check.notes_apart(current)
    if moved:
        try:
            private_notes.append(moved)  # first: a refusal must leave the profile as it was
        except private_notes.TooLong:
            return RedirectResponse(url="/profile?tab=notities&error=notes-full#notities", status_code=303)
        profile.write_profile(updated, note="aantekeningen naar Notities")
        _assess_soon()
    return RedirectResponse(url="/profile?tab=notities&saved=notes#notities", status_code=303)


@router.post("/profile/contact-apart")
@editing()
def profile_contact_apart():
    """Phone, e-mail and LinkedIn go to Jouw gegevens, for documents only, and out of what the AI reads."""
    found = profile_check.contact_apart(profile.read_profile())[1]  # before anything is removed
    data = cv_model.load()
    if data and (clean := cv_model.without_contact(data)) != data:
        cv_model.save(clean, note="contactgegevens naar Jouw gegevens")  # or a later CV edit brings them back
    current = profile.read_profile()
    updated = profile_check.contact_apart(current)[0]
    document_contact.adopt(found)
    if updated != current:
        profile.write_profile(updated, note="contactgegevens naar Jouw gegevens")
        _assess_soon()
    return RedirectResponse(url="/profile?tab=cv&saved=contact#overzicht", status_code=303)


@router.post("/profile/onderdelen-terug")
@editing()
def profile_parts_back():
    """Add back the parts the last change dropped, from the version before it."""
    current = profile.read_profile()
    updated = profile_check.lost_back(current, profile_check.previous_version())
    if updated != current:
        profile.write_profile(updated, note=profile_check.RESTORED_NOTE)
        _assess_soon()
    return RedirectResponse(url="/profile?tab=cv&opgeslagen=deel#overzicht", status_code=303)


@router.post("/profile/restore/{version_id}")
def profile_restore(version_id: int):
    versions = store.list_profile_versions(500)  # as many as Versies can show
    row = next((item for item in versions if item["id"] == version_id), None)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown version")
    path = profile_file(row["path"], "history")
    if path is None:
        raise HTTPException(status_code=400, detail="invalid archive path")
    profile.write_profile(path.read_text(), note=f"restored {row['created_at']}")
    _assess_soon()
    return RedirectResponse(url="/profile?tab=versies&saved=restore", status_code=303)
