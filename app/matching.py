"""Rules scoring plus LLM verdicts for job matching."""

from __future__ import annotations

import json
import os

from . import feedback, geo, llm, profile, ranking, standards, store, systemone
from .ai_budget import BudgetExceeded, budget_reached, display_limits, record_result
from .llm_client import LLMSchemaError
from .scoring import digests, eligibility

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
    data = parse_json_object(text)
    score = data.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        raise ValueError("matcher score missing or not numeric")
    return {
        "score": max(0, min(100, float(score))),
        "why": str(data.get("why") or "").strip(),
        "concerns": [str(x) for x in (data.get("concerns") or [])][:8],
        "questions_for_employer": [str(x) for x in (data.get("questions_for_employer") or [])][:6],
    }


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


def _system_one_round(preferences, feedback_data, digest_base, summary, incomplete=None) -> str:
    """Spend one batch of the daily calls on the most promising jobs first.

    Facts about a vacancy are asked once for all accounts and survive profile edits; the
    personal fit is only asked for the jobs ranked highest for this account. Returns
    "covered" when every job above the fit line has its answer, "spent" when the batch
    ran out, "budget" for the shared cap and "failed" on repeated errors.
    """
    excerpt = profile.read_public_excerpt(4000)
    questions = systemone.questions_for(preferences)
    batch = int(os.environ.get("SYSTEMONE_BATCH", "40"))
    calls_left = min(batch, _systemone_calls_left())
    fit_top = int(os.environ.get("SYSTEMONE_FIT_TOP", "200"))
    top_waiting = False

    ranking.rerank_all(preferences, feedback_data, digest_base, route=False)
    signal_digest = systemone.signals_digest(excerpt, preferences=preferences, questions=questions)
    consecutive_failures = 0
    position = 0
    for job, known in _ranked_with_facts():
        if eligibility.conflicts(job, preferences) or ranking.excluded_from_matching(job):
            continue
        position += 1
        key = systemone.job_signals_key(job, signal_digest)
        fact_key = systemone.facts_key(job)
        facts = known["answers"] if known and known.get("key") == fact_key else None
        if incomplete and job["id"] in incomplete:
            continue  # no second paid attempt within the same match run
        if job["signals_key"] == key:
            saved = ranking.signals_of(job) or {}
            if facts is None:  # A combined answer from before facts were shared.
                old = systemone.facts_from_signals(saved)
                if old:
                    store.save_job_facts(job["id"], fact_key, old)
                    facts = old
            if saved.get("fit") is not None:
                continue
        wants_fit = position <= fit_top
        if facts is not None and not wants_fit and job["signals_key"] == f"facts:{fact_key}":
            continue
        needed = (facts is None) + (wants_fit and bool(calls_left))
        if wants_fit and calls_left <= 0:
            top_waiting = True  # the batch ran out above the fit line: another batch is worth it
        if facts is None and calls_left <= 0:
            continue
        if wants_fit and calls_left <= 0 and ranking.signals_of(job):
            # Out of calls: the last answer, fit included, is better than facts alone.
            continue
        try:
            if facts is None:
                if budget_reached(jev=True):
                    summary["budget_reached"] = budget_reached()
                    return "budget"
                if not _systemone_calls_left():
                    return "spent"
                # Even a timeout or malformed response may already have cost money.
                calls_left -= 1
                facts = _ask_system_one(
                    job, systemone.compose_facts_state(job), systemone.facts_questions()
                )
                store.save_job_facts(job["id"], fact_key, facts)
            answers = {k: v for k, v in facts.items() if k not in systemone.PERSONAL_IDS}
            new_key = f"facts:{fact_key}"
            if wants_fit and calls_left > 0:
                if budget_reached(jev=True):
                    summary["budget_reached"] = budget_reached()
                    return "budget"
                if not _systemone_calls_left():
                    return "spent"
                calls_left -= 1
                answers.update(
                    _ask_system_one(
                        job,
                        systemone.compose_state(job, excerpt, preferences=preferences),
                        systemone.personal_questions(questions),
                    )
                )
                new_key = key
            signals = systemone.signals_from_answers(answers, questions)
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
            if needed:
                summary["signals"] += 1
            if incomplete and len(incomplete) >= 3:
                return "failed"  # stop paying a provider that is returning unusable scores
            consecutive_failures = 0
        except BudgetExceeded:
            return "spent"
        except Exception as exc:
            if incomplete is not None:
                incomplete.add(job["id"])
            summary["incomplete_fit"] = True
            summary["failed"] = summary.get("failed", 0) + 1
            summary["errors"].append(f"job {job['id']} systemone: {type(exc).__name__}")
            consecutive_failures += 1
            if consecutive_failures >= 3:
                summary["errors"].append("systemone gestopt na 3 opeenvolgende fouten")
                return "failed"
    return "spent" if top_waiting else "covered"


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
    if facts is None:
        if budget_reached(jev=True):
            return None
        facts = _ask_system_one(job, systemone.compose_facts_state(job), systemone.facts_questions())
        store.save_job_facts(job["id"], fact_key, facts)
    if budget_reached(jev=True) or not _systemone_calls_left():
        return None
    answers = {k: v for k, v in facts.items() if k not in systemone.PERSONAL_IDS}
    answers.update(
        _ask_system_one(
            job,
            systemone.compose_state(job, excerpt, preferences=preferences),
            systemone.personal_questions(questions),
        )
    )
    signals = systemone.signals_from_answers(answers, questions)
    raw = json.dumps(signals, ensure_ascii=False)
    rank, _ = ranking.rank_for({**job, "typed_signals": raw}, preferences, feedback_data, signals, digest_base)
    store.update_job_signals(
        job["id"],
        rank,
        raw,
        systemone.signals_key(job, excerpt, preferences=preferences, questions=questions),
        float(signals["confidence"]),
        expected_vote=int(job["vote"] or 0),
    )
    return signals


