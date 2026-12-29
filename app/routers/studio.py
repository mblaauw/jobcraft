"""The application studio for one vacancy: plan, CV and letter side by side."""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import subprocess
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.datastructures import FormData

from .. import (
    application_plan,
    applications,
    background_work,
    document_contact,
    document_design,
    document_pipeline,
    job_verdict,
    profile,
    ranking,
    store,
    vacancy_reader,
)
from ..ai_budget import budget_reached
from ..auth import require_user
from ..document_content import SAVE_PROBLEM, edited_content
from ..web import ai_available, templates
from ..workflows import AI_LIMIT, _doc_status, _document_lock, enqueue_document
from ..workspace_paths import document_file

log = logging.getLogger("jobcraft")

router = APIRouter(dependencies=[Depends(require_user)])

KINDS = {"cv": "resume", "brief": "motivatie"}
TAB_OF = {"resume": "cv", "motivatie": "brief"}
PREVIEW_DPI = "110"


def _job(job_id: int) -> dict:
    job = store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="unknown job")
    return dict(job)


def _here(job_id: int, tab: str = "", **params) -> str:
    query = {key: value for key, value in {"tab": tab, **params}.items() if value}
    return f"/jobs/{job_id}/sollicitatie" + (f"?{urlencode(query)}" if query else "")


def _meta(row) -> dict:
    try:
        meta = json.loads(row["meta_json"] or "{}")
        if meta.get("review"):
            meta["review"] = document_pipeline.checked_review(meta.get("content") or {}, meta["review"])
        return meta
    except ValueError:
        return {}


def _versions(job_id: int, kind: str) -> list[dict]:
    """Newest first, only those made by the studio's own format."""
    found = []
    for row in store.list_documents(job_id):
        if row["kind"] != kind:
            continue
        meta = _meta(row)
        if meta.get("format") == 2:
            found.append({"row": row, "meta": meta})
    return sorted(found, key=lambda item: item["row"]["version"], reverse=True)


def _forget_failure(job_id: int, saved: str) -> None:
    """Someone who saved their own version has moved on from an earlier failed run. A save of the
    other document does not: forgetting which one failed would have both written, and paid, again."""
    with _document_lock:
        status = _doc_status(job_id)
        failed = status.get("retry") or status.get("kind")
        if status.get("state") == "error" and (failed not in KINDS.values() or failed == saved):
            store.meta_set(f"doc_status:{job_id}", "")


def _retry_key(status: dict) -> str:
    return hashlib.sha256(json.dumps(status, sort_keys=True).encode()).hexdigest()


def _enqueue(job_id: int, kind: str, form: FormData | None = None) -> str:
    """Empty on success, otherwise what to tell the person."""
    # The page carries along the details typed above the button. Only when they were
    # still missing (so the form stood open and was looked at) do complete ones count
    # as checked; a first CV then does not come out without a name. Before the refusals
    # below, so what was typed is not lost at the daily limit.
    carried = {key: str(form.get(key) or "") for key in document_contact.FIELDS} if form else {}
    if errors := document_contact.validation_errors(carried):
        return next(iter(errors.values()))
    if carried.get("name") and document_contact.missing(document_contact.for_document()) and not document_contact.missing(carried):
        document_contact.save(carried)
    if not ai_available():
        return "De AI-dienst is nu niet beschikbaar. Gebruik de handmatige stappen."
    if budget_reached():
        return AI_LIMIT
    with _document_lock:
        before = _doc_status(job_id)
        if form and "retry_key" in form and (
            before.get("state") != "error" or form["retry_key"] != _retry_key(before)
            or kind != (before.get("retry") or before.get("kind"))
        ):
            return "Deze poging is al afgehandeld. Controleer de nieuwste versie."
        if before.get("state") == "running":
            return ""
        # A rejected or duplicate request must not change the draft or reusable stories.
        if form:
            problem = application_plan.keep_draft(job_id, form, remember=kind in ("both", "resume", "motivatie"))
            if problem:
                return problem
        if kind == "both" and before.get("retry") in KINDS.values():
            kind = before["retry"]  # the other one was written last time
        enqueue_document(job_id, kind)
    return ""


