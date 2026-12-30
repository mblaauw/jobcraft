"""routers sources responsibilities extracted without route changes."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    RedirectResponse,
)

from .. import (
    auth,
    scheduler,
    source_policy,
    sources,
    store,
    tasks,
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
def source_toggle(request: Request, source_id: str):
    auth.require_admin(request)
    known = {source["id"]: source for source in sources.load_sources()}
    source = known.get(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="unknown source")
    current = bool(source.get("enabled", True))
    if not sources.set_enabled(source_id, not current):
        raise HTTPException(status_code=500, detail="could not update sources.yaml")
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
def source_preference(source_id: str, enabled: str = Form("1")):
    known = {source["id"] for source in sources.load_sources()}
    if source_id not in known:
        raise HTTPException(status_code=404, detail="unknown source")
    store.set_user_source(source_id, enabled == "1")
    return RedirectResponse(url="/sources", status_code=303)
