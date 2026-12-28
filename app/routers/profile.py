"""routers profile responsibilities extracted without route changes."""

from __future__ import annotations

import hashlib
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
    document_contact,
    geo,
    onboarding,
    private_notes,
    profile,
    profile_check,
    profile_drafts,
    profile_versions,
    reach,
    store,
    tasks,
    tenancy,
)
from ..ai_budget import budget_reached
from ..auth import require_user
from ..runtime import get_manager
from ..web import templates
from ..web_helpers import _jobs_return_target, _profile_context
from ..workspace_edits import editing
from ..workspace_paths import profile_file

log = logging.getLogger("jobcraft")

router = APIRouter(dependencies=[Depends(require_user)])


TABS = ("cv", "zoek", "positie", "notities")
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


def _render_profile(request: Request, **edits):
    query = request.query_params
    saved, error = query.get("saved", ""), query.get("error", "")
    tab = query.get("tab") or ("notities" if saved or error else "cv")
    tab = "notities" if edits else OLD_TABS.get(tab, tab)
    tab = tab if tab in TABS else "cv"
    data = cv_model.load()
    current = profile.read_profile()
    wishes = {}
    if tab == "notities":
        wishes = {
            "notes": private_notes.load(),
            "history": profile_versions.history(),
            "kept_sections": [
                item
                for item in profile.split_sections(current)
                if item["text"] and profile.is_hidden_heading(item["heading"])
            ],
        }
    if tab == "zoek":
        wishes = {
            "choices": onboarding.choices_context(profile.read_preferences()),
            "home_revision": _home_revision,
            "wish_sections": [item for item in profile.split_sections(current) if item["heading"] in WISH_HEADINGS],
        }
    return templates.TemplateResponse(
        request,
        "profile.html",
        _profile_context(
            saved=saved,
            error=error,
            tab=tab,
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


def _home_revision(home: dict) -> str:
    return hashlib.sha256(json.dumps(home, sort_keys=True).encode()).hexdigest()


@router.post("/profile/home")
@editing()
def profile_home(
    place: str = Form(""),
    bike_minutes: int = Form(30),
    bike_kind: str = Form("ebike"),
    transit_minutes: int = Form(35),
    car_minutes: int = Form(0),
    lat: str = Form(""),
    lon: str = Form(""),
    original_home: str = Form(""),
):
    preferences = profile.read_preferences()
    previous = preferences["home"]
    if original_home and original_home != _home_revision(previous):
        return RedirectResponse(url="/profile?tab=zoek&error=home_changed#reisbereik", status_code=303)
    label = " ".join(place.split()) or "Nog niet ingesteld"
    known = label.lower() in geo.PLACES
    if known:
        label = geo.PLACE_LABELS[label.lower()]
    coords = geo.PLACES.get(label.lower())
    if coords is None:
        try:
            coords = (float(lat), float(lon)) if lat.strip() and lon.strip() else None
        except ValueError:
            coords = None
    if (lat.strip() or lon.strip()) and (coords is None or not geo.valid_coordinates(*coords)):
        raise HTTPException(status_code=400, detail="Vul geldige breedte- en lengtecoördinaten in.")
    if coords is not None and not geo.valid_coordinates(*coords):
        raise HTTPException(status_code=400, detail="Vul geldige breedte- en lengtecoördinaten in.")
    # The collapsed form includes the old coordinates even after a place edit.
    if not known and (not place.strip() or (
        label.casefold() != previous["label"].casefold() and coords == (previous["lat"], previous["lon"])
    )):
        coords = None
    preferences["home"] = {
        "label": label,
        "lat": coords[0] if coords else 0.0,
        "lon": coords[1] if coords else 0.0,
        "bike_minutes": geo.budget(bike_minutes, 180),
        "bike_kind": "fiets" if bike_kind == "fiets" else "ebike",
        "transit_minutes": geo.budget(transit_minutes, 240),
        "car_minutes": geo.budget(car_minutes, 180),
    }
    profile.write_preferences(preferences)
    _assess_soon("rerank")
    if coords is None and label != "Nog niet ingesteld":
        # Saved, but travel times stay unknown until coordinates are given.
        return RedirectResponse(url="/profile?tab=zoek&error=place#reisbereik", status_code=303)
    return RedirectResponse(url="/profile?tab=zoek&saved=home#reisbereik", status_code=303)


@router.post("/jobs/reisbereik")
async def jobs_reach_save(request: Request):
    """Keep the reach tried on the vacancy list as your own, then show the list with it."""
    form = await request.form()
    raw = str(form.get("reis") or "")
    minutes = int(raw) if raw.isdigit() else reach.longest(geo.home()) or 30
    picked = {part for value in form.getlist("met") for part in str(value).split(",")}
    modes = [value for value, _, _ in reach.MODES if value in picked]
    with editing():
        preferences = profile.read_preferences()
        preferences["home"] |= reach.budgets(geo.budget(minutes, 180), modes)
        profile.write_preferences(preferences)
    _assess_soon("rerank")
    target = urlsplit(_jobs_return_target(str(form.get("next") or "/jobs")))
    kept = [(key, value) for key, value in parse_qsl(target.query) if key not in reach.LIST_PARAMS]
    return RedirectResponse(url=target.path + ("?" + urlencode(kept) if kept else ""), status_code=303)


@router.post("/profile/zoek")
async def profile_wishes(request: Request):
    """Wat ik zoek: the choices that steer matching, saved together and ranked again soon."""
    form = await request.form()
    with editing():
        preferences = profile.read_preferences()
        roles, tracks_changed = onboarding.apply_choices(preferences, form)
        profile.write_preferences(preferences)
        onboarding.save_roles(roles, tracks_changed, "wat ik zoek")
    _assess_soon("match" if tracks_changed else "rerank")
    return RedirectResponse(url="/profile?tab=zoek&saved=zoek", status_code=303)



@router.post("/profile/save")
def profile_save(request: Request, content: str = Form(...)):
    if len(content.strip()) < 50:
        return _render_profile(request, profile_error="Het profiel is leeg of te kort.", profile_text=content)
    profile.write_profile(content, note=profile_check.MANUAL_NOTE)
    _assess_soon()
    return RedirectResponse(url="/profile?tab=notities&saved=profile#bewerken", status_code=303)



@router.post("/profile/sectie")
@editing()
def profile_section(heading: str = Form(...), text: str = Form(""), terug: str = Form("")):
    """One part of the profile at a time; the rest stays exactly as it was."""
    known = {item["heading"] for item in profile.split_sections(profile.read_profile())}
    if heading not in known or not heading:
        raise HTTPException(status_code=404, detail="unknown section")
    profile.merge_sections({heading: text.replace("\r\n", "\n").strip()}, note=f"aangepast: {heading}"[:80])
    _assess_soon()
    if terug == "zoek":
        return RedirectResponse(url="/profile?tab=zoek&saved=woorden#woorden", status_code=303)
    if terug == "notities":
        return RedirectResponse(url="/profile?tab=notities&saved=profile#prive", status_code=303)
    return RedirectResponse(url="/profile?tab=cv&opgeslagen=deel#overzicht", status_code=303)


@router.post("/profile/notities")
def profile_notes(tekst: str = Form("")):
    """Notities live outside the profile text, so nothing ever sends them to the AI."""
    private_notes.save(tekst)
    return RedirectResponse(url="/profile?tab=notities&saved=notes#notities", status_code=303)


@router.post("/profile/aantekeningen-apart")
def profile_notes_apart():
    """Working notes move to Notities, where the AI never reads them as facts."""
    current = profile.read_profile()
    updated, moved = profile_check.notes_apart(current)
    if moved:
        private_notes.append(moved)
        profile.write_profile(updated, note="aantekeningen naar Notities")
        _assess_soon()
    return RedirectResponse(url="/profile?tab=notities&saved=notes#notities", status_code=303)


@router.post("/profile/contact-apart")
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
    return RedirectResponse(url="/profile?saved=contact#overzicht", status_code=303)


@router.post("/profile/onderdelen-terug")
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
    versions = store.list_profile_versions(200)
    row = next((item for item in versions if item["id"] == version_id), None)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown version")
    path = profile_file(row["path"], "history")
    if path is None:
        raise HTTPException(status_code=400, detail="invalid archive path")
    profile.write_profile(path.read_text(), note=f"restored {path.name}")
    _assess_soon()
    return RedirectResponse(url="/profile?saved=restore", status_code=303)

