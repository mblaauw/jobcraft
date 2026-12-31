"""workflows responsibilities extracted without route changes."""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime

from . import (
    application_plan,
    applications,
    career_position,  # noqa: F401  (registers its task)
    config,
    cv_ai,  # noqa: F401  (registers its tasks)
    cv_model,
    digest,
    document_pipeline,
    feedback,
    insights,  # noqa: F401  (registers its task)
    job_index,
    job_verdict,  # noqa: F401  (registers its task)
    matching,
    notifications,
    paid_work,  # noqa: F401  (registers its tasks)
    profile,
    profile_sections,
    ranking,
    runtime,
    sources,
    store,
    tasks,
    tenancy,
    vacancy_reader,  # noqa: F401  (registers its task)
)
from .ai_budget import budget_reached as _budget_reached
from .ai_budget import record_result
from .config import env, number
from .llm_client import LLMAuthError, LLMRateLimited
from .runtime import get_manager

log = logging.getLogger("jobcraft")

_document_lock = threading.Lock()


def _run_scan() -> dict | tasks.Failed:
    store.meta_set("scan_status", "running")
    try:
        summary = sources.scan()
        feedback.refresh_document_frequency()
        _refresh_index()
        store.meta_set("scan_summary", json.dumps(summary, ensure_ascii=False))
        result: dict | tasks.Failed = summary
        failed = len(summary.get("errors", []))
        if failed:
            partial = bool(summary.get("new") or summary.get("updated")) or any(
                item.get("status") == "ok" for item in summary.get("sources", {}).values()
            )
            message = "Niet alle bronnen konden worden opgehaald." if partial else "Ophalen is mislukt."
            store.meta_set("scan_status", "error: partial" if partial else f"error: {message}")
            result = tasks.Failed(message, {
                "partial": partial, "failed": failed,
                "new": summary.get("new", 0), "updated": summary.get("updated", 0),
            })
            if not partial:
                return result
        else:
            store.meta_set("scan_status", "done")
        if env("MATCH_AFTER_SCAN") != "0":
            for owner in store.active_owners_with_profile():
                tasks.enqueue("match", owner=owner, dedupe_key=f"match:{owner}", follow=True, active_only=True)
        return result
    except tasks.Interrupted:  # not a failure: the round goes back in the queue once
        store.meta_set("scan_status", "interrupted")
        raise
    except Exception:
        log.exception("scan failed")
        store.meta_set("scan_status", "error: Ophalen is mislukt.")
        raise


def _refresh_index() -> int:
    """New vacancies get their meaning vector before anyone's ranking runs; never fails a scan."""
    try:
        return job_index.refresh()
    except Exception:
        log.exception("vacancy index failed")
        return 0


@tasks.handler("index")
def _task_index(task):
    """At worker start: build or complete the index, then re-rank everyone with it."""
    if task["owner"] is not None:
        raise RuntimeError("index tasks must be shared")
    # A scan can tolerate an unavailable index. Here rebuilding it is the entire task.
    if job_index.refresh():
        for owner in store.active_owners_with_profile():
            tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True, active_only=True)
    return {}


def _refresh_notifications() -> None:
    """Assessments are already saved here, so a notification problem must not fail them."""
    try:
        notifications.refresh()
    except Exception:
        log.exception("match notifications failed")


@matching.matching_task()
def _run_match() -> tasks.Failed | None:
    """Work through the queue in a few rounds, stopping at the budget or without progress."""
    store.meta_set("match_status", "running")
    try:
        summary: dict = {}
        status = "done"
        for _ in range(max(1, number("MATCH_AUTO_ROUNDS"))):
            if _budget_reached() and not matching.can_afford_system_one():
                status = "budget"
                if not summary:
                    ranking.rerank_all()  # free, and the page says the order was updated: new wishes and votes still count
                break
            current = matching.match_jobs(runtime.manager)
            for key in ("matched", "failed", "signals", "escalated", "sampled", "cost_usd"):
                summary[key] = summary.get(key, 0) + current.get(key, 0)
            summary["errors"] = [*summary.get("errors", []), *current.get("errors", [])]
            summary["remaining"] = current.get("remaining", 0)
            summary["routes"] = current.get("routes") or summary.get("routes") or {}
            if current.get("budget_reached"):
                status = "budget"
                break
            if current.get("refused"):
                break
            if current.get("incomplete_fit") or not (current.get("matched") or current.get("signals")):
                break
        if summary:
            summary["finished_at"] = datetime.now(UTC).isoformat()
            store.meta_set("match_summary", json.dumps(summary, ensure_ascii=False))
            if summary.get("failed"):
                partial = bool(summary["matched"] or summary["signals"])
                count = summary["failed"]
                message = "1 beoordeling mislukt" if count == 1 else f"{count} beoordelingen mislukt"
                store.meta_set("match_status", "error: partial" if partial else f"error: {message}")
                _refresh_notifications()
                return tasks.Failed(message, {
                    "partial": partial, "matched": summary["matched"], "signals": summary["signals"],
                    "failed": count,
                })
        store.meta_set("match_status", status)
        _refresh_notifications()
    except tasks.Interrupted:
        store.meta_set("match_status", "interrupted")
        raise
    except Exception:
        log.exception("matching failed")
        message = "Het beoordelen van de vacatures is mislukt."
        store.meta_set("match_status", f"error: {message}")
        return tasks.Failed(message)
    return None


