"""Quick start: CV, quick choices, real vacancies, then three real questions."""

from __future__ import annotations

import json
import logging
from contextlib import suppress

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import (
    config,
    cv_ai,
    cv_model,
    cv_text,
    cv_uploads,
    document_contact,
    feedback,
    geo,
    onboarding,
    paid_work,
    profile,
    ranking,
    store,
    tasks,
    tenancy,
    vacancy_text,
)
from ..auth import require_user
from ..profile_sections import left_out, public_answer
from ..scoring import reasons
from ..store.swipes import answer_swipe
from ..submitted_form import SubmittedForm
from ..util import now_iso
from ..web import templates
from ..workspace_edits import editing
from . import preference_forms
from .profile import _assess_soon

log = logging.getLogger("jobcraft")

router = APIRouter(dependencies=[Depends(require_user)])


def _page(request: Request, name: str, step: int | None, **context) -> HTMLResponse:
    if step in (3, 4):
        context["previous_job"] = json.loads(store.meta_get("last_swipe") or "{}").get("job")
    return templates.TemplateResponse(request, name, {"step": step, **context})


# ------------------------------------------------------------------ step 1: CV


def _resume_url() -> str:
    """The first unfinished step; a pause never sends anyone back to the beginning."""
    if store.meta_get("start_finished_at"):
        return "/jobs"
    if onboarding.swipe_queue():
        return "/start/vacatures"
    if int(store.meta_get("start_swipe_done") or 0) or onboarding.exchanges_saved():
        return "/start/vragen"
    return store.meta_get("start_stage") or ""


@router.get("/start", response_class=HTMLResponse)
def start(request: Request):
    if not store.meta_get("start_started_at"):
        store.meta_set("start_started_at", now_iso())
    target = _resume_url()
    if target:
        return RedirectResponse(url=target, status_code=303)
    return templates.TemplateResponse(request, "start_intro.html", {})


@router.get("/start/cv", response_class=HTMLResponse)
def start_cv(request: Request):
    return _page(request, "start_cv.html", 1)


def _update(form) -> bool:
    """Account sends an existing user here to replace their CV, outside the quick start."""
    return str(form.get("terug") or "") == "account"


@router.post("/start/cv", response_class=HTMLResponse)
def start_cv_upload(request: Request, form: SubmittedForm, cv: UploadFile = File(...)):
    update = _update(form)
    step = None if update else 1
    raw = cv.file.read(cv_text.MAX_BYTES + 1)
    if len(raw) > cv_text.MAX_BYTES:
        return _page(request, "start_cv.html", step, update=update, error="Het bestand mag maximaal 5 MB zijn.")
    filename = cv.filename or ""
    display_name = tenancy.display_name()

    try:
        text = profile.public_excerpt(cv_text.extract_text(raw, filename), cv_text.MAX_CHARS, skip=(profile.ANSWERS_HEADING,))
        found, contact = cv_text.read_cv(text, display_name), cv_text.contact_of(text)
    except ValueError as exc:
        return _page(request, "start_cv.html", step, update=update, error=str(exc))
    token = ""
    can_store = tenancy.user_id() != tenancy.LEGACY_ID and filename.lower().endswith(".docx")
    if can_store and (cv_uploads.is_generated() or not config.seed_file("cv.docx").exists()):
        try:  # Only a DOCX with recognisable sections can serve as document template.
            token = cv_uploads.stage(raw, filename, request.state.auth_session_id)["token"]
        except Exception as exc:
            log.warning("uploaded CV not usable as template: %s", type(exc).__name__)
    return _page(
        request,
        "start_cv_review.html",
        step,
        update=update,
        found=found,
        filtered_lines=cv_text.filtered_lines(text),
        titles=cv_text.SECTION_TITLES,
        cv_token=token,
        base=cv_model.profile_digest(),
        contact_token=cv_uploads.stage_contact(contact, request.state.auth_session_id),
    )


@router.post("/start/cv/confirm")
def start_cv_confirm(request: Request, form: SubmittedForm):
    return _confirm_cv(request, form)


