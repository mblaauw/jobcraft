"""Bounded System One decisions. Publish in rank order and keep the provider calls separate."""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import islice
from weakref import WeakValueDictionary

from . import ai_budget, geo, profile, ranking, store, systemone, tasks, tenancy
from .ai_budget import BudgetExceeded, budget_reached
from .config import number
from .scoring import eligibility
from .scoring.digests import vacancy_inputs

SYSTEMONE_PARALLEL = 6

# The single worker can run an on-demand verdict alongside a matching round.
# Only in-flight jobs keep a lock. Votes never wait on provider work.
_locks: WeakValueDictionary[int, threading.Lock] = WeakValueDictionary()
_guard = threading.Lock()


def assessment_lock(job_id: int) -> threading.Lock:
    with _guard:
        return _locks.setdefault(job_id, threading.Lock())


def current_for_dispatch(job, digest: str, *, fit_key: str | None = None) -> sqlite3.Row | None:
    """A queued snapshot may have been voted on, withdrawn, edited or assessed."""
    current = store.get_job(job["id"], for_matching=True)
    if current is None or current["vote"] or current["status"] in ranking.HANDLED_STATUSES:
        return None
    preferences = profile.read_preferences()
    if eligibility.conflicts(current, preferences) and store.meta_get(f"verdict_wanted:{current['id']}") != "1":
        return None
    if geo.too_far(ranking.travel_of(current, preferences.get("home"), persist=False)):
        return None
    if vacancy_inputs(current, verdict=True) != vacancy_inputs(job, verdict=True):
        return None
    if fit_key and current["signals_key"] == fit_key and (ranking.signals_of(current) or {}).get("fit") is not None:
        return None
    return None if ranking.verdict_is_fresh(current, digest) else current


def dispatchable(job, digest: str, *, fit_key: str | None = None) -> bool:
    return current_for_dispatch(job, digest, fit_key=fit_key) is not None


def _pending_decisions(ranked, preferences, signal_digest, fit_top, incomplete, deferred):
    """Keep the ranked walk lazy. A later wave observes the results of earlier ones."""
    position = 0
    for job, known in ranked:
        if eligibility.conflicts(job, preferences) or ranking.excluded_from_matching(job):
            continue
        position += 1
        key = systemone.job_signals_key(job, signal_digest)
        fact_key = systemone.facts_key(job)
        facts = known["answers"] if known and known.get("key") == fact_key else None
        if incomplete and job["id"] in incomplete:
            continue  # no second paid attempt within the same match run
        current_fit = job["signals_key"] == key
        current_facts = job["signals_key"] == f"facts:{fact_key}"
        saved = (ranking.signals_of(job) or {}) if current_fit or current_facts else {}
        if not facts and saved.get("noul"):
            old = systemone.facts_from_signals(saved)
            if old:
                store.save_job_facts(job["id"], fact_key, old)
                facts = old
        has_fit = current_fit and saved.get("fit") is not None
        wants_fit = position <= fit_top and not has_fit
        retry = (facts == {} and not known.get("retried") and job["id"] not in deferred
                 and not (job["source_id"] or "").lower().startswith("import:"))
        if has_fit or (current_facts and not wants_fit and facts is not None):
            # Another account may have filled in the missing facts since our last pass.
            refresh = facts and known and known.get("retried") and not saved.get("noul")
            if not retry and not refresh:
                continue
        yield job, key, fact_key, facts, wants_fit, retry


