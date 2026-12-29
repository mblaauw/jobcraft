"""Deterministic ranking on top of the rule score, System One signals and votes.

A vote changes the deterministic score immediately. The worker applies feedback
and semantic neighbours across large catalogues. Provider verdicts stay cached.
"""

from __future__ import annotations

import json

from . import feedback, job_index, memory, profile, store, systemone, tasks, taste, tenancy
from . import geo as geo
from .contracts import JobRow, RankDetail
from .scoring import eligibility
from .scoring.digests import current_digest as _current_digest
from .scoring.freshness import (
    calibrated_fit,
    current_signals,
    fit_calibration,
    rank_marker,
    signals_current,
    verdict_is_fresh,
)
from .scoring.freshness import effective_fit as effective_fit
from .scoring.freshness import for_display as for_display
from .scoring.route import (
    HANDLED_STATUSES,
    OUTCOMES,
    Route,
    RouteSummary,
    Thresholds,
    read_thresholds,
)
from .scoring.route import route as _route
from .scoring.rules import Facts, _row_get, facts, rule_score
from .scoring.signals import batch_travel, prepare_travel
from .scoring.signals import excluded_from_matching as excluded_from_matching
from .scoring.signals import refresh_travel as refresh_travel
from .scoring.signals import signals_of as signals_of
from .scoring.signals import travel_of as travel_of
from .scoring.weights import blend, read_weights
from .store import job_state
from .store.job_walk import matching_batches, ranking_inputs, save_rank_markers

PARTS_KEY = "rank_parts"


def rank_for(
    job: JobRow,
    preferences: dict,
    feedback_data: dict,
    signals: dict | None = None,
    digest: str | None = None,
    calibration: tuple[float, float] = (1.0, 0.0),
    taste_score: float | None = None,
    weights=None,
    known: Facts | None = None,
) -> tuple[float, RankDetail]:
    # Hard-filter rules also read typed_signals. Discard old facts together with old fit.
    if signals is None and _row_get(job, "typed_signals"):
        job = {**job, "typed_signals": None}
    rule, notes = rule_score(job, preferences, feedback_data, known)
    fit = calibrated_fit(signals, calibration)
    llm = None
    if digest is not None and verdict_is_fresh(job, digest):
        llm = float(job["match_score"])
    rank = blend(rule, fit, llm, taste_score, int(_row_get(job, "vote") or 0), weights)
    return rank, {
        "rule": round(rule, 1),
        "fit": fit,
        "llm": llm,
        "taste": taste_score,
        "notes": notes,
    }


def immediate_score(job) -> float:
    """Provisional score from this row alone. Only the worker compares the full catalogue."""
    prefs = profile.read_preferences()
    signals = current_signals(job, systemone.signals_digest(preferences=prefs)) if job["typed_signals"] else None
    digest = _current_digest(prefs) if job["match_score"] is not None else None
    score, _ = rank_for(job, prefs, {}, signals, digest)
    return score


