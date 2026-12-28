"""Deterministic ranking on top of the rule score, System One signals and votes.

The important property: this module can re-rank every job in milliseconds, so a
vote never invalidates an expensive verdict. Feedback only moves the rule score;
the Jev/LLM verdicts stay cached.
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
from .scoring.route import HANDLED_STATUSES, OUTCOMES, Route, Thresholds, read_thresholds
from .scoring.route import route as _route
from .scoring.rules import _row_get, rule_score
from .scoring.signals import excluded_from_matching as excluded_from_matching
from .scoring.signals import prepare_travel
from .scoring.signals import refresh_travel as refresh_travel
from .scoring.signals import signals_of as signals_of
from .scoring.signals import travel_of as travel_of
from .scoring.weights import read_weights
from .store.job_walk import matching_batches, ranking_inputs, save_rank_markers

PARTS_KEY = "rank_parts"


def blend(
    rule: float,
    fit: float | None,
    llm: float | None,
    taste_score: float | None,
    vote: int,
    weights=None,
) -> float:
    """Renormalized weights, so a missing part does not distort the rest; your own vote wins."""
    weights = weights or read_weights()
    components: list[tuple[float, float]] = [(weights.rule, rule)]
    for weight, value in ((weights.fit, fit), (weights.llm, llm), (weights.taste, taste_score)):
        if value is not None:
            components.append((weight, value))
    scale = max(weight for weight, _ in components)  # huge weights must not overflow
    components = [(weight / scale, value) for weight, value in components] if scale else []
    total = sum(weight for weight, _ in components)
    rank = sum(weight * value for weight, value in components) / total if total else rule
    if vote < 0:
        rank = min(rank, 10.0)
    elif vote > 0:
        rank = max(rank, 80.0)
    return round(max(0.0, min(100.0, rank)), 1)


def rank_for(
    job: JobRow,
    preferences: dict,
    feedback_data: dict,
    signals: dict | None = None,
    digest: str | None = None,
    calibration: tuple[float, float] = (1.0, 0.0),
    taste_score: float | None = None,
    weights=None,
) -> tuple[float, RankDetail]:
    # Hard-filter rules also read typed_signals. Discard old facts together with old fit.
    if signals is None and _row_get(job, "typed_signals"):
        job = {**job, "typed_signals": None}
    rule, notes = rule_score(job, preferences, feedback_data)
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


def after_vote(job_id: int, *, full_pass_here: bool = False) -> None:
    """Re-rank everything at once without the slow parts: those were stored by the last full pass.

    A vacancy the last full pass did not see (new since then, or older than the newest
    MATCHING_LIMIT) needs that pass again. A request queues it for the worker: at 25,000
    vacancies it takes half a minute and more memory than the web process has. Worker
    tasks that route on the fresh rank right after pass ``full_pass_here``."""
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
    tastes = taste.scores(jobs, prefs, lambda job: verdict_is_fresh(job, digest))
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
    store.set_rank_scores(scores)
    save_rank_markers(markers)
    if pending and job_id in parts:
        owner = tenancy.user_id()
        tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True)


def after_signals(job_id: int, signals: dict) -> None:
    """A fresh quick assessment for one job joins the stored parts, then everything re-blends."""
    try:
        parts = json.loads(store.meta_get(PARTS_KEY) or "{}")
        stored = json.loads(store.meta_get("fit_calibration") or "{}")
        calibration = (float(stored.get("slope", 1.0)), float(stored.get("intercept", 0.0)))
    except (ValueError, TypeError):
        parts, calibration = {}, (1.0, 0.0)
    if str(job_id) in parts:
        parts[str(job_id)][1] = calibrated_fit(signals, calibration)
        store.meta_set(PARTS_KEY, json.dumps(parts, separators=(",", ":")))
    after_vote(job_id, full_pass_here=True)  # the worker routes on the new rank next


def after_verdict(job_id: int, score: float) -> None:
    """A fresh verdict for one job joins the stored parts, then everything re-blends cheaply."""
    try:
        parts = json.loads(store.meta_get(PARTS_KEY) or "{}")
    except ValueError:
        parts = {}
    if str(job_id) in parts:
        parts[str(job_id)][2] = score
        store.meta_set(PARTS_KEY, json.dumps(parts, separators=(",", ":")))
    after_vote(job_id, full_pass_here=True)


def rerank_all(
    preferences: dict | None = None,
    feedback_data: dict | None = None,
    digest: str | None = None,
    limit: int | None = None,
    route: bool = True,
) -> int:
    """Rank every live vacancy; ``limit`` keeps a pass inside a web request small, and a
    caller that routes itself right after passes ``route=False`` to spare a second walk."""
    if tenancy.user_id() != tenancy.LEGACY_ID and not profile.profile_exists():
        return 0
    prefs = preferences if preferences is not None else profile.read_preferences()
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
        with ranking_inputs(limit) as (pairs, labels, jobs):
            calibration = fit_calibration(pairs, digest, signal_digest)
            tastes = taste.scores(labels, prefs, lambda job: verdict_is_fresh(job, digest))
            if limit:
                jobs = prepare_travel(list(jobs))
            for job in jobs:
                signals = current_signals(job, signal_digest)
                rank, detail = rank_for(
                    job, prefs, data, signals, digest, calibration, tastes.get(job["id"]), weights
                )
                if (job["typed_signals"] and signals is None) or (job["match_score"] is not None and detail["llm"] is None):
                    markers[job["id"]] = rank_marker(job, rank, digest, signal_digest)
                scores[job["id"]] = rank
                parts[job["id"]] = [detail["rule"], detail["fit"], detail["llm"]]
        store.meta_set(
            "fit_calibration",
            json.dumps({"slope": calibration[0], "intercept": calibration[1]}),
        )
        store.set_rank_scores(scores)
        save_rank_markers(markers)
        store.meta_set(PARTS_KEY, json.dumps(parts, separators=(",", ":")))
        store.meta_set("rank_has_taste", "1" if tastes else "0")
        store.meta_set("queue_depth_digest", "")
        count = len(scores)
        del jobs, tastes, parts, markers, scores
        # Queue after publishing the partial cache. Even a very fast worker must have the last write.
        if limit and count >= limit:
            owner = tenancy.user_id()
            tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True)
        if limit or not route:  # a partial pass in a request: the worker's full pass routes everything
            return count
        _remember_routes(digest, routed(digest, prefs, data))
    return count


TOP_OF_LIST = 200  # the vacancies a person actually scrolls through


def _remember_routes(digest: str, decided) -> dict[str, int]:
    """Queue depth and route counts from one routed pass, cached until the digest changes."""
    counts = dict.fromkeys(OUTCOMES, 0)
    history, eligible = {}, []
    for decision, rank, job in decided:
        counts[decision.outcome] += 1
        history[job["id"]] = f"{decision.outcome}:{decision.code}"
        if decision.outcome != "excluded":
            eligible.append((rank, decision))
    # How much of the top still waits for Jev: new vacancies land there with an optimistic
    # rank, so an administrator should see when the quick assessment is not keeping up.
    top = _by_rank(eligible)[:TOP_OF_LIST]
    store.meta_set(
        "top_wait",
        json.dumps({"waiting": sum(1 for decision in top if decision.outcome == "wait"), "of": len(top)}),
    )
    # Only changes are stored, so the history says when and why a vacancy moved route.
    store.record_routes(history)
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
        job,
        signals,
        fresh=verdict_is_fresh(job, digest),
        rank=rank,
        too_far=geo.too_far(travel),
        wanted=wanted,
        quick=quick,
        thresholds=thresholds,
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
    """How many vacancies still wait for a full assessment. Counting it fresh is a routed
    pass over the whole catalogue: some 12 s and hundreds of MB at 25,000 vacancies. A page
    passes ``compute=False``: it gets the last count (None if there is none) and the worker
    is asked for a fresh one, which a full re-rank stores."""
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