DOC_STALE_SECONDS = 15 * 60
AI_LIMIT = "Je daglimiet voor AI is bereikt. Morgen kan het weer."


def enqueue_document(job_id: int, kind: str) -> None:
    """The worker must never see a queued status without the task that owns it."""
    owner = tenancy.user_id()
    now = datetime.now(UTC).isoformat()
    status = {"state": "running", "kind": kind, "stage": "queued", "started_at": now, "updated_at": now}
    tasks.enqueue(
        "document", owner=owner, payload={"job_id": job_id, "kind": kind},
        dedupe_key=f"document:{owner}:{job_id}:{kind}",
        pending={f"doc_status:{job_id}": json.dumps(status)},
    )
    store.count_event("documents_requested")


def _doc_status(job_id: int) -> dict:
    """A task that went silent long ago must not lock a page forever."""
    raw = store.meta_get(f"doc_status:{job_id}")
    if not raw:
        return {}
    try:
        status = json.loads(raw)
    except ValueError:
        return {}
    if status.get("state") == "running":
        try:
            stamp = status.get("updated_at") or status.get("started_at") or ""
            age = (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds()
        except ValueError:
            age = DOC_STALE_SECONDS + 1  # no moment at all: nothing ever picked this up
        # Quiet for long, but still in the queue behind other work of this account: it will
        # run, and "probeer het opnieuw" would have someone start it a second time.
        owner = tenancy.user_id()
        if age > DOC_STALE_SECONDS and not tasks.waiting("document", owner, f"document:{owner}:{job_id}:"):
            return {"state": "error", "kind": status.get("kind"), "started_at": stamp, "error": "Dit duurde te lang. Probeer het opnieuw."}
    return status


def _run_document(job_id: int, kind: str) -> tasks.Failed | None:
    """kind: plan, both, resume or motivatie. The stage tells the page where the work is."""
    key = f"doc_status:{job_id}"
    started = _doc_status(job_id).get("started_at") or datetime.now(UTC).isoformat()

    def emit(stage: str) -> None:
        store.meta_set(
            key,
            json.dumps(
                {
                    "state": "running",
                    "kind": kind,
                    "stage": stage,
                    "started_at": started,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            ),
        )

    try:
        if _budget_reached():
            store.meta_set(key, json.dumps({"state": "error", "kind": kind, "error": AI_LIMIT, "started_at": started}))
            return tasks.Failed(AI_LIMIT)
        vacancy = store.get_job(job_id)
        if not vacancy:
            raise RuntimeError("vacature niet gevonden")
        job = dict(vacancy)
        mgr = get_manager()
        version = None
        if kind == "plan":
            application_plan.make(mgr, job, emit)
            # A user can apply or hide the job while research is in progress.
            if latest := store.get_job(job_id):
                applications.on_the_list(dict(latest))
        elif kind.startswith("tone:"):
            _tone, tone, document_id = kind.split(":")
            row = store.get_document(int(document_id))
            if not row or row["job_id"] != job_id:
                raise RuntimeError("document niet gevonden")
            meta = json.loads(row["meta_json"])
            emit("write")
            version = document_pipeline.retone(mgr, job, row["kind"], meta["content"], meta, tone)["version"]
        else:
            version = document_pipeline.create_all(
                mgr, job, ("resume", "motivatie") if kind == "both" else (kind,), emit
            )
        store.meta_set(
            key,
            json.dumps(
                {
                    "state": "done",
                    "kind": kind,
                    "version": version,
                    "finished_at": datetime.now(UTC).isoformat(),
                }
            ),
        )
    except Exception as exc:
        log.exception("document generation failed")
        doing = "maken van je plan" if kind == "plan" else "schrijven"
        message = f"Er ging iets mis bij het {doing}. Probeer het opnieuw."
        retry = {}
        if isinstance(exc, LLMAuthError | LLMRateLimited):
            message = "De AI-dienst is nu niet bereikbaar. Probeer het later opnieuw."
        elif isinstance(exc, document_pipeline.Partly):
            names = {"resume": "cv", "motivatie": "brief"}
            message = (
                f"Je {names[exc.done[0]]} is gemaakt en staat klaar, je {names[exc.failed[0]]} is niet gelukt. "
                f"Probeer het opnieuw: dan schrijven we alleen nog je {names[exc.failed[0]]}."
            )
            retry = {"retry": exc.failed[0]}  # what is there is not written, and paid for, twice
        store.meta_set(key, json.dumps({"state": "error", "kind": kind, "error": message, "started_at": started,
                                       "finished_at": datetime.now(UTC).isoformat(), **retry}))
        return tasks.Failed(message, {"partial": True, **retry} if retry else None)
    return None


PROPOSAL_STALE = "Je profiel, voorkeuren of antwoorden zijn gewijzigd. Maak een nieuw voorstel."
PROPOSAL_AUTH = "De AI is nu niet bereikbaar: de toegang is geweigerd. Wie deze installatie beheert, kan dat herstellen."


def proposal_failure(status: str) -> str:
    """Older records can contain raw provider diagnostics. Only display known messages."""
    reason = status.removeprefix("error: ")
    return reason if reason in (AI_LIMIT, PROPOSAL_AUTH, PROPOSAL_STALE) else ""


def _run_bootstrap() -> tasks.Failed | None:
    from . import profile_drafts
    from .workspace_edits import editing

    try:
        if _budget_reached():
            store.meta_set("bootstrap_status", f"error: {AI_LIMIT}")
            return tasks.Failed(AI_LIMIT)
        mgr = get_manager()
        with editing():
            if profile.pending_draft():
                store.meta_set("bootstrap_status", "ready")
                return None
            source = profile_drafts.source()
            full = store.meta_get("consolidation_full", "0") == "1"
            incremental_ready = (
                profile.profile_exists() and store.meta_get("answer_log_offset") is not None
            )
            effective_full = full or not incremental_ready
            prompt = profile.build_consolidation_prompt(full=effective_full)
        text, usage = mgr.generate(prompt, agent=config.AGENT_WRITER)
        record_result(usage, "consolidation", "writer")
        # Provider diagnostics follow ai_log's opt-in and retention policy.
        data = profile.parse_consolidation(text)
        if cv_model.load() is not None:  # Mijn cv owns these parts; a proposal that forgets one must not empty it
            data["profile_md"] = profile_sections.keeping(data["profile_md"], profile.read_profile(), cv_model.SECTIONS)
        with editing():
            if not profile.pending_draft():
                profile.save_draft(
                    data["profile_md"],
                    data["preferences"],
                    {"mode": "full" if effective_full else "incremental", "usage": usage},
                    source=source,
                )
            store.meta_set("bootstrap_status", "ready")
        log.info("consolidation draft ready")
    except profile_drafts.StaleDraft:
        message = PROPOSAL_STALE
        store.meta_set("bootstrap_status", f"error: {message}")
        return tasks.Failed(message)
    except Exception as exc:
        # Validation errors can include the applicant's entire reply.
        log.error("consolidation failed (%s)", type(exc).__name__)
        message = "Het profielvoorstel kon niet worden gemaakt. Probeer het opnieuw."
        if isinstance(exc, LLMAuthError):
            # Not everyone who asks can change the key; the log names it for whoever runs the server.
            log.error("the provider refuses LLM_API_KEY: renew it and restart")
            message = PROPOSAL_AUTH
        store.meta_set("bootstrap_status", f"error: {message}")
        return tasks.Failed(message)
    return None


@tasks.handler("digest")
def _task_digest(task):
    tenancy.require_owner(task)
    return {"result": digest.send_if_due()}


@tasks.handler("rerank")
def _task_rerank(task):
    tenancy.require_owner(task)
    ranking.rerank_all()


@tasks.handler("match")
def _task_match(task):
    tenancy.require_owner(task)
    return _run_match()


@tasks.handler("consolidate")
def _task_consolidate(task):
    tenancy.require_owner(task)
    return _run_bootstrap()


@tasks.handler("document")
def _task_document(task):
    tenancy.require_owner(task)
    payload = json.loads(task["payload_json"])
    return _run_document(int(payload["job_id"]), str(payload["kind"]))


@tasks.handler("scan")
def _task_scan(task):
    if task["owner"] is not None:
        raise RuntimeError("scan tasks must be shared")
    return _run_scan()