@editing()
def _confirm_cv(request: Request, form):
    if form.get("cancel"):
        session = request.state.auth_session_id
        cv_uploads.cancel(str(form.get("cv_token") or ""), session)
        cv_uploads.take_contact(str(form.get("contact_token") or ""), session)
        return RedirectResponse(url="/account" if _update(form) else "/start/cv", status_code=303)
    if form.get("base") and form["base"] != cv_model.profile_digest():
        return _page(request, "start_cv.html", None if _update(form) else 1, update=_update(form),
                     error="Je profiel is intussen gewijzigd. Controleer je cv opnieuw.")
    roles = [*form.getlist("role"), *onboarding.split_terms(str(form.get("more_roles") or ""))]
    skills = [*form.getlist("skill"), *onboarding.split_terms(str(form.get("more_skills") or ""))]
    sections = {
        key: str(form.get(f"section_{key}") or "") for key in cv_text.SECTION_TITLES
    }
    updates = cv_text.profile_markdown(sections)
    if updates:
        profile.merge_sections(updates)
    if contact_token := form.get("contact_token"):
        document_contact.suggest(cv_uploads.take_contact(str(contact_token), request.state.auth_session_id))
    preferences = profile.read_preferences()
    if roles:  # Coming back later to add a CV must not wipe the chosen functions.
        preferences["tracks"] = onboarding.tracks_for(list(dict.fromkeys(map(str, roles))), preferences["tracks"])
    boost = preferences["keywords"]["boost"]
    preferences["keywords"]["boost"] = list(dict.fromkeys([*boost, *map(str, skills)]))
    hours = onboarding.hours_from_text(" ".join(sections.values()))
    filters = preferences["hard_filters"]
    if hours and filters.get("hours_min") is None and filters.get("hours_max") is None:
        filters.update(zip(("hours_min", "hours_max"), onboarding.HOURS[hours], strict=True))
    level = str(form.get("seniority") or "")
    if level in onboarding.LEVEL_WORDS:
        preferences["wishes"]["seniority"] = [level]
    place = str(form.get("place") or "").strip().lower()
    if place in geo.PLACES and not preferences["home"]["lat"]:
        lat, lon = geo.PLACES[place]
        preferences["home"].update(label=geo.PLACE_LABELS[place], lat=lat, lon=lon)
    profile.write_preferences(preferences)
    token = str(form.get("cv_token") or "")
    if token:
        try:
            cv_uploads.confirm(token, request.state.auth_session_id)
        except (ValueError, OSError) as exc:  # The profile is saved; documents can wait.
            log.info("base CV not stored during start: %s", type(exc).__name__)
    if updates and tenancy.user_id() != tenancy.LEGACY_ID:
        try:
            cv_uploads.create_generated(updates)
        except (ValueError, OSError) as exc:
            log.warning("plain base CV not created: %s", type(exc).__name__)
    if _update(form):
        return RedirectResponse(url="/account?uploaded=1", status_code=303)
    if updates and cv_model.load() is None:  # Mijn cv and its coach, without asking twice
        with suppress(ValueError):  # too little text for a CV; the profile has what there is
            cv_ai.request("import", text=cv_ai.source_text("profiel"), source=cv_ai.START_SOURCE)
    store.meta_set("start_stage", "/start/verder")
    return RedirectResponse(url="/start/verder", status_code=303)


@router.get("/start/verder", response_class=HTMLResponse)
def start_route(request: Request):
    return templates.TemplateResponse(request, "start_route.html", {})


@router.post("/start/zelf")
def start_own_vacancy():
    """Straight to pasting a vacancy; no questions and no assessment round first."""
    _finish(assess=False)
    return RedirectResponse(url="/jobs/toevoegen", status_code=303)


# ------------------------------------------------------------- step 2: choices