def run(
    ranked, preferences, feedback_data, digest_base, summary, incomplete, *, ask_one, calls_remaining, deferred=None
) -> str:
    """Spend one batch of the daily calls on the most promising jobs first.

    Facts are shared across accounts, with one later retry for an empty answer. The
    personal fit is only asked for the jobs ranked highest for this account. Returns
    "covered" when every job above the fit line has its answer, "spent" when the batch
    ran out, "budget" for the shared cap and "failed" on repeated errors.
    """
    excerpt = profile.read_public_excerpt(4000)
    questions = systemone.questions_for(preferences)
    batch = number("SYSTEMONE_BATCH")
    calls_left = max(0, min(batch, calls_remaining()))
    fit_top = number("SYSTEMONE_FIT_TOP")
    top_waiting = False

    ranking.rerank_all(preferences, feedback_data, digest_base, route=False)
    signal_digest = systemone.signals_digest(excerpt, preferences=preferences, questions=questions)
    consecutive_failures = 0
    deferred = set() if deferred is None else deferred
    pending = _pending_decisions(ranked, preferences, signal_digest, fit_top, incomplete, deferred)
    slots = threading.Lock()
    stopped = threading.Event()

    def ask(job, state, questions, *, retry_key=None):
        nonlocal calls_left
        if tasks.stopping():
            raise tasks.Interrupted("De beoordeling is onderbroken door een herstart.")
        # The wave already fits the batch count. The transport still reserves
        # each real charge atomically against concurrent work and the daily cap.
        if stopped.is_set() or budget_reached(jev=True) or not calls_remaining():
            raise BudgetExceeded()
        try:
            def still_needed() -> bool:
                return signal_digest == systemone.signals_digest() and dispatchable(
                    job, digest_base, fit_key=None if retry_key else systemone.job_signals_key(job, signal_digest)
                )

            if retry_key and (not still_needed() or not store.claim_fact_retry(job["id"], retry_key)):
                raise ai_budget.RequestCancelled()
            with slots:
                calls_left -= 1
            with ai_budget.while_current(still_needed):
                try:
                    return ask_one(job, state, questions)
                except (ai_budget.AdmissionDenied, ai_budget.RequestCancelled):
                    # Settlement errors and lost replies must never free a paid retry.
                    if retry_key:
                        store.release_fact_retry(job["id"], retry_key)
                    raise
        except (systemone.SystemOneUnavailable, BudgetExceeded, tasks.Interrupted):
            stopped.set()
            raise

    def assess(item, ask_fit, retry=False):
        job, key, fact_key, facts, _, _ = item
        saved = ranking.signals_of(job) if job["signals_key"] == key else None
        preserve = saved and saved.get("fit") is not None
        if not dispatchable(job, digest_base, fit_key=None if preserve else key):
            return None
        if retry:
            facts = ask(job, systemone.compose_facts_state(job), systemone.facts_questions(), retry_key=fact_key)
            store.save_job_facts(job["id"], fact_key, facts)
        elif facts is None:
            # Another account or an individual request may have just paid for them.
            known = store.get_job_facts(job["id"])
            if known and known.get("key") == fact_key:
                facts = known["answers"]
            else:
                facts = ask(job, systemone.compose_facts_state(job), systemone.facts_questions())
                store.save_job_facts(job["id"], fact_key, facts)
                if not facts:
                    deferred.add(job["id"])
        answers = {k: v for k, v in facts.items() if k not in systemone.PERSONAL_IDS}
        if ask_fit:
            if signal_digest != systemone.signals_digest() or not dispatchable(job, digest_base, fit_key=key):
                return None
            answers.update(ask(
                job, systemone.compose_state(job, excerpt, preferences=preferences),
                systemone.personal_questions(questions),
            ))
        return answers, key if ask_fit or preserve else f"facts:{fact_key}"

    def publish(job, key, answers, new_key):
        signals = systemone.signals_from_answers(answers, questions)
        if new_key == key and signals["fit"] is None and job["signals_key"] == key:
            saved = ranking.signals_of(job) or {}
            if saved.get("fit") is not None:
                signals = {**saved, "noul": signals["noul"], "facts_confidence": signals["facts_confidence"]}
        if new_key == key and signals["fit"] is None:
            # Retain the actual personal question key, even for a partial
            # answer. Only an answer with a score satisfies the fit gate.
            if incomplete is not None:
                incomplete.add(job["id"])
            summary["failed"] = summary.get("failed", 0) + 1
            summary["errors"].append(f"job {job['id']} systemone: ontbrekende score")
            summary["incomplete_fit"] = True
        raw = json.dumps(signals, ensure_ascii=False)
        rank, _ = ranking.rank_for({**job, "typed_signals": raw}, preferences, feedback_data, signals, digest_base)
        store.update_job_signals(
            job["id"], rank, raw, new_key, float(signals["confidence"]),
            expected_vote=int(job["vote"] or 0),
        )

    # Try the highest ranked job first. A broken provider must not receive a
    # whole wave of calls before we have seen even one successful answer.
    width = 1
    with ExitStack() as locks, ThreadPoolExecutor(max_workers=SYSTEMONE_PARALLEL) as pool:
        while True:
            if tasks.stopping():
                raise tasks.Interrupted("De beoordeling is onderbroken door een herstart.")
            # At most two calls per job (facts then fit). If only one slot
            # remains it belongs to the first eligible request in rank order.
            size = min(width, max(1, calls_left // 2)) if calls_left else 100
            wave = list(islice(pending, size))
            if not wave:
                break
            # Hold through publication so a waiting task observes the result.
            # Acquire in id order across owners regardless of personal ranking.
            if calls_left:
                for job_id in sorted({item[0]["id"] for item in wave}):
                    locks.enter_context(assessment_lock(job_id))
            work = []
            available = calls_left
            for item in wave:
                job, key, _fact_key, facts, wants_fit, retry = item
                if not available:
                    top_waiting |= wants_fit
                    if retry or facts is None or (wants_fit and ranking.signals_of(job)):
                        continue
                ask_fit = wants_fit and available > int(facts is None)
                top_waiting |= wants_fit and not ask_fit
                # A lone slot belongs to an outstanding personal fit before an optional retry.
                retry = retry and available > int(ask_fit)
                needed = facts is None or ask_fit or retry
                result = pool.submit(tenancy.capture(assess), item, ask_fit, retry) if needed else None
                work.append((item, result))
            outcome = ""
            for item, result in work:
                job, key, *_ = item
                try:
                    assessment = result.result() if result else assess(item, False)
                    if assessment is None:
                        continue
                    publish(job, key, *assessment)
                    if result:
                        summary["signals"] += 1
                    consecutive_failures = 0
                    if incomplete and len(incomplete) >= 3:
                        outcome = "failed"
                except ai_budget.RequestCancelled:
                    continue
                except tasks.Interrupted:
                    stopped.set()
                    raise
                except BudgetExceeded:
                    if not outcome:
                        outcome = "budget" if budget_reached(jev=True) else "spent"
                        summary["budget_reached"] = budget_reached()
                except Exception as exc:
                    if incomplete is not None:
                        incomplete.add(job["id"])
                    summary["incomplete_fit"] = True
                    summary["failed"] = summary.get("failed", 0) + 1
                    summary["errors"].append(f"job {job['id']} systemone: {type(exc).__name__}")
                    consecutive_failures += 1
                    if isinstance(exc, systemone.SystemOneUnavailable):
                        outcome = "failed"
                    elif consecutive_failures == 3:
                        summary["errors"].append("systemone gestopt na 3 opeenvolgende fouten")
                        outcome = "failed"
            locks.close()
            if outcome:
                return outcome
            if summary["signals"] and not consecutive_failures and not summary.get("incomplete_fit"):
                width = SYSTEMONE_PARALLEL
    return "spent" if top_waiting else "covered"
