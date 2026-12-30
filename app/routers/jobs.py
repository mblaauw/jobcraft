"""routers jobs responsibilities extracted without route changes."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from urllib.parse import quote, unquote, urlencode, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    RedirectResponse,
)

from .. import (
    application_plan,
    applications,
    config,
    document_contact,
    document_edits,
    feedback,
    geo,
    insights,
    job_verdict,
    judgements,
    matching,
    notifications,
    paid_work,
    profile,
    ranking,
    reach,
    store,
    systemone,
    tasks,
    tenancy,
    vacancy_reader,
)
from ..ai_budget import budget_reached
from ..auth import require_user
from ..runtime import get_manager
from ..scoring import eligibility, reasons, wishes
from ..scoring.route import LABELS as ROUTE_LABELS
from ..store import catalogue
from ..util import LOCAL_TZ
from ..web import ai_available, templates
from ..web_helpers import _jobs_return_target, _with_done, refresh_travel_for_page
from ..workflows import _doc_status, _document_lock, enqueue_document
from ..workspace_paths import document_file
from . import job_list

log = logging.getLogger("jobcraft")

router = APIRouter(dependencies=[Depends(require_user)])


def _list_feedback() -> dict:
    """A manual refresh can beat the worker. Never rebuild voted texts on that read."""
    version = feedback.revision()
    owner = tenancy.user_id()
    if version != "0" and tasks.waiting("rerank", owner, f"rerank:{owner}"):
        cached = store.get_feedback_profile()
        if not isinstance(cached, dict) or cached.get("revision") != version:
            return {"pending": True}
    return feedback.load()


@router.get("/jobs", response_class=HTMLResponse)
def jobs_page(
    request: Request,
    status: str = "",
    q: str = "",
    source: str = "",
    within: str = "",
    stale: str = "",
    page: int = 1,
    per_page: int = 50,
    sort: str = "rank",
    remote: str = "",
    contract: str = "",
    salaris: str = "",
    dagen: str = "",
    uren: str = "",
    auto: str = "",
    ruimer: str = "",
):
    sort = sort if sort in ("rank", "newest") else "rank"
    remote = "remote" if remote == "remote" else ""
    auto = "1" if auto == "1" else ""
    contract = contract if contract in ("vast", "tijdelijk", "freelance") else ""
    salaris = "salaris" if salaris == "salaris" else ""
    dagen = dagen if dagen in ("1", "7", "30") else ""
    uren = uren if uren in ("tot24", "24-32", "32-40") else ""
    list_filters = {
        "ruimer": ruimer == "1",
        "remote": remote,
        "contract": contract,
        "salaris": salaris,
        "days": dagen,
        "hours": uren,
        "auto": auto,
    }
    stale_active = stale == "1"
    raw = store.meta_get("match_summary")
    summary = None
    if raw:
        try:
            summary = json.loads(raw)
        except ValueError:
            summary = None
    if summary and isinstance(summary.get("routes"), dict):
        summary["route_line"] = ", ".join(
            f"{count} {ROUTE_LABELS[key]}" for key, count in summary["routes"].items() if count and key in ROUTE_LABELS
        )
    refresh_travel_for_page()
    source_rows = store.list_sources()
    source_names = {row["id"]: row["name"] for row in source_rows}
    within_active = within != "0"  # reisbereik-filter staat standaard aan
    geo_home = geo.home()
    geo_home["configured"] = bool(
        (geo_home.get("lat") or geo_home.get("lon"))
        and geo.valid_coordinates(geo_home.get("lat") or 0, geo_home.get("lon") or 0)
    )
    shown = reach.from_query(request.query_params, geo_home)
    with catalogue.selection(q or None, source or None, stale_active, list_filters, reuse=True) as selected:
        per_status = selected.status_counts(shown["settings"])
        near = {key: count - far for key, (count, far) in per_status.items()}
        status_totals = near if within_active else {key: count for key, (count, _) in per_status.items()}
        excluded = 0
        if within_active:
            excluded = per_status.get(status, (0, 0))[1] if status else sum(far for _, far in per_status.values())
        total_filtered = status_totals.get(status, 0) if status else sum(status_totals.values())
        per_page = max(10, min(200, per_page))
        pages = max(1, (total_filtered + per_page - 1) // per_page)
        page = max(1, min(pages, page))
        rows = selected.page(per_page, (page - 1) * per_page, status, sort, shown["settings"] if within_active else False)
        reach_view = None
        if geo_home["configured"]:
            counts = selected.reach_counts(
                [shown["settings"] | reach.budgets(minutes, shown["modes"]) for minutes in reach.STOPS], status,
            )
            reach_view = reach.view(shown, counts, near.get(status, 0) if status else sum(near.values()))
    page_items = []
    preferences = profile.read_preferences()
    digest = matching.current_digest()
    signal_digest = systemone.signals_digest()
    for row in rows:
        item = ranking.for_display(row, digest, signal_digest)
        date = store.job_date(item)
        item["display_date"] = (
            date.astimezone(LOCAL_TZ).strftime("%d-%m-%Y") if date.year > 1 else ""
        )
        item["date_iso"] = date.date().isoformat() if date.year > 1 else ""
        item["source_name"] = (
            "Zelf toegevoegd"
            if (item["source_id"] or "").startswith("import:")
            else source_names.get(item["source_id"], item["source_id"] or "Onbekende bron")
        )
        item["travel"] = ranking.travel_of(item, shown["settings"])
        item["signals"] = ranking.signals_of(item)
        item["reason_line"] = reasons.reason_line(item, preferences)
        item["facts"] = reasons.facts(item)
        page_items.append(item)

    params = {
        "ruimer": "1" if ruimer == "1" else "",
        "status": status,
        "q": q,
        "source": source,
        "within": "1" if within_active else "0",
        "stale": "1" if stale_active else "",
        "sort": sort,
        "per_page": per_page,
        "remote": remote,
        "contract": contract,
        "salaris": salaris,
        "dagen": dagen,
        "uren": uren,
        "auto": auto,
    }
    if shown["changed"]:
        params |= {"reis": shown["minutes"], "met": ",".join(shown["modes"]) or "geen", "vanaf": shown["base"]}
    pager_base = "/jobs?" + urlencode(params)
    status_links, filter_chips = job_list.links(params, status_totals, source_names, within_active, stale_active)
    return_to = str(request.url.path)
    if request.url.query:
        return_to += f"?{request.url.query}"
    return templates.TemplateResponse(
        request,
        "jobs.html",
        {
            "jobs": page_items,
            "has_jobs": bool(rows) or store.has_jobs(),
            "status_filter": status,
            "query": q,
            "source_filter": source,
            "within": "1" if within_active else "0",
            "stale": "1" if stale_active else "0",
            "stale_active": stale_active,
            "wider_url": "/jobs?" + urlencode({**params, "ruimer": "1"}),
            "outside_url": "/jobs?" + urlencode({**params, "within": "0"}),
            "stale_url": "/jobs?" + urlencode({**params, "stale": "1"}),
            "status_links": status_links,
            "filter_chips": filter_chips,
            "reset_url": "/jobs?"
            + urlencode({"status": status, "sort": sort, "per_page": per_page}),
            "reach": reach_view,
            "reach_reset_url": "/jobs?" + urlencode({key: value for key, value in params.items() if key not in reach.LIST_PARAMS}),
            "reach_modes": reach.MODES,
            "reach_stops": reach.STOPS,
            "sort": sort,
            "list_filters": params,
            "has_limits": any(eligibility.limits(preferences)),
            "excluded": excluded,
            "page": page,
            "pages": pages,
            "per_page": per_page,
            "total_filtered": total_filtered,
            "pager_base": pager_base,
            "sources": source_rows,
            "scan_status": store.meta_get("scan_status", "idle"),
            "match_status": store.meta_get("match_status", "idle"),
            "match_summary": summary,
            "feedback": _list_feedback(),
            "geo_home": geo_home,
            "queue": ranking.queue_depth(digest, compute=False),
            "return_to": return_to,
            "welcome": request.query_params.get("welkom") == "1",
            "aside": request.query_params.get("apart") == "1",
            "new_match_total": notifications.badge_count(),
        },
    )


@router.post("/jobs/match")
def jobs_match_route(url: str = Form("/jobs", alias="next")):
    if profile.needs_start():
        return RedirectResponse(url="/start", status_code=303)
    get_manager()
    owner = tenancy.user_id()
    tasks.enqueue("match", owner=owner, dedupe_key=f"match:{owner}")
    return RedirectResponse(url=_jobs_return_target(url), status_code=303)


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: int, return_to: str = ""):
    job = store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="unknown job")
    store.count_event("jobs_opened")
    doc_status = _doc_status(job_id)
    doc_status_recent = False
    if doc_status.get("state") == "done" and doc_status.get("finished_at"):
        try:
            finished = datetime.fromisoformat(doc_status["finished_at"])
            doc_status_recent = (datetime.now(UTC) - finished).total_seconds() < 600
        except (TypeError, ValueError):
            doc_status_recent = False
    item = ranking.for_display(job)
    travel = geo.assess(
        item.get("location"),
        item.get("lat"),
        item.get("lon"),
        description=item.get("description"),
        title=item.get("title"),
    )
    signals = ranking.signals_of(item)
    # No address in the link (back from the studio, after an action): the list this person last came from.
    list_return = _jobs_return_target(return_to or unquote(request.cookies.get("jobs_return", "")))
    if list_return != "/#vijf" and urlsplit(list_return).path not in ("/jobs", "/sollicitaties"):
        list_return = "/jobs"
    detail_return = f"/jobs/{job_id}?" + urlencode({"return_to": list_return})
    vacancy_reader.request(item)
    text = item["search_text"] or ""
    missing = []
    if not item["company"]:
        missing.append("werkgever")
    if not item["location"]:
        missing.append("locatie")
    if eligibility.overlapping_hours(item["hours"], text, None, None) is None:
        missing.append("uren per week")
    if wishes.monthly_salary(text, include_starting=True) is None:
        missing.append("maandsalaris")
    page = templates.TemplateResponse(
        request,
        "job_detail.html",
        {
            "job": item,
            "missing_fields": missing,
            "original": catalogue.web_link(item.get("url"), item.get("source_id")),
            "alternatives": catalogue.alternate_postings(item),
            **job_verdict.context(item),
            "signals": signals,
            "documents": store.list_documents(job_id),
            "rewrite": paid_work.rewrite_status(job_id, request.query_params.get("rewrite", "")),
            "doc_error": request.query_params.get("doc_error", ""),
            "doc_status": doc_status,
            "doc_status_recent": doc_status_recent,
            "has_plan": application_plan.load(job_id) is not None,
            "ai_limited": ai_available() and budget_reached(),
            "travel": travel,
            "list_return": list_return,
            "detail_return": detail_return,
            "facts": reasons.facts(item),
            "vacancy": vacancy_reader.view(item),
            **document_edits.detail_context(store.list_documents(job_id)),
            **insights.context(job, request.query_params.get("inzicht_fout", "")),
        },
    )
    page.set_cookie("jobs_return", quote(list_return, safe=""), max_age=6 * 3600, httponly=True, samesite="lax", path="/jobs",
                    secure=config.cookie_secure())
    return page


@router.post("/jobs/{job_id}/documents")
def job_document(job_id: int, kind: str = Form(...), url: str = Form("", alias="next")):
    if profile.needs_start():
        raise HTTPException(status_code=409, detail="Vul eerst je profiel aan.")
    job = store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="unknown job")
    get_manager()
    if kind not in ("resume", "motivatie"):
        raise HTTPException(status_code=400, detail="unknown document kind")
    target = _jobs_return_target(url)
    if urlsplit(target).path != f"/jobs/{job_id}":
        target = f"/jobs/{job_id}"
    target = urlsplit(target)._replace(fragment="documenten").geturl()
    with _document_lock:
        if _doc_status(job_id).get("state") == "running":
            return RedirectResponse(url=target, status_code=303)
        enqueue_document(job_id, kind)
    return RedirectResponse(url=target, status_code=303)


@router.get("/jobs/{job_id}/documents/{document_id}/{fmt}")
def download_document(request: Request, job_id: int, document_id: int, fmt: str, inline: int = 0, checked: str = ""):
    document = store.get_document(document_id)
    if not document or document["job_id"] != job_id:
        raise HTTPException(status_code=404, detail="unknown document")
    if fmt not in ("pdf", "docx") or (inline and fmt != "pdf"):
        raise HTTPException(status_code=404, detail="unknown document format")
    relative = document["pdf_path"] if fmt == "pdf" else document["docx_path"]
    if not relative:
        raise HTTPException(status_code=404, detail="format not available")
    path = document_file(relative, fmt)
    if path is None:
        raise HTTPException(status_code=404, detail="file missing")
    if not inline and checked != str(document_id):
        return templates.TemplateResponse(
            request, "document_check.html",
            {"document": document, "fmt": fmt, **document_contact.export_check(document)},
        )
    media = (
        "application/pdf"
        if fmt == "pdf"
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    return FileResponse(
        path,
        media_type=media,
        filename=path.name,
        content_disposition_type="inline" if inline else "attachment",
    )


@router.post("/jobs/{job_id}/vote")
def job_vote(job_id: int, vote: str = Form(...), url: str = Form("/jobs", alias="next")):
    value = {"up": 1, "down": -1, "clear": 0}.get(vote)
    if value is None:
        raise HTTPException(status_code=400, detail="unknown vote")
    if not judgements.vote_on(job_id, value):
        raise HTTPException(status_code=404, detail="unknown job")
    return RedirectResponse(url=_with_done(_jobs_return_target(url), job_id, vote), status_code=303)


@router.post("/jobs/{job_id}/status")
def job_status(job_id: int, status: str = Form(...), url: str = Form("/jobs", alias="next")):
    if status not in ("new", "ignored", *applications.STATUSES):
        raise HTTPException(status_code=400, detail="unknown status")
    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")
    target = _with_done(_jobs_return_target(url), job_id, status)
    if status == "applied" and url == f"/sollicitaties#sollicitatie-{job_id}":
        if job["status"] in applications.SENT:
            return RedirectResponse(url=url, status_code=303)
        target = url
    if job["status"] in applications.SENT and status in ("new", "saved", "ignored"):
        # A sent application moves on Sollicitaties only: a stray key or click on a list row
        # must not take an interview off the board and reset its dates.
        return RedirectResponse(url=_jobs_return_target(url), status_code=303)
    store.update_job_status(job_id, status)
    applications.record_status(job_id, status)  # the board counts days from here
    ranking.after_vote(job_id)  # saved and ignored teach the ranking as much as a vote
    return RedirectResponse(url=target, status_code=303)