@router.get("/jobs/{job_id}/sollicitatie", response_class=HTMLResponse)
def studio(request: Request, job_id: int):
    return _studio_page(request, job_id)


def _studio_page(request: Request, job_id: int, invalid_contact: FormData | None = None):
    job = _job(job_id)
    plan, plan_key = application_plan.snapshot(job_id)
    background_work.mark_seen(job_id)
    versions = {kind: _versions(job_id, kind) for kind in KINDS.values()}
    has_documents = any(versions.values())
    tab = str((invalid_contact or request.query_params).get("tab", ""))
    if tab not in ("plan", "cv", "brief"):
        tab = "cv" if has_documents else "plan"
    current = None
    if tab in KINDS:
        rows = versions[KINDS[tab]]
        wanted = request.query_params.get("versie", "")
        current = next((item for item in rows if str(item["row"]["id"]) == wanted), rows[0] if rows else None)
    contact = document_contact.load()
    if invalid_contact:
        contact = {key: str(invalid_contact.get(key) or "") for key in document_contact.FIELDS}
        if plan and plan_key == invalid_contact.get("plan_key"):
            plan = {
                **plan,
                "note": invalid_contact.get("toelichting", plan.get("note", "")),
                "angle": invalid_contact.get("invalshoek", plan.get("angle", "")),
                "answers": {
                    **(plan.get("answers") or {}),
                    **{k.removeprefix("antwoord_"): v for k, v in invalid_contact.items() if k.startswith("antwoord_")},
                },
            }
    status = _doc_status(job_id)
    return templates.TemplateResponse(
        request,
        "studio.html",
        {
            "job": job,
            "plan": plan,
            "plan_key": plan_key,
            "tab": tab,
            "versions": versions,
            "has_documents": has_documents,
            "current": current,
            "status": status,
            "retry_key": _retry_key(status),
            "running": status.get("state") == "running",
            "problem": "Controleer je contactgegevens." if invalid_contact else request.query_params.get("probleem", ""),
            "saved": request.query_params.get("opgeslagen", ""),
            "contact": contact,
            "sent": job["status"] in applications.SENT,
            "contact_errors": document_contact.validation_errors(contact) if invalid_contact else {},
            "contact_missing": document_contact.missing(document_contact.for_document()),
            "contact_from_cv": document_contact.from_cv_unconfirmed(contact),
            "contact_stale": bool(current) and current["meta"].get("contact_key") != document_contact.key(document_contact.for_document()),
            "check_points": document_pipeline.check_points((current or {}).get("meta", {}).get("review") or {}),
            "has_profile": profile.profile_exists(),
            "ai_limited": ai_available() and budget_reached(),
            "stories": [dict(s, key=application_plan.story_id(s)) for s in application_plan.stories()],
            "designs": document_design.DESIGNS,
            "colours": document_design.COLOURS,
            "own_layout": document_pipeline.own_layout_available(),
            "tones": document_pipeline.TONES,
            "old_story": current and not document_pipeline.can_rewrite(current["meta"]),
            "can_preview": bool(shutil.which("pdftoppm")),
        },
        status_code=422 if invalid_contact else 200,
    )


@router.post("/jobs/{job_id}/sollicitatie/plan")
async def make_plan(request: Request, job_id: int):
    _job(job_id)
    if not profile.profile_exists():
        return RedirectResponse(url="/start", status_code=303)
    problem = await run_in_threadpool(_enqueue, job_id, "plan", await request.form())
    return RedirectResponse(url=_here(job_id, "plan", probleem=problem), status_code=303)


@router.post("/jobs/{job_id}/sollicitatie/schrijven")
async def write(request: Request, job_id: int):
    """Keep the choices from the plan, then write what was asked for."""
    _job(job_id)
    form = await request.form()
    kind = str(form.get("wat") or "both")
    if kind not in ("both", "resume", "motivatie"):
        raise HTTPException(status_code=400, detail="unknown document kind")
    if document_contact.validation_errors({key: str(form.get(key) or "") for key in document_contact.FIELDS}):
        return await run_in_threadpool(_studio_page, request, job_id, form)
    problem = await run_in_threadpool(_enqueue, job_id, kind, form)
    # The wait shows on every tab; once done, the person lands on what was written.
    tab = "plan" if problem else ("brief" if kind == "motivatie" else "cv")
    return RedirectResponse(url=_here(job_id, tab, probleem=problem), status_code=303)