@router.get("/start/keuzes", response_class=HTMLResponse)
def start_choices(request: Request):
    preferences = profile.read_preferences()
    minutes = onboarding.longest_budget(preferences["home"])
    return _page(
        request,
        "start_choices.html",
        2,
        preferences=preferences,
        roles=", ".join(track["name"] for track in preferences["tracks"]),
        veto=", ".join(preferences["keywords"]["veto"]),
        hours_choice=onboarding.hours_choice(preferences),
        travel_choices=sorted({*onboarding.TRAVEL_CHOICES, minutes}),
        travel_current=minutes,
        travel_modes=onboarding.TRAVEL_MODES,
        modes_current=onboarding.current_modes(preferences["home"]),
        salary_choices=onboarding.SALARY_CHOICES,
        dealbreakers=onboarding.DEALBREAKERS,
        has_dealbreakers=any(preferences["hard_filters"].get(key) for key, _ in onboarding.DEALBREAKERS),
        place_labels=sorted(set(geo.PLACE_LABELS.values()), key=str.casefold),
        count=onboarding.catalogue_count(preferences),
    )


@router.post("/start/keuzes/teller")
def start_count(request: Request, form: SubmittedForm):
    preferences = profile.read_preferences()
    preference_forms.apply_choices(preferences, form)
    home: dict | None
    if "original_home" in form:
        home, error = preference_forms.profile_home(form, preferences["home"])
        if error:
            home = None
    else:
        home = onboarding.home_from_form(form, preferences["home"])
    if home:
        preferences["home"] = home
    count = onboarding.catalogue_count(preferences)
    return {"count": count, "place_known": home is not None}


@router.post("/start/keuzes")
def start_choices_save(request: Request, form: SubmittedForm):
    with editing():
        preferences = profile.read_preferences()
        roles, tracks_changed = preference_forms.apply_choices(preferences, form)
        if home := onboarding.home_from_form(form, preferences["home"]):
            preferences["home"] = home
        profile.write_preferences(preferences)
        onboarding.save_roles(roles, tracks_changed, "snelle start")
    if store.meta_get("start_finished_at"):  # Later edit from the profile page: back to the list.
        _assess_soon("match" if tracks_changed else "rerank")
        return RedirectResponse(url="/jobs", status_code=303)
    # The picks need ranks now; the full pass waits for the swipe votes (below).
    ranking.rerank_all(limit=store.WEB_WALK_LIMIT)
    store.meta_set("start_swipe", json.dumps(onboarding.pick_swipes()))
    store.meta_set("start_swipe_done", "0")
    store.meta_set("last_swipe", "")
    return RedirectResponse(url="/start/vacatures", status_code=303)


# ---------------------------------------------------------------- step 3: swipe


@router.get("/start/vacatures", response_class=HTMLResponse)
def start_swipe(request: Request):
    queue = onboarding.swipe_queue()
    row = store.get_job(queue[0]) if queue else None
    if row is None:
        return RedirectResponse(url="/start/vragen", status_code=303)
    job = ranking.for_display(row)
    answered = int(store.meta_get("start_swipe_done") or 0)
    return _page(
        request,
        "start_swipe.html",
        3,
        job=job,
        excerpt=vacancy_text.summary(job["description"] or ""),
        travel=ranking.travel_of(job),
        facts=reasons.facts(dict(job)),
        position=answered + 1,
        total=answered + len(queue),
        short=answered + len(queue) < onboarding.SWIPE_COUNT,
        scanning=store.meta_get("scan_status") == "running",
    )


def _rerank_in_worker() -> None:
    """A full re-rank of the whole catalogue does not fit in the 768 MB web process."""
    tasks.enqueue("rerank", owner=tenancy.user_id(), dedupe_key=f"rerank:{tenancy.user_id()}", follow=True)


@router.post("/start/vacatures/stoppen")
def start_swipe_stop():
    if onboarding.swipe_queue():
        store.meta_set("start_swipe", "[]")
        store.meta_set("start_swipe_done", str(int(store.meta_get("start_swipe_done") or 0) or 1))
        feedback.rebuild()
        _rerank_in_worker()
    return RedirectResponse(url="/start/vragen", status_code=303)


