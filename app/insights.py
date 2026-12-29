"""Paid, on request only: skills gap and interview preparation per vacancy.

Both run in the background, so nobody stares at a page that seems to hang.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime

from . import profile, runtime, store, tasks, tenancy
from .ai_budget import budget_reached as _budget_reached
from .ai_budget import record_result
from .util import now_iso, parse_json_object

log = logging.getLogger("jobcraft")

KINDS = {"gap": "job_gap", "prep": "job_prep"}
STATUS_PREFIX = "insight_status:"
FAILURES = {
    "gap": "De vergelijking met je profiel is niet gelukt.",
    "prep": "De voorbereiding van je gesprek is niet gelukt.",
}
PROBLEMS = {
    "ai": "De AI-dienst is nu niet beschikbaar. Probeer het later opnieuw.",
    "budget": "Je daglimiet voor AI is bereikt. Morgen kan het weer.",
}


def _key(kind: str, job_id: int) -> str:
    return f"insight:{kind}:{job_id}"


def _status_key(kind: str, job_id: int) -> str:
    return f"{STATUS_PREFIX}{kind}:{job_id}"


def _set_status(kind: str, job_id: int, state: str, **extra) -> None:
    stamp = datetime.now(UTC).isoformat()
    store.meta_set(_status_key(kind, job_id), json.dumps({"state": state, "updated_at": stamp, **extra}))


def status(kind: str, job_id: int) -> dict:
    """A slow request stays visible as long as its exact task is active."""
    try:
        data = json.loads(store.meta_get(_status_key(kind, job_id)) or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    if data.get("state") == "running":
        owner = tenancy.user_id()
        task = tasks.latest("insight", owner=owner, key=f"insight:{owner}:{kind}:{job_id}")
        if not task or task["status"] not in ("queued", "running"):
            return {"state": "error"}
    return data


def request(kind: str, job) -> str:
    """Empty when queued or already there; otherwise a key of PROBLEMS."""
    if load(kind, job) is not None or status(kind, job["id"]).get("state") == "running":
        return ""
    if getattr(runtime.manager, "client", None) is None:
        return "ai"
    if _budget_reached():
        return "budget"
    owner = tenancy.user_id()
    tasks.enqueue(
        "insight",
        owner=owner,
        payload={"job_id": job["id"], "kind": kind},
        pending={_status_key(kind, job["id"]): json.dumps({"state": "running", "updated_at": now_iso()})},
        dedupe_key=f"insight:{owner}:{kind}:{job['id']}",
    )
    return ""


def context(job, problem: str = "") -> dict:
    """Everything the job page needs: results, what is running and what went wrong."""
    mark_seen(job["id"])
    found = {kind: load(kind, job) for kind in KINDS}
    states = {kind: ({"state": "done"} if found[kind] else status(kind, job["id"])) for kind in KINDS}
    for kind, state in states.items():
        if not found[kind] and state.get("state") == "done":
            states[kind] = {"state": "stale"}
    reason, _, attempted = problem.partition("-")
    messages = {}
    for kind, state in states.items():
        refused = attempted == kind and reason in PROBLEMS and not found[kind] and state.get("state") != "running"
        if refused or state.get("state") == "error":
            messages[kind] = FAILURES[kind]
            if getattr(runtime.manager, "client", None) is None:
                messages[kind] += " " + PROBLEMS["ai"]
            elif _budget_reached():
                messages[kind] += " " + PROBLEMS["budget"]
    return {**found, "insight_state": states, "insight_problem": messages}


def mark_seen(job_id: int) -> None:
    for kind in KINDS:
        data = status(kind, job_id)
        if data.get("state") in ("done", "error") and not data.get("seen"):
            store.meta_set(_status_key(kind, job_id), json.dumps({**data, "seen": True}))


def load(kind: str, job) -> dict | None:
    """Only reuse results generated for the current vacancy and public profile."""
    raw = store.meta_get(_key(kind, job["id"]))
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("content_hash") != job["content_hash"]:
        return None
    return data if data.get("input_hash") == _input_hash(_prompt(job)) else None


def _clean(kind: str, data: dict) -> dict:
    if kind == "gap":
        missing = [
            {"requirement": str(item.get("requirement") or ""), "how": str(item.get("how") or "")}
            for item in data.get("missing") or []
            if isinstance(item, dict) and item.get("requirement")
        ]
        return {"have": [str(item) for item in data.get("have") or []][:8], "missing": missing[:6]}
    questions = [
        {"question": str(item.get("question") or ""), "angle": str(item.get("angle") or "")}
        for item in data.get("questions") or []
        if isinstance(item, dict) and item.get("question")
    ]
    return {"questions": questions[:6], "ask_them": [str(i) for i in data.get("ask_them") or []][:3]}


def _prompt(job) -> str:
    return (
        "## Profiel\n"
        f"{profile.read_public_excerpt(6000) or '(nog leeg)'}\n\n"
        "## Vacature\n"
        f"Titel: {job['title']}\nOrganisatie: {job['company'] or 'onbekend'}\n\n"
        f"{(job['description'] or '')[:8000]}\n\nAntwoord met alleen de gevraagde JSON."
    )


def _input_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode()).hexdigest()


def generate(kind: str, job) -> dict | None:
    """Returns None when the AI is unavailable, the budget is spent or the answer is unusable."""
    manager = runtime.manager
    if kind not in KINDS or manager is None or manager.client is None or _budget_reached():
        return None
    prompt = _prompt(job)
    try:
        text, usage = manager.generate(prompt, agent=KINDS[kind])
        record_result(usage, "insight", KINDS[kind])
        result = _clean(kind, parse_json_object(text))
    except Exception:
        log.exception("insight %s failed", kind)
        return None
    # Hash the exact input sent, even if the user edits their profile during the call.
    result.update(content_hash=job["content_hash"], input_hash=_input_hash(prompt), created_at=now_iso())
    store.meta_set(_key(kind, job["id"]), json.dumps(result, ensure_ascii=False))
    return result


@tasks.handler("insight")
def _task(task):
    tenancy.require_owner(task)
    payload = json.loads(task["payload_json"])
    kind, job_id = str(payload["kind"]), int(payload["job_id"])
    job = store.get_job(job_id)
    result = generate(kind, job) if job else None
    if result is None:
        _set_status(kind, job_id, "error")
        return tasks.Failed(FAILURES[kind])
    _set_status(kind, job_id, "done", finished_at=datetime.now(UTC).isoformat())
    return {}