def after_vote(job_id: int, *, full_pass_here: bool = False) -> None:
    """Reblend small selections immediately. Workers routing on fresh rank pass ``full_pass_here``."""
    revision = feedback.revision()
    if not full_pass_here and job_state.large_catalogue(store.WEB_WALK_LIMIT):
        job = store.get_job(job_id)
        if job:
            store.set_rank_scores({job_id: immediate_score(job)}, revision=revision)
            owner = tenancy.user_id()
            tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True)
        return
    try:
        parts = {int(key): value for key, value in json.loads(store.meta_get(PARTS_KEY) or "{}").items()}
    except ValueError:
        parts = {}
    if job_id not in parts:
        if full_pass_here:
            rerank_all()
            return
        owner = tenancy.user_id()
        tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True)
        if not parts:
            return
    digest = _current_digest()
    local = store.meta_get("rank_has_taste") == "0" and job_index.load() is None
    jobs = [row for row in store.light_job_states(changed=job_id if local else None) if row["id"] in parts]
    prefs = profile.read_preferences()
    signal_digest = systemone.signals_digest(preferences=prefs)
    tastes = taste.scores(jobs, prefs, lambda job: verdict_is_fresh(job, digest), full_pass_here)
    weights = read_weights()
    scores = {}
    markers = {}
    verified = dict(store.meta_like("clean_rank:"))
    pending = False
    for job in jobs:
        rule, fit, llm = parts[job["id"]]
        old_verdict = job["match_score"] is not None and not verdict_is_fresh(job, digest)
        old_signals = job["signals_key"] and not signals_current(job, signal_digest)
        llm = None if old_verdict else job["match_score"]
        if old_signals or not job["signals_key"]:
            fit = None
        score = blend(rule, fit, llm, tastes.get(job["id"]), int(_row_get(job, "vote") or 0), weights)
        if old_signals or old_verdict:
            # Even the rule may contain a penalty derived from stale signals.
            # Only carry forward a marker that a full pass already verified.
            known = verified.get(f"clean_rank:{job['id']}")
            if job["rank_score"] is None or known != rank_marker(job, job["rank_score"], digest, signal_digest):
                pending = True
                continue
            markers[job["id"]] = rank_marker(job, score, digest, signal_digest)
        if score != job["rank_score"]:
            scores[job["id"]] = score
    if not store.set_rank_scores(scores, revision=revision):
        return
    save_rank_markers(markers)
    if pending and job_id in parts:
        owner = tenancy.user_id()
        tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True)


def _update_part(job_id: int, column: int, value: float | None, rule: float | None = None) -> None:
    try:
        parts = json.loads(store.meta_get(PARTS_KEY) or "{}")
    except ValueError:
        return
    if str(job_id) in parts:
        if rule is not None:
            parts[str(job_id)][0] = round(rule, 1)
        parts[str(job_id)][column] = value
        store.meta_set(PARTS_KEY, json.dumps(parts, separators=(",", ":")))


def after_signals(job_id: int, signals: dict) -> None:
    """A fresh quick assessment joins the stored parts before the worker routes."""
    try:
        stored = json.loads(store.meta_get("fit_calibration") or "{}")
        calibration = (float(stored.get("slope", 1.0)), float(stored.get("intercept", 0.0)))
    except (ValueError, TypeError):
        calibration = (1.0, 0.0)
    job, prefs = store.get_job(job_id), profile.read_preferences()
    if job is not None and current_signals(job, systemone.signals_digest(preferences=prefs)) == signals:
        rule, _ = rule_score(job, prefs, feedback.load())
        _update_part(job_id, 1, calibrated_fit(signals, calibration), rule)
    after_vote(job_id, full_pass_here=True)


def after_verdict(job_id: int, score: float) -> None:
    _update_part(job_id, 2, score)
    after_vote(job_id, full_pass_here=True)


