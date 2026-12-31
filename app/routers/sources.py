"""routers sources responsibilities extracted without route changes."""

from __future__ import annotations

import hashlib
import json
import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    RedirectResponse,
)

from .. import (
    auth,
    profile,
    scheduler,
    source_policy,
    sources,
    store,
    tasks,
    tenancy,
)
from ..auth import require_user
from ..store.job_list_filters import source_overview
from ..web import templates

log = logging.getLogger("jobcraft")

router = APIRouter(dependencies=[Depends(require_user)])


def _health() -> dict:
    try:
        return json.loads(store.meta_get("source_health") or "{}")
    except ValueError:
        return {}


@router.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request):
    summary = None
    raw = store.meta_get("scan_summary")
    if raw:
        try:
            summary = json.loads(raw)
        except ValueError:
            summary = None
    by_source, full_text, total = source_overview()
    return templates.TemplateResponse(
        request,
        "sources.html",
        {
            "sources": store.list_sources(),
            "filter_scope": hashlib.sha256(f"sources:{request.state.auth_session_id}".encode()).hexdigest()[:20],
            "personal": request.query_params.get("scope") == "personal" and profile.seeker(request.state.user),
            "review_terms": {key for key, meta in source_policy.seed_metadata().items() if meta.get("review_terms")},
            "user_sources": store.effective_user_sources(),
            "jobs_by_source": by_source,
            "full_text": full_text,
            "scan_status": store.meta_get("scan_status", "idle"),
            "summary": summary,
            "health": _health(),
            "counts": {"total": total},
            "schedule_last_fire": store.meta_get("scheduler_last_fire"),
        },
    )


@router.post("/sources/{source_id}/toggle", dependencies=[Depends(auth.require_admin)])
def source_toggle(request: Request, source_id: str, enabled: str = Form("")):
    auth.require_admin(request)
    known = {source["id"]: source for source in sources.load_sources()}
    source = known.get(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="unknown source")
    current = bool(source.get("enabled", True))
    desired = not current if not enabled else enabled == "1"
    if enabled not in ("", "0", "1"):
        raise HTTPException(status_code=400, detail="Kies aan of uit.")
    if not sources.set_enabled(source_id, desired):
        raise HTTPException(status_code=500, detail="De bron kon niet worden bijgewerkt.")
    if desired != current:
        for owner in store.active_owners_with_profile():
            tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True, active_only=True)
    return RedirectResponse(url="/sources", status_code=303)


@router.post("/sources/scan", dependencies=[Depends(auth.require_admin)])
def sources_scan(request: Request):
    auth.require_admin(request)
    tasks.enqueue("scan", owner=None, dedupe_key="scan")
    return RedirectResponse(url="/sources", status_code=303)


@router.post("/sources/schedule", dependencies=[Depends(auth.require_admin)])
def sources_schedule(
    request: Request, enabled: str = Form(""), times: str = Form(""), url: str = Form("", alias="next")
):
    auth.require_admin(request)
    # Only times the scheduler can read are kept; a typo must not silently stop the daily round.
    valid = ",".join(f"{hour:02d}:{minute:02d}" for hour, minute in scheduler.slots(times))
    typo = any(item.strip() and not scheduler.slots(item) for item in times.split(","))
    if typo or (not valid and enabled == "1"):
        return RedirectResponse(url="/admin/instellingen?fout=tijden", status_code=303)
    # An unticked box is simply absent from the form. Switching off needs no times.
    was = (scheduler.schedule_enabled(), scheduler.schedule_times())
    store.meta_set("scan_schedule_enabled", "1" if enabled == "1" else "0")
    if valid:
        store.meta_set("scan_schedule_times", valid)
    if (scheduler.schedule_enabled(), scheduler.schedule_times()) != was:
        # New times count from now: a time that already passed today must not start a scan at once.
        # Its own key: "Laatste geplande ronde" must keep showing a round that really ran.
        store.meta_set("scheduler_not_before", store.now())
    target = "/admin/instellingen?opgeslagen=1" if url == "/admin/instellingen" else "/sources"
    return RedirectResponse(url=target, status_code=303)


@router.post("/sources/{source_id}/preference")
def source_preference(source_id: str, enabled: str = Form("1"), scope: str = Form("")):
    known = {source["id"] for source in sources.load_sources()}
    if source_id not in known:
        raise HTTPException(status_code=404, detail="unknown source")
    if enabled not in ("0", "1"):
        raise HTTPException(status_code=400, detail="Kies aan of uit.")
    store.set_user_source(source_id, enabled == "1")
    owner = tenancy.user_id()
    tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True)
    target = "/sources?scope=personal" if scope == "personal" else "/sources"
    return RedirectResponse(url=target, status_code=303)