def _renew(job: dict) -> int:
    """The newest CV and letter again with the new details on top: same words, no AI, new versions."""
    renewed = 0
    for kind in KINDS.values():
        if rows := _versions(job["id"], kind):
            meta = rows[0]["meta"]
            document_pipeline.save_version(
                job, kind, meta["content"], design=meta.get("design"), colour=meta.get("colour"), review=meta.get("review"),
                extra={"story_revision": meta.get("story_revision", "")},
            )
            renewed += 1
    return renewed


@router.post("/jobs/{job_id}/sollicitatie/gegevens")
async def save_contact(request: Request, job_id: int):
    job = _job(job_id)
    form = await request.form()
    values = {key: str(form.get(key) or "") for key in document_contact.FIELDS}
    if document_contact.validation_errors(values):
        return await run_in_threadpool(_studio_page, request, job_id, form)
    if problem := application_plan.keep_draft(job_id, form):
        return RedirectResponse(url=_here(job_id, "plan", probleem=problem), status_code=303)
    before = document_contact.for_document()
    document_contact.save(values)
    renewed = await run_in_threadpool(_renew, job) if document_contact.for_document() != before else 0
    target = str(form.get("tab") or "")
    return RedirectResponse(
        url=_here(job_id, target if target in ("plan", "cv", "brief") else "", opgeslagen="gegevens-nieuw" if renewed else "gegevens"),
        status_code=303,
    )


@router.post("/jobs/{job_id}/sollicitatie/gegevens/vernieuwen")
async def renew_contact(job_id: int, tab: str = Form("")):
    """Put the current details on the newest CV and letter, without AI."""
    renewed = await run_in_threadpool(_renew, _job(job_id))
    target = tab if tab in ("plan", "cv", "brief") else ""
    return RedirectResponse(url=_here(job_id, target, opgeslagen="gegevens-nieuw" if renewed else ""), status_code=303)


@router.post("/jobs/{job_id}/sollicitatie/verhaal/{index}/verwijderen")
async def remove_story(request: Request, job_id: int, index: int):
    _job(job_id)
    form = await request.form()
    if problem := application_plan.keep_draft(job_id, form):
        return RedirectResponse(url=_here(job_id, "plan", probleem=problem), status_code=303)
    if not application_plan.remove_story(index, str(form.get("story_key") or "")):
        return RedirectResponse(url=_here(job_id, "plan", probleem="Het verhaal is intussen gewijzigd."), status_code=303)
    return RedirectResponse(url=_here(job_id, "plan"), status_code=303)


def _document(job_id: int, document_id: int) -> tuple[dict, dict]:
    row = store.get_document(document_id)
    if not row or row["job_id"] != job_id:
        raise HTTPException(status_code=404, detail="unknown document")
    meta = _meta(row)
    if meta.get("format") != 2:
        raise HTTPException(status_code=409, detail="Maak voor dit oudere document een nieuwe versie.")
    return dict(row), meta


def _after(job_id: int, kind: str, **params) -> RedirectResponse:
    return RedirectResponse(url=_here(job_id, TAB_OF[kind], **params), status_code=303)


@router.post("/jobs/{job_id}/sollicitatie/documenten/{document_id}/opmaak")
def restyle(job_id: int, document_id: int, design: str = Form(""), colour: str = Form("")):
    """A different look costs no AI: the same words are laid out again as a new version."""
    job = _job(job_id)
    row, meta = _document(job_id, document_id)
    allowed = set(document_design.DESIGNS) | {document_pipeline.OWN_LAYOUT}
    if design not in allowed or colour not in document_design.COLOURS:
        raise HTTPException(status_code=400, detail="unknown style")
    if design == document_pipeline.OWN_LAYOUT and (
        row["kind"] != "resume" or not document_pipeline.own_layout_available()
    ):
        raise HTTPException(status_code=400, detail="unknown style")
    if design != document_pipeline.OWN_LAYOUT:
        store.meta_set(document_pipeline.STYLE_KEY, json.dumps({"design": design, "colour": colour}))
    document_pipeline.save_version(
        job, row["kind"], meta["content"], design=design, colour=colour, review=meta.get("review"),
        extra={"story_revision": meta.get("story_revision", "")},
    )
    _forget_failure(job_id, row["kind"])
    return _after(job_id, row["kind"])