def rerank_all(
    preferences: dict | None = None,
    feedback_data: dict | None = None,
    digest: str | None = None,
    limit: int | None = None,
    route: bool = True,
) -> int:
    """Rank every live vacancy. ``limit`` keeps a pass inside a web request small, and a
    caller that routes itself right after passes ``route=False`` to skip route aggregation."""
    if tenancy.user_id() != tenancy.LEGACY_ID and not profile.profile_exists():
        return 0
    revision = feedback.revision()
    prefs = preferences if preferences is not None else profile.read_preferences()
    if feedback_data is not None and feedback_data.get("revision", revision) != revision:
        feedback_data = None  # a match round may predate a vote made while the provider ran
    data = feedback_data if feedback_data is not None else feedback.load()
    digest = digest or _current_digest(prefs)
    with memory.catalogue(), geo.remembered_home():
        if not limit:
            refresh_travel()
        signal_digest = systemone.signals_digest(preferences=prefs)
        weights = read_weights()
        scores: dict[int, float] = {}
        parts: dict[int, list] = {}
        markers = {}
        data = feedback.prepared(data)
        travel = batch_travel()
        summary = RouteSummary(TOP_OF_LIST) if route and not limit else None
        if summary:
            quick, thresholds = systemone.enabled(), read_thresholds()
        with ranking_inputs(limit) as (pairs, labels, jobs):
            calibration = fit_calibration(pairs, digest, signal_digest)
            tastes = taste.scores(labels, prefs, lambda job: verdict_is_fresh(job, digest))
            if limit:
                jobs = prepare_travel(list(jobs))
            for job in jobs:
                signals = current_signals(job, signal_digest)
                known = facts(job, prefs, travel(job), stored=True)
                rank, detail = rank_for(job, prefs, data, signals, digest, calibration,
                                        tastes.get(job["id"]), weights, known)
                if summary:
                    decision = Route("excluded", "limits", "") if known.conflicts else _route(
                        job, signals, fresh=detail["llm"] is not None, rank=rank,
                        too_far=geo.too_far(known.travel), quick=quick, thresholds=thresholds,
                    )
                    summary.add(job["id"], decision, rank)
                if (job["typed_signals"] and signals is None) or (job["match_score"] is not None and detail["llm"] is None):
                    markers[job["id"]] = rank_marker(job, rank, digest, signal_digest)
                if job["rank_score"] != rank:
                    scores[job["id"]] = rank
                parts[job["id"]] = [detail["rule"], detail["fit"], detail["llm"]]
        if not store.set_rank_scores(scores, revision=revision):
            return 0
        store.meta_set("fit_calibration", json.dumps({"slope": calibration[0], "intercept": calibration[1]}))
        save_rank_markers(markers)
        del jobs, markers, scores
        store.meta_set(PARTS_KEY, json.dumps(parts, separators=(",", ":")))
        store.meta_set("rank_has_taste", "1" if tastes else "0")
        store.meta_set("queue_depth_digest", "")
        count = len(parts)
        del tastes, parts
        # Queue after publishing the partial cache. Even a very fast worker must have the last write.
        if limit and count >= limit:
            owner = tenancy.user_id()
            tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True)
        if summary:
            _publish_routes(digest, summary)
    return count


TOP_OF_LIST = 200  # the vacancies a person actually scrolls through


def _remember_routes(digest: str, decided) -> dict[str, int]:
    """Queue depth and route counts from one routed pass, cached until the digest changes."""
    summary = RouteSummary(TOP_OF_LIST)
    for decision, rank, job in decided:
        summary.add(job["id"], decision, rank)
    return _publish_routes(digest, summary)


def _publish_routes(digest: str, summary: RouteSummary) -> dict[str, int]:
    counts = summary.counts
    store.meta_set("top_wait", json.dumps(summary.gap()))
    store.record_routes(summary.history)
    store.meta_set("queue_depth", str(counts["escalate"]))
    store.meta_set("route_counts", json.dumps(counts))
    store.meta_set("queue_depth_digest", digest)
    return counts


def _decide(
    job,
    digest: str,
    preferences: dict | None,
    feedback_data: dict | None,
    thresholds: Thresholds,
    quick: bool,
    wanted: bool = False,
    signal_digest: str | None = None,
) -> tuple[Route, float | None]:
    """The route for one stored job and the rank it was judged on; ranks a job without one."""
    prefs = preferences if preferences is not None else profile.read_preferences()
    if not wanted and (conflicts := eligibility.conflicts(job, prefs)):
        return Route("excluded", "limits", ", ".join(conflicts)), job["rank_score"]
    signals = current_signals(job, signal_digest)
    handled = bool(job["vote"]) or job["status"] in HANDLED_STATUSES
    travel = {} if handled else travel_of(job)
    rank = job["rank_score"]
    if rank is None and signals is not None and signals.get("fit") is not None:
        data = feedback_data if feedback_data is not None else feedback.load()
        rank = rank_for(job, prefs, data, signals, digest)[0]
    decision = _route(
        job, signals, fresh=verdict_is_fresh(job, digest), rank=rank,
        too_far=geo.too_far(travel), wanted=wanted, quick=quick, thresholds=thresholds,
    )
    return decision, rank