@router.post("/start/vacatures/{job_id}")
def start_swipe_answer(job_id: int, answer: str = Form(...)):
    queue = onboarding.swipe_queue()
    if answer_swipe(job_id, answer, queue) and (answer == "undo" or len(queue) == 1):
        feedback.rebuild()
        _rerank_in_worker()
    return RedirectResponse(url="/start/vacatures", status_code=303)


# ------------------------------------------------------------ step 4: questions


@router.get("/start/vragen", response_class=HTMLResponse)
def start_questions(request: Request):
    exchanges = onboarding.exchanges_saved()
    pending = next((item for item in exchanges if item["answer"] is None), None)
    status = (tasks.latest("question", owner=tenancy.user_id()) or {}).get("status")
    return _page(
        request,
        "start_questions.html",
        4,
        pending=pending,
        number=len(exchanges),
        total=onboarding.MAX_QUESTIONS,
        waiting=status in ("queued", "running"),
        unavailable=status == "error",
        aside=request.query_params.get("apart") == "1",
    )


@router.post("/start/vragen/volgende")
@editing()
def start_questions_next():
    exchanges = onboarding.exchanges_saved()
    if len(exchanges) >= onboarding.MAX_QUESTIONS or any(item["answer"] is None for item in exchanges):
        return RedirectResponse(url="/start/vragen", status_code=303)
    paid_work.enqueue_question()
    return RedirectResponse(url="/start/vragen", status_code=303)


@router.post("/start/vragen/antwoord")
@editing()
def start_questions_answer(answer: str = Form(...), question_id: str = Form("")):
    exchanges = onboarding.exchanges_saved()
    pending = next((item for item in exchanges if item["answer"] is None), None)
    text = public_answer(answer)
    if pending is None or not answer.strip() or question_id != pending.get("id", "legacy"):
        return RedirectResponse(url="/start/vragen", status_code=303)
    pending["answer"] = text
    aside = left_out(answer)
    if aside:  # Nothing typed is thrown away: the whole answer waits here for the private section.
        kept = json.loads(store.meta_get("start_aside") or "[]")
        kept.append(f"**{public_answer(pending['question'])}** {' '.join(answer.split())}")
        store.meta_set("start_aside", json.dumps(kept, ensure_ascii=False))
    store.meta_set("start_questions", json.dumps(exchanges, ensure_ascii=False))
    profile.append_answer(public_answer(pending["question"]), text)
    if len(exchanges) >= onboarding.MAX_QUESTIONS:
        return _finish()
    paid_work.enqueue_question()
    return RedirectResponse(url="/start/vragen" + ("?apart=1" if aside else ""), status_code=303)


@editing()
def _finish(assess: bool = True) -> RedirectResponse:
    store.meta_set("last_swipe", "")
    store.meta_set("question_request", "")
    answered = [item for item in onboarding.exchanges_saved() if item["answer"]]
    if answered:
        profile.merge_sections(
            {
                onboarding.ANSWERS_HEADING: "\n\n".join(
                    f"**{public_answer(item['question'])}**\n{public_answer(item['answer'])}" for item in answered
                )
            }
        )
    if not profile.profile_exists():
        profile.merge_sections({onboarding.ROLES_HEADING: "Staat nog open."})
    aside = json.loads(store.meta_get("start_aside") or "[]")
    if aside:
        profile.add_private("### Apart gezet uit het gesprek\n" + "\n\n".join(aside))
        store.meta_set("start_aside", "[]")
    if not store.meta_get("start_finished_at"):
        store.meta_set("start_finished_at", now_iso())
        store.count_event("profile_finished")
    store.meta_set("start_questions", "[]")
    store.meta_set("start_swipe", "[]")
    if assess:
        _assess_soon()
    return RedirectResponse(url="/jobs?welkom=1" + ("&apart=1" if aside else ""), status_code=303)


@router.post("/start/klaar")
def start_finish():
    return _finish()
