"""Rules scoring plus LLM verdicts for job matching."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from . import (
    ai_budget,
    decision_batch,
    feedback,
    geo,
    llm,
    profile,
    ranking,
    standards,
    store,
    systemone,
    tasks,
)
from .ai_budget import (
    DENOMINATOR,
    BudgetExceeded,
    budget_reached,
    display_limits,
    record_result,
    round_cost,
)
from .config import number
from .llm_client import LLMAuthError, LLMRateLimited, LLMSchemaError
from .llm_schemas import Verdict
from .scoring import digests

# Bump when the matcher prompt or its instructions change: cached verdicts must
# not survive a prompt change even when preferences and vacancy text are equal.
from .scoring.digests import VERDICT_PROMPT_VERSION as VERDICT_PROMPT_VERSION
from .scoring.digests import job_match_digest
from .scoring.route import shortlist
from .scoring.rules import (
    _row_get,
    rule_score,
)
from .scoring.rules import hard_filter_keywords as hard_filter_keywords
from .store.job_walk import matching_batches
from .util import now_local, parse_json_object

PROFILE_PROMPT_LIMIT = 4000


class InvalidVerdict(ValueError):
    """The matcher returned an answer that does not fit the verdict schema."""


def _parse_verdict(text: str) -> dict:
    verdict = Verdict.model_validate(parse_json_object(text))
    return {**verdict.model_dump(), "why": verdict.why.strip()}


def verdict_prompt(job, preferences: dict, profile_md: str) -> str:
    travel = geo.assess(
        _row_get(job, "location"),
        _row_get(job, "lat"),
        _row_get(job, "lon"),
        description=_row_get(job, "description"),
        title=_row_get(job, "title"),
    )
    vacancy_standards = standards.standards_block(
        ("vacature-analyse",), heading="## Vacature-analyse (verplichte velden)"
    )
    standards_part = f"{vacancy_standards}\n\n" if vacancy_standards else ""
    origin = ("Bron: Zelf toegevoegd" if (job["source_id"] or "").lower().startswith("import:") else
              f"Bron: {job['source_id']}\nURL: {job['url']}")
    distance = f" · afstand ~{travel['distance_km']} km" if travel.get("distance_km") is not None else ""
    return (
        "Beoordeel deze vacature voor deze gebruiker.\n\n"
        "## Voorkeuren (JSON)\n"
        f"{json.dumps(profile.public_preferences(preferences), ensure_ascii=False)}\n\n"
        "## Profiel (samenvatting)\n"
        f"{profile_md[:PROFILE_PROMPT_LIMIT]}\n\n"
        "## Reistijd vanaf de woonplaats in de voorkeuren (schatting)\n"
        f"{travel['label']}{distance}\n\n"
        f"{standards_part}"
        "## Vacature\n"
        f"Titel: {job['title']}\n"
        f"Organisatie: {job['company'] or 'onbekend'}\n"
        f"Locatie: {_row_get(job, 'location') or 'onbekend'}\n"
        f"Uren: {_row_get(job, 'hours') or 'onbekend'}\n"
        f"{origin}\n\n"
        f"{job['description'][:8000]}\n\n"
        "Antwoord met alleen de gevraagde JSON."
    )


def current_digest(preferences: dict | None = None, profile_excerpt: str | None = None) -> str:
    """Verdict cache key: what the prompt reads from the preferences, the public profile and
    the prompt version.

    Feedback is deliberately absent: votes rerank deterministically and never
    invalidate an expensive verdict.
    """
    return digests.current_digest(preferences, profile_excerpt, prompt_version=VERDICT_PROMPT_VERSION)


FAILED_KEY = "verdict_failed"


def _failed_today() -> set[int]:
    """Vacancies whose full assessment failed today; they get another try tomorrow."""
    try:
        stored = json.loads(store.meta_get(FAILED_KEY) or "{}")
    except ValueError:
        return set()
    return set(stored.get("ids") or []) if stored.get("day") == now_local().date().isoformat() else set()


def _ask_system_one(job, state: str, questions: dict) -> dict:
    data, usage, _latency = systemone.decide(state, questions=questions)
    record_result(usage, "systemone", "jev")
    answers = data.get("answers") if isinstance(data, dict) else None
    if not isinstance(answers, dict):
        raise systemone.SystemOneError("Ongeldig antwoord")
    return {k: v for k, v in answers.items() if k in questions and isinstance(v, dict)}


def _systemone_calls_left() -> int:
    """Some providers report no price for these calls, so also cap them by count."""
    daily_limit = display_limits().decisions
    return max(0, daily_limit - store.daily_usage_calls("systemone"))


def can_afford_system_one() -> bool:
    return systemone.enabled() and _systemone_calls_left() > 0 and not budget_reached(jev=True)


def _ranked_with_facts():
    for batch in matching_batches(ranked=True):
        shared = store.load_job_facts([row["id"] for row in batch])
        for job in batch:
            yield job, shared.get(job["id"])


def _system_one_round(preferences, feedback_data, digest_base, summary, incomplete=None, deferred=None) -> str:
    return decision_batch.run(
        _ranked_with_facts(), preferences, feedback_data, digest_base, summary, incomplete,
        ask_one=_ask_system_one, calls_remaining=_systemone_calls_left, deferred=deferred,
    )


def signal_one(
    job,
    preferences: dict | None = None,
    feedback_data: dict | None = None,
    digest_base: str | None = None,
) -> dict | None:
    """Jev for one vacancy, now: shared facts when known, then the personal fit.

    None when Jev is off or the daily calls are spent; the caller then judges as before.
    """
    if not systemone.enabled():
        return None
    calls_left = _systemone_calls_left()
    preferences = preferences if preferences is not None else profile.read_preferences()
    feedback_data = feedback_data if feedback_data is not None else feedback.load()
    digest_base = digest_base or current_digest(preferences)
    excerpt = profile.read_public_excerpt(4000)
    questions = systemone.questions_for(preferences)
    fact_key = systemone.facts_key(job)
    known = store.get_job_facts(job["id"])
    facts = known["answers"] if known and known.get("key") == fact_key else None
    if (facts is None) + 1 > calls_left:
        return None
    signal_digest = systemone.signals_digest(excerpt, preferences=preferences, questions=questions)

    def still_needed() -> bool:
        return signal_digest == systemone.signals_digest() and decision_batch.dispatchable(job, digest_base)

    try:
        with ai_budget.while_current(still_needed):
            if facts is None:
                if budget_reached(jev=True) or not still_needed():
                    return None
                facts = _ask_system_one(job, systemone.compose_facts_state(job), systemone.facts_questions())
                store.save_job_facts(job["id"], fact_key, facts)
            if budget_reached(jev=True) or not _systemone_calls_left():
                return None
            if not still_needed():
                return None
            answers = {k: v for k, v in facts.items() if k not in systemone.PERSONAL_IDS}
            answers.update(
                _ask_system_one(
                    job,
                    systemone.compose_state(job, excerpt, preferences=preferences),
                    systemone.personal_questions(questions),
                )
            )
    except ai_budget.RequestCancelled:
        return None
    signals = systemone.signals_from_answers(answers, questions)
    raw = json.dumps(signals, ensure_ascii=False)
    rank, _ = ranking.rank_for({**job, "typed_signals": raw}, preferences, feedback_data, signals, digest_base)
    store.update_job_signals(
        job["id"],
        rank,
        raw,
        systemone.job_signals_key(job, signal_digest),
        float(signals["confidence"]),
        expected_vote=int(job["vote"] or 0),
    )
    return signals


def judge(mgr, job, preferences, profile_md, feedback_data, digest_base) -> float | None:
    """One full LLM verdict, or None when the queued request no longer applies."""
    job = ranking.for_display(job, digest_base, systemone.signals_digest(profile_md, preferences=preferences))
    digest = job_match_digest(digest_base, job)
    base, notes = rule_score(job, preferences, feedback_data)
    prompt = verdict_prompt(job, preferences, profile_md)

    def still_needed() -> bool:
        return digest_base == current_digest() and decision_batch.dispatchable(job, digest_base)

    if not still_needed():
        return None
    try:
        with ai_budget.while_current(still_needed):
            text, usage = mgr.generate(prompt, agent="matcher")
    except ai_budget.RequestCancelled:
        return None
    # A completed paid call must be accounted for even when its answer
    # cannot be parsed. Record before validating the provider text.
    record_result(usage, "matching", "matcher")
    try:
        verdict = _parse_verdict(text)
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
        raise InvalidVerdict("Invalid matcher verdict") from exc
    reason = json.dumps({
        "why": verdict["why"], "concerns": verdict["concerns"],
        "questions_for_employer": verdict["questions_for_employer"],
        "rule_score": round(base, 1), "rule_notes": notes, "signals": ranking.signals_of(job),
    }, ensure_ascii=False)
    store.update_job_match(job["id"], float(verdict["score"]), reason, digest)
    return float(verdict["score"])


_fresh_empty: ContextVar[set[int] | None] = ContextVar("fresh_empty_facts", default=None)


@contextmanager
def matching_task() -> Iterator[None]:
    """All automatic rounds of one worker task share one deferral window."""
    token = _fresh_empty.set(set())
    try:
        yield
    finally:
        _fresh_empty.reset(token)


def match_jobs(mgr: llm.ServerManager | None, limit: int | None = None) -> dict:
    """Report all ledger charges, including incomplete responses and retries."""
    with round_cost() as total:
        summary = _match_jobs(mgr, limit)
    summary["cost_usd"] = total.money / DENOMINATOR
    return summary


def _match_jobs(mgr: llm.ServerManager | None, limit: int | None = None) -> dict:
    limit = limit or number("MATCH_BATCH")
    preferences = profile.read_preferences()
    profile_md = profile.read_public_excerpt(PROFILE_PROMPT_LIMIT * 2)
    feedback_data = feedback.load()
    digest_base = current_digest(preferences, profile_md)
    summary: dict = {
        "matched": 0,
        "failed": 0,
        "signals": 0,
        "escalated": 0,
        "sampled": 0,
        "errors": [],
    }

    # Stage 1 — System One gate: shared job facts once, personal fit only where it counts.
    # Batches keep going while the best-ranked vacancies still wait and the day's calls
    # allow, so a scan that brings in thousands does not leave the top of the list unassessed.
    if systemone.enabled():
        incomplete: set[int] = set()
        deferred = _fresh_empty.get()
        if deferred is None:
            deferred = set()  # a standalone match_jobs call may still run multiple batches
        for _ in range(max(1, number("SYSTEMONE_ROUNDS"))):
            before = summary["signals"]
            with geo.remembered_home():  # read once per batch; it was read again for every vacancy
                outcome = _system_one_round(preferences, feedback_data, digest_base, summary, incomplete, deferred)
            if outcome != "spent" or summary["signals"] == before or _systemone_calls_left() <= 0:
                break  # covered, failed, a batch that answered nothing, or the day's calls are spent

    # Stages 2 and 3 — deterministic ranking, then LLM only where the route says so: promising and uncertain jobs, plus a
    # small sample of sure fits inside the same batch, so the calibration stays honest.
    # Without a configured model the verdicts simply wait; nothing has failed.
    available = mgr is not None and getattr(mgr, "client", True) is not None
    candidates, sample = [], []
    failed_today = _failed_today()
    if available and not summary.get("budget_reached"):
        # Only the paid lane needs an intermediate rank. The closing pass always
        # publishes the full deterministic scores and route counts.
        ranking.rerank_all(preferences, feedback_data, digest_base, route=False)
        decided = shortlist(
            ranking.routed(digest_base, preferences, feedback_data), limit + len(failed_today),
            ranking.read_thresholds().sample,
        )
        sample = [
            job
            for job in ranking.calibration_sample(digest_base, preferences, feedback_data, decided)
            if job["id"] not in failed_today
        ][:limit]
        # Not the ones that already failed today: the best-ranked vacancy whose answer cannot
        # be read would otherwise be bought again at the top of every round.
        candidates = [
            job
            for job in ranking.escalation_candidates(
                digest_base, limit + len(failed_today), preferences, feedback_data, decided
            )
            if job["id"] not in failed_today
        ][: max(0, limit - len(sample))]
    for index, job in enumerate([*candidates, *sample]):
        if tasks.stopping():
            raise tasks.Interrupted("De beoordeling is onderbroken door een herstart.")
        if budget_reached():
            summary["budget_reached"] = True
            break
        lane = "escalated" if index < len(candidates) else "sampled"
        summary[lane] += 1
        try:
            with decision_batch.assessment_lock(job["id"]):
                score = judge(mgr, job, preferences, profile_md, feedback_data, digest_base)
            if score is None:
                summary[lane] -= 1  # Skipped before dispatch, so no attempt to report.
                continue
            summary["matched"] += 1
        except BudgetExceeded:
            summary["budget_reached"] = True
            break
        except (LLMAuthError, LLMRateLimited) as exc:
            # A refused key or a rate limit meets every next vacancy too: stop instead of paying to hear it again.
            summary["failed"] += 1
            summary["errors"].append(f"job {job['id']}: {type(exc).__name__}")
            summary["refused"] = True  # the task must not start the next round either
            break
        except Exception as exc:
            summary["failed"] += 1
            summary["errors"].append(f"job {job['id']}: {type(exc).__name__}")
            if isinstance(exc, LLMSchemaError) and exc.usage:
                record_result(exc.usage, "matching", "matcher")
            if isinstance(exc, LLMSchemaError | InvalidVerdict):
                # An answer that cannot be read is this vacancy's problem. An expired key, a
                # rate limit or a timeout is not: those vacancies must be tried again at once.
                failed_today.add(job["id"])
                store.meta_set(FAILED_KEY, json.dumps({"day": now_local().date().isoformat(), "ids": sorted(failed_today)[-200:]}))

    # Blend the new LLM verdicts into the deterministic rank, then report where things stand.
    # Wishes and votes can change while a round runs: the order written last must follow the current ones.
    preferences, feedback_data = profile.read_preferences(), feedback.load()
    digest_base = current_digest(preferences, profile.read_public_excerpt(PROFILE_PROMPT_LIMIT * 2))
    ranking.rerank_all(preferences, feedback_data, digest_base)
    summary["remaining"] = ranking.queue_depth(digest_base)
    summary["routes"] = ranking.route_counts(digest_base)
    return summary
