"""Admin: select models and inspect AI call metadata and opt-in diagnostics."""

from __future__ import annotations

import time
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import ai_budget, ai_log, auth, config, model_routes, runtime, store, tenancy
from ..auth.users import _list_users
from ..llm_client import LLMError
from ..submitted_form import SubmittedForm
from ..web import templates

router = APIRouter(dependencies=[Depends(auth.require_admin)])
LOG_PAGE_SIZE = 15


def readable(call: dict, viewer: str) -> dict:
    """Prompts hold someone's CV text: an admin reads their own here, others only on the server."""
    if call.get("owner") == viewer:
        return call
    return {key: value for key, value in call.items() if key not in ("input", "output", "ref", "error")}


def _account_names() -> dict[str, str]:
    return {row["id"]: row["username"] for row in _list_users()}


@router.get("/admin/ai", response_class=HTMLResponse)
def ai_page(request: Request):
    agent = request.query_params.get("taak", "")
    owner = request.query_params.get("account", "")
    model = request.query_params.get("model", "")
    tab = request.query_params.get("tab") or ("logboek" if agent or owner or model else "modellen")
    if tab not in ("modellen", "gebruik", "logboek"):
        tab = "modellen"
    names = _account_names() if tab == "logboek" else {}
    if owner and owner not in names:
        owner = ""
    raw_page = request.query_params.get("pagina", "")
    page = max(1, int(raw_page)) if raw_page.isdecimal() and len(raw_page) < 7 else 1
    start = (page - 1) * LOG_PAGE_SIZE
    calls = []
    if tab == "logboek":
        calls = ai_log.recent(start + LOG_PAGE_SIZE + 1, agent=agent, owner=owner, model=model)[start:]
    filters = {k: v for k, v in {"taak": agent, "account": owner, "model": model}.items() if v}

    def log_url(number: int) -> str:
        return "?" + urlencode({"tab": "logboek", **filters, "pagina": number})

    chosen = model_routes.routes()
    thinking = model_routes.reasoning_routes()
    overview = store.usage_overview() if tab != "logboek" else {"kinds": []}
    roles = {
        role: {
            "id": role,
            "label": label,
            "about": about,
            "chosen": chosen.get(role, ""),
            "default": config.role_model(role),
            "reasoning": thinking.get(role, ""),
            # Only a default set in the environment is worth naming; otherwise the model decides.
            "reasoning_default": model_routes.REASONING.get(config.role_reasoning(role) or "-", ""),
        }
        for role, label, about in model_routes.ROLES
    }
    return templates.TemplateResponse(
        request,
        "admin_ai.html",
        {
            "tab": tab,
            "page": page,
            "previous": log_url(page - 1) if page > 1 else "",
            "following": log_url(page + 1) if len(calls) > LOG_PAGE_SIZE else "",
            "overview": overview,
            "llm_bound": ai_budget.configured(),
            "probe_ready": ai_budget.configured() and not ai_budget.budget_reached() and bool(getattr(runtime.manager, "client", None)),
            "jev_bound": ai_budget.configured(jev=True),
            "priced": any(row["cost"] for row in overview["kinds"]),
            "token_limit": ai_budget.display_limits().tokens,
            "stages": [{"label": label, "roles": [roles[role] for role in ids]} for label, ids in model_routes.STAGES],
            "available": model_routes.available_models() if tab == "modellen" and ai_budget.configured() else [],
            "reasoning_options": model_routes.REASONING,
            "calls": calls[:LOG_PAGE_SIZE],
            "labels": {role: label for role, label, _about in model_routes.ROLES} | {"systemone": "Snelle beoordeling (Jev)"},
            "names": names,
            "retention": ai_log._retention_days(),
            "log_content": ai_log.content_enabled(),
            "filter_agent": agent,
            "filter_owner": owner,
            "filter_model": model,
            "notice": request.query_params.get("melding", ""),
            "failed": request.query_params.get("fout", ""),
        },
    )


@router.post("/admin/ai/modellen")
def save_models(request: Request, form: SubmittedForm):
    thinking = {role: str(form.get(f"reasoning_{role}") or "").strip() for role, _label, _about in model_routes.ROLES}
    if any(value not in model_routes.REASONING for value in thinking.values()):
        return RedirectResponse(url="/admin/ai?fout=Kies+een+van+de+aangeboden+denkstanden.", status_code=303)
    try:
        model_routes.save({role: str(form.get(f"model_{role}") or "") for role, _label, _about in model_routes.ROLES})
    except ValueError:
        return RedirectResponse(url="/admin/ai?fout=Een+modelnaam+bevat+ongeldige+tekens.", status_code=303)
    model_routes.save_reasoning(thinking)
    return RedirectResponse(url="/admin/ai?melding=Modelkeuze+opgeslagen.", status_code=303)


@router.post("/admin/ai/test")
def test_model(role: str = Form("")):
    """One tiny call, so a typo or a closed model shows here and not on someone's application."""
    if role not in {item[0] for item in model_routes.ROLES}:
        raise HTTPException(status_code=400, detail="unknown task")
    if not ai_budget.configured() or ai_budget.budget_reached():
        return RedirectResponse(url="/admin/ai?fout=Controleer+de+AI-limieten+voor+deze+test.", status_code=303)
    try:
        manager = runtime.get_manager()
    except runtime.AIUnavailable:
        return RedirectResponse(url="/admin/ai?fout=De+AI-dienst+is+niet+beschikbaar.", status_code=303)
    model = model_routes.model_for(role)
    started = time.monotonic()
    try:
        response = manager._logged_complete(
            role,
            [{"role": "user", "content": "Antwoord met alleen het woord OK."}],
            model=model,
            ref="admin-test",
        )
        if response.text.strip().casefold() != "ok":
            raise LLMError("Modeltest gaf geen bevestiging.")
    except (LLMError, AttributeError, ai_budget.BudgetExceeded):
        return RedirectResponse(
            url="/admin/ai?" + urlencode({"fout": f"{model} werkt niet. Controleer de modelkeuze en je AI-limiet."}),
            status_code=303,
        )
    seconds = time.monotonic() - started
    return RedirectResponse(url="/admin/ai?" + urlencode({"melding": f"{model} werkt ({seconds:.1f} s)."}), status_code=303)


@router.get("/admin/ai/log/{owner}/{day}/{offset}", response_class=HTMLResponse)
def ai_call(request: Request, owner: str, day: str, offset: int):
    call = ai_log.read(owner, day, offset)
    if not call:
        raise HTTPException(status_code=404, detail="unknown call")
    return templates.TemplateResponse(
        request,
        "admin_ai_call.html",
        {
            "call": readable(call, tenancy.user_id()),
            "has_content": "input" in call or "output" in call,
            "own": owner == tenancy.user_id(),
            "day": day,
            "account": _account_names().get(owner, owner),
            "label": {role: label for role, label, _about in model_routes.ROLES}.get(call.get("agent") or "", call.get("agent")),
        },
    )