def judge(mgr, job, preferences, profile_md, feedback_data, digest_base, summary=None) -> float:
    """One full LLM verdict, stored on the job; returns its score."""
    job = ranking.for_display(job, digest_base, systemone.signals_digest(profile_md, preferences=preferences))
    digest = job_match_digest(digest_base, job)
    base, notes = rule_score(job, preferences, feedback_data)
    text, usage = mgr.generate(verdict_prompt(job, preferences, profile_md), agent="matcher")
    # A completed paid call must be accounted for even when its answer
    # cannot be parsed. Record before validating the provider text.
    if summary is not None:
        summary["cost_usd"] += float(usage.get("cost_usd") or 0.0)
    record_result(usage, "matching", "matcher")
    try:
        verdict = _parse_verdict(text)
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        raise InvalidVerdict("Invalid matcher verdict") from exc
    reason = json.dumps({
        "why": verdict["why"], "concerns": verdict["concerns"],
        "questions_for_employer": verdict["questions_for_employer"],
        "rule_score": round(base, 1), "rule_notes": notes, "signals": ranking.signals_of(job),
    }, ensure_ascii=False)
    store.update_job_match(job["id"], float(verdict["score"]), reason, digest)
    return float(verdict["score"])


def match_jobs(mgr: llm.ServerManager, limit: int | None = None) -> dict:
    limit = limit or int(os.environ.get("MATCH_BATCH", "12"))
    preferences = profile.read_preferences()
    profile_md = profile.read_public_excerpt(PROFILE_PROMPT_LIMIT * 2)
    feedback_data = feedback.load()
    digest_base = current_digest(preferences, profile_md)
    summary = {
        "matched": 0,
        "failed": 0,
        "cost_usd": 0.0,
        "signals": 0,
        "escalated": 0,
        "sampled": 0,
        "errors": [],
    }

    # Stage 1 — System One gate: shared job facts once, personal fit only where it counts.
    # Batches keep going while the best-ranked vacancies still wait and the day's calls
    # allow, so a scan that brings in thousands does not leave the top of the list unassessed.
    if systemone.enabled():
        incomplete = set()
        for _ in range(max(1, int(os.environ.get("SYSTEMONE_ROUNDS", "20")))):
            before = summary["signals"]
            with geo.remembered_home():  # read once per batch; it was read again for every vacancy
                outcome = _system_one_round(preferences, feedback_data, digest_base, summary, incomplete)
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
        if budget_reached():
            summary["budget_reached"] = True
            break
        summary["escalated" if index < len(candidates) else "sampled"] += 1
        try:
            judge(mgr, job, preferences, profile_md, feedback_data, digest_base, summary)
            summary["matched"] += 1
        except BudgetExceeded:
            summary["budget_reached"] = True
            break
        except Exception as exc:
            summary["failed"] += 1
            summary["errors"].append(f"job {job['id']}: {type(exc).__name__}")
            if isinstance(exc, LLMSchemaError | InvalidVerdict):
                # An answer that cannot be read is this vacancy's problem. An expired key, a
                # rate limit or a timeout is not: those vacancies must be tried again at once.
                failed_today.add(job["id"])
                store.meta_set(FAILED_KEY, json.dumps({"day": now_local().date().isoformat(), "ids": sorted(failed_today)[-200:]}))

    # Blend the new LLM verdicts into the deterministic rank, then report where things stand.
    ranking.rerank_all(preferences, feedback_data, digest_base)
    summary["remaining"] = ranking.queue_depth(digest_base)
    summary["routes"] = ranking.route_counts(digest_base)
    return summary