def route_of(
    job,
    digest: str,
    preferences: dict | None = None,
    feedback_data: dict | None = None,
    *,
    wanted: bool = False,
) -> Route:
    """What happens next with this vacancy for this account, and why."""
    return _decide(
        job, digest, preferences, feedback_data, read_thresholds(), systemone.enabled(), wanted
    )[0]


def routed(
    digest: str, preferences: dict | None = None, feedback_data: dict | None = None
):
    """(route, rank, job) for every vacancy in matching: one pass that every caller shares."""
    thresholds = read_thresholds()
    quick = systemone.enabled()
    preferences = preferences if preferences is not None else profile.read_preferences()
    signal_digest = systemone.signals_digest(preferences=preferences)
    with memory.catalogue(), geo.remembered_home():  # the home address once, not per vacancy
        for batch in matching_batches():
            for job in batch:
                decision, rank = _decide(job, digest, preferences, feedback_data, thresholds, quick,
                                         signal_digest=signal_digest)
                yield decision, rank, job


def _by_rank(rows) -> list:
    return [job for _, job in sorted(rows, key=lambda item: item[0] if item[0] is not None else -1.0, reverse=True)]


def escalation_candidates(
    digest: str,
    limit: int,
    preferences: dict | None = None,
    feedback_data: dict | None = None,
    decided: list | None = None,
) -> list:
    """Jobs worth an expensive LLM verdict: the route says escalate, best rank first."""
    decided = decided if decided is not None else routed(digest, preferences, feedback_data)
    rows = [(rank, job) for decision, rank, job in decided if decision.outcome == "escalate"]
    return _by_rank(rows)[:limit]


def calibration_sample(
    digest: str,
    preferences: dict | None = None,
    feedback_data: dict | None = None,
    decided: list | None = None,
    size: int | None = None,
) -> list:
    """Include sure fits so calibration covers more than the uncertain band."""
    size = read_thresholds().sample if size is None else size
    if size <= 0:
        return []
    decided = decided if decided is not None else routed(digest, preferences, feedback_data)
    rows = [(rank, job) for decision, rank, job in decided if decision.code == "sure"]
    return _by_rank(rows)[:size]


def routes(
    digest: str, preferences: dict | None = None, feedback_data: dict | None = None
) -> list[Route]:
    """One route per vacancy in matching, for counting and measuring."""
    return [decision for decision, _, _ in routed(digest, preferences, feedback_data)]


def route_counts(digest: str) -> dict[str, int]:
    """How many vacancies sit on each route now; cached by the last rerank for this digest."""
    if store.meta_get("queue_depth_digest") == digest:
        try:
            cached = json.loads(store.meta_get("route_counts") or "")
            if set(cached) == set(OUTCOMES):
                return cached
        except ValueError:
            pass
    return _remember_routes(digest, routed(digest))


def top_wait() -> dict | None:
    """Of the best-ranked vacancies, how many still wait for a quick assessment; None before any rerank."""
    try:
        gap = json.loads(store.meta_get("top_wait") or "")
    except ValueError:
        return None
    return gap if isinstance(gap, dict) and "waiting" in gap and "of" in gap else None


def queue_depth(digest: str, *, compute: bool = True) -> int | None:
    """With compute=False, return the last count and let a worker refresh it."""
    if tenancy.user_id() != tenancy.LEGACY_ID and not profile.profile_exists():
        return 0
    cached = store.meta_get("queue_depth")
    if store.meta_get("queue_depth_digest") == digest and cached is not None:
        return int(cached)
    if not compute:
        owner = tenancy.user_id()
        tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}")
        return int(cached) if cached is not None else None
    return _remember_routes(digest, routed(digest))["escalate"]