@router.post("/jobs/{job_id}/sollicitatie/documenten/{document_id}/tekst")
async def save_text(request: Request, job_id: int, document_id: int):
    job = _job(job_id)
    row, meta = _document(job_id, document_id)
    form = await request.form()
    try:
        content = edited_content(row["kind"], meta["content"], form)
    except (ValidationError, ValueError):
        return _after(job_id, row["kind"], probleem=SAVE_PROBLEM[row["kind"]])
    await run_in_threadpool(
        document_pipeline.save_version,
        job,
        row["kind"],
        content,
        design=None if meta.get("design") == document_pipeline.OWN_LAYOUT else meta.get("design"),
        colour=meta.get("colour"),
        extra={"edited": True, "story_revision": meta.get("story_revision", "")},
    )
    _forget_failure(job_id, row["kind"])
    return _after(job_id, row["kind"], opgeslagen="tekst")


@router.post("/jobs/{job_id}/sollicitatie/documenten/{document_id}/toon")
async def retone(request: Request, job_id: int, document_id: int, tone: str = Form("")):
    """In the background like all writing, so nobody has to stay on this page."""
    if tone not in (*document_pipeline.TONES, document_pipeline.CHECKED):
        raise HTTPException(status_code=400, detail="unknown tone")
    _job(job_id)
    row, meta = _document(job_id, document_id)
    if not document_pipeline.can_rewrite(meta):
        return _after(job_id, row["kind"], probleem=document_pipeline.OLD_STORY)
    problem = await run_in_threadpool(_enqueue, job_id, f"tone:{tone}:{document_id}", await request.form())
    return _after(job_id, row["kind"], probleem=problem)


@router.get("/jobs/{job_id}/tekst", response_class=HTMLResponse)
def job_text(request: Request, job_id: int):
    """Just the vacancy text, for the page to swap in once the AI has read it."""
    job = _job(job_id)
    return templates.TemplateResponse(
        request, "_vacancy_fragment.html", {"job": job, "vacancy": vacancy_reader.view(job)}
    )


@router.get("/jobs/{job_id}/oordeel", response_class=HTMLResponse)
def job_assessment(request: Request, job_id: int):
    """Just "Waarom dit (niet) past", for the page to swap in once the assessment is ready."""
    job = ranking.for_display(_job(job_id))
    return templates.TemplateResponse(
        request,
        "_assessment.html",
        {"job": job, "signals": ranking.signals_of(job), "standalone": True, **job_verdict.context(job)},
    )


@router.get("/api/werk")
def work_status():
    """Polled by every page while something runs, so a finished document can be announced."""
    return background_work.overview()


@router.get("/jobs/{job_id}/sollicitatie/documenten/{document_id}/voorbeeld/{page}.png")
def preview(job_id: int, document_id: int, page: int):
    """An image of the real PDF, so what you see is exactly what an employer gets."""
    row, _meta_data = _document(job_id, document_id)
    if not row["pdf_path"] or not 1 <= page <= 4 or not shutil.which("pdftoppm"):
        raise HTTPException(status_code=404, detail="no preview")
    pdf = document_file(row["pdf_path"], "pdf")
    if pdf is None:
        raise HTTPException(status_code=404, detail="no preview")
    # Render to stdout. Old PNGs have no proof of origin and contain personal details.
    try:
        image = subprocess.run(
            ["pdftoppm", "-png", "-r", PREVIEW_DPI, "-f", str(page), "-l", str(page), "-singlefile", str(pdf)],
            check=True,
            timeout=30,
            capture_output=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        raise HTTPException(status_code=404, detail="no preview") from None
    if not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(status_code=404, detail="no preview")
    return Response(image, media_type="image/png", headers={"Cache-Control": "no-store"})
