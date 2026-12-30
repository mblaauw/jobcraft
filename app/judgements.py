"""Quick judgements: the person's own "past wel / past niet", the best yardstick we have.

Every answer is a vote, which the ranker applies at once and for free. Five a day are
asked on Vandaag, chosen where an answer teaches the most: where Jev is unsure, where Jev
and the matcher disagree, plus the best match as a check. A "nee" may carry one reason;
reasons stay on disk and never go into a prompt.
"""

from __future__ import annotations

import json

from . import (
    feedback,
    profile,
    ranking,
    store,
    systemone,
    tasks,
    tenancy,
    vacancy_reader,
    vacancy_text,
)
from .scoring.digests import current_digest
from .scoring.rules import rule_score
from .store import job_state, learning
from .store.jobs import cached_recommendations
from .store.learning import ANSWERS, MAX_SKIPPED, ROUND_KEY
from .store.learning import reason_key as _reason_key
from .store.learning import round_state as _state
from .util import now_local

ROUND_SIZE = 5
POOL = 300  # the best this many unjudged vacancies within reach
UNSURE_FROM = 150  # unsure ones only from the top: an answer on a poor match teaches little
REASONS = {
    "soort": "Ander soort werk",
    "ver": "Te ver weg",
    "uren": "Uren passen niet",
    "eisen": "Eisen passen niet",
    "zwaar": "Te zwaar of ongezond",
    "salaris": "Salaris",
}


def _record(job_id: int) -> dict:
    try:
        data = json.loads(store.meta_get(_reason_key(job_id)) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def reason_of(job_id: int) -> str:
    return str(_record(job_id).get("reason") or "")


def set_reason(job_id: int, reason: str) -> bool:
    """Save a reason, its history and the required pass as one change."""
    if reason not in REASONS:
        return False
    if not learning.save_reason(job_id, reason):
        return False
    if not job_state.large_catalogue(store.WEB_WALK_LIMIT):
        _learn_now(job_id)
    return True


def vote_on(job_id: int, vote: int, *, given: str | None = None, before: dict | None = None) -> bool:
    """Commit a vote, daily answer if present and its worker pass together."""
    job = store.get_job(job_id)
    if job is None:
        return False
    large = job_state.large_catalogue(store.WEB_WALK_LIMIT)
    score = ranking.immediate_score(dict(job, vote=vote)) if large else None
    learning.save_vote(job_id, vote, rank=score, given=given, before=before)
    if not large:
        _learn_now(job_id)
    return True


def _learn_now(job_id: int) -> None:
    """Small catalogues can also update their neighbours immediately."""
    feedback.rebuild()
    ranking.after_vote(job_id)
    # A worker may have started before this local reblend. Give it the final write.
    owner = tenancy.user_id()
    tasks.enqueue("rerank", owner=owner, dedupe_key=f"rerank:{owner}", follow=True)


# ------------------------------------------------------------------ the daily round


def _disagree(job, digest: str, signal_digest: str | None = None) -> float:
    """How far a current Jev answer and a fresh matcher verdict lie apart, when they land on different sides."""
    signals = ranking.signals_of(job) or {}
    if signals.get("fit") is None or not ranking.verdict_is_fresh(job, digest) or not ranking.signals_current(job, signal_digest):
        return 0.0  # an answer from before the wishes changed says nothing about today's disagreement
    fit, verdict = float(signals["fit"]), float(job["match_score"])
    return abs(fit - verdict) if (fit > 50) != (verdict >= 50) else 0.0


def pick(skipped: set[int]) -> list[int]:
    """The best match, the two Jev is least sure of, the two it most disagrees on; then the best."""
    rows = [
        row
        for row in store.list_jobs_page(POOL, 0, "new", sort="rank", within_travel=True, only_unvoted=True)
        if row["id"] not in skipped
    ]
    digest = current_digest()
    chosen: list = []
    companies: set[str] = set()

    def take(candidates, amount: int) -> None:
        for row in candidates:
            if len(chosen) >= amount:
                return
            company = (row["company"] or "").casefold()
            if row in chosen or (company and company in companies):
                continue
            companies.add(company)
            chosen.append(row)

    take(rows[:1], 1)
    # "Unsure" is what the route says, so this gate and the matcher's agree.
    prefs, data = profile.read_preferences(), feedback.load()
    unsure = [row for row in rows[:UNSURE_FROM] if ranking.route_of(row, digest, prefs, data).outcome == "escalate"]
    take(sorted(unsure, key=lambda row: (ranking.signals_of(row) or {}).get("confidence") or 0.0), 3)
    signal_digest = systemone.signals_digest(preferences=prefs)  # once, not for every row
    apart = {row["id"]: _disagree(row, digest, signal_digest) for row in rows}
    take(sorted((row for row in rows if apart[row["id"]]), key=lambda row: -apart[row["id"]]), 5)
    take(rows, ROUND_SIZE)
    return [row["id"] for row in chosen]


def blurb(job) -> str:
    """A few lines to decide on: the tidy summary, else what the job is; never page clutter."""
    reading = vacancy_reader.usable(job)
    if reading and reading.get("summary"):
        return str(reading["summary"])
    for section in vacancy_text.structure(job["description"] or "")["sections"]:
        if section["kind"] in ("role", "about") and section["paragraphs"]:
            return section["paragraphs"][0]
    return ""


def today_round() -> dict:
    """Today's round, picked on the first visit of the day: the current vacancy and progress."""
    state = _state()
    today = now_local().date().isoformat()
    # Also when today's round was picked while there was nothing to pick from (a new account,
    # a visit before the first scan landed): it would stay empty until tomorrow.
    if state.get("date") != today or (not state.get("ids") and not state.get("done")):
        skipped = set(state.get("skipped") or [])
        state = {
            "date": today,
            "ids": pick(skipped),
            "done": 0,
            "last_no": None,
            "skipped": (state.get("skipped") or [])[-MAX_SKIPPED:],
        }
        store.meta_set(ROUND_KEY, json.dumps(state))
    open_jobs = cached_recommendations(state["ids"])
    last_no = store.get_job(state["last_no"]) if state.get("last_no") else None
    if last_no is not None and reason_of(last_no["id"]):
        last_no = None
    job = ranking.for_display(open_jobs[0]) if open_jobs else None
    if job:
        job["travel"] = ranking.travel_of(job)
        job["blurb"] = blurb(job)
    return {
        "job": job,
        "position": state["done"] + 1,
        "size": state["done"] + len(open_jobs),
        "done": state["done"],
        "last_no": last_no,
    }


def answer(job_id: int, given: str) -> None:
    """A "ja" or "nee" is a vote; "weet ik niet" only moves on and is not asked again."""
    if given not in ANSWERS:
        raise ValueError("unknown answer")
    vote = ANSWERS[given]
    job = store.get_job(job_id)
    # Freeze all three comparators on the same exposure. A later vote or updated job
    # must not supply a baseline that was unavailable when the question was asked.
    before = {}
    if job and not job["vote"] and job["status"] == "new":
        raw = dict(job, typed_signals=None, signal_confidence=None)
        before = {"rule_before": rule_score(raw, profile.read_preferences(), {})[0],
                  "date_before": store.job_date(job).isoformat()}
        before["rank_before"] = job["rank_score"]
    if vote:
        vote_on(job_id, vote, given=given, before=before)
    elif job:
        learning.save_skip(job_id, given, before)
