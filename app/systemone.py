"""System One decision gate (Runware → Jev).

Jev answers *typed* questions (noul / choice / score) with probabilities and a
calibrated confidence, in one parallel pass. It does not generate prose. We use it
as the cheap first-stage judge for every vacancy; only low-confidence cases are
escalated to the LLM matcher (System 2).

Contract (verified live 2026-10-18):
    POST https://api.runware.ai/v1/decisions
    Authorization: Bearer $RUNWARE_API_KEY
    {"model": "typesafe:jev@1", "state": "...", "questions": {...}}

Schema gotchas:
    - score.criteria is an ORDERED ARRAY of 2–10 level descriptions
    - choice.criteria is a map option -> description (or null)
    - noul.criteria is optional {"true": "...", "false": "..."}
    - response: answers.<id> = {type, choice|noul|score, probabilities, confidence}
      (noul has no confidence; use max(p, 1-p))
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
from functools import lru_cache
from pathlib import Path

import httpx
import yaml

from . import ai_budget, ai_log, profile
from .config import env, number
from .scoring.digests import vacancy_inputs
from .scoring.route import read_thresholds

QUESTION_VERSION = "s1-account-categories-v1"
DESCRIPTION_LIMIT = 3000
PROFILE_LIMIT = 600


@lru_cache(maxsize=1)
def default_categories() -> dict:
    path = Path(__file__).with_name("data") / "job_categories.yaml"
    return yaml.safe_load(path.read_text())


CATEGORY_CRITERIA = {**default_categories(), "overig": "past niet in de andere categorieën"}

QUESTIONS: dict[str, dict] = {
    "fit": {
        "type": "score",
        "instructions": (
            "Hoe goed past deze vacature bij de gebruiker en diens eigen voorkeuren, "
            "uren, reisafstand en werkomstandigheden? Baseer je alleen op het "
            "meegeleverde profiel en de vacaturetekst."
        ),
        "criteria": ["slecht", "matig", "redelijk", "goed", "uitstekend"],
    },
    "category": {
        "type": "choice",
        "instructions": "Wat voor soort functie is dit?",
        "criteria": CATEGORY_CRITERIA,
    },
    "phone_sales_main": {
        "type": "noul",
        "instructions": "Is telefonie, sales of acquisitie de hoofdmoot van deze functie?",
        "criteria": {
            "true": "bellen of verkopen is het grootste deel van het werk",
            "false": "nauwelijks telefoon of verkoop",
        },
    },
    "evening_weekend": {
        "type": "noul",
        "instructions": "Vereist de functie structureel avond- of weekendwerk?",
    },
    "physically_heavy": {
        "type": "noul",
        "instructions": "Is dit zwaar fysiek werk (veel tillen, machines, bouw of sloop)?",
    },
    "outdoor_mobile": {
        "type": "noul",
        "instructions": "Werkt deze persoon het grootste deel van de dag buiten of op wisselende locaties?",
    },
    "company_car": {
        "type": "noul",
        "instructions": "Biedt de werkgever een bedrijfsauto, of is rijden langs locaties onderdeel van het werk?",
    },
    "guidance": {
        "type": "noul",
        "instructions": "Is er een duidelijke inwerkperiode of begeleiding voor iemand die nieuw is in dit werk?",
    },
    "management_policy": {
        "type": "noul",
        "instructions": "Is dit een management-, beleids- of senior kantoorfunctie?",
    },
    "day_hours": {
        "type": "noul",
        "instructions": "Is dit overwegend dagwerk (geen ploegendienst of nachtwerk)?",
    },
    "flexible_remote": {
        "type": "noul",
        "instructions": (
            "Is de functie combineerbaar met periodiek op afstand werken "
            "(parttime, flexibel of seizoenswerk)?"
        ),
    },
}


def questions_for(preferences: dict) -> dict:
    questions = copy.deepcopy(QUESTIONS)
    tracks = preferences.get("tracks") or []
    criteria = {}
    for track in tracks:
        key = track["id"]
        if not key.strip() or key == "overig" or key in criteria:
            raise ValueError("track ids must be unique, nonempty and not 'overig'")
        criteria[key] = ": ".join([track["name"], ", ".join(track.get("keywords") or [])])
    questions["category"]["criteria"] = {
        **(criteria or default_categories()),
        "overig": "past niet in de andere categorieën",
    }
    return questions


PERSONAL_IDS = ("fit", "category")
FACTS_VERSION = "facts-v1"


def facts_questions() -> dict:
    """Questions about the vacancy itself: the answer is the same for everyone."""
    return {key: value for key, value in QUESTIONS.items() if key not in PERSONAL_IDS}


def personal_questions(questions: dict) -> dict:
    return {key: questions[key] for key in PERSONAL_IDS}


def facts_key(job) -> str:
    raw = FACTS_VERSION + json.dumps([facts_questions(), vacancy_inputs(job)], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


def compose_facts_state(job) -> str:
    """Vacancy text only: no profile or preferences leave for a shared answer."""
    return "\n".join(
        [
            "Vacature",
            f"Titel: {job['title'] or ''}",
            f"Organisatie: {job['company'] or 'onbekend'}",
            f"Locatie: {job['location'] or 'onbekend'}",
            f"Uren: {job['hours'] or 'onbekend'}",
            "",
            (job["description"] or "")[:DESCRIPTION_LIMIT],
        ]
    )


def facts_from_signals(signals: dict | None) -> dict:
    """Earlier combined answers are still valid facts, so they need not be bought again."""
    noul = (signals or {}).get("noul") or {}
    return {
        key: {"type": "noul", "noul": noul[key]} for key in facts_questions() if key in noul
    }


def question_version(questions: dict) -> str:
    raw = QUESTION_VERSION + json.dumps(questions, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


class SystemOneError(RuntimeError):
    pass


class SystemOneUnavailable(SystemOneError):
    """Stop the batch when the provider cannot serve additional requests."""


def api_key() -> str:
    """Any provider of the same decisions API: OpenCode (jev-1.13) or Runware."""
    return (env("SYSTEMONE_API_KEY") or env("RUNWARE_API_KEY") or "").strip()


def enabled() -> bool:
    if env("SYSTEMONE_ENABLED") in {"0", "false", "no"}:
        return False
    return bool(api_key()) and ai_budget.configured(jev=True)


def confidence_threshold() -> float:
    """The one threshold the route uses; the stored escalate flag mirrors it."""
    return read_thresholds().confidence


def model_id() -> str:
    return env("SYSTEMONE_MODEL")


def endpoint() -> str:
    return env("SYSTEMONE_URL")


def compose_state(job, profile_excerpt: str = "", *, preferences: dict | None = None) -> str:
    parts = [compose_facts_state(job)]
    if profile_excerpt:
        parts += ["", "Profiel (publiek, ingekort):", profile_excerpt[:PROFILE_LIMIT]]
    preferences = preferences if preferences is not None else profile.read_preferences()
    parts += [
        "Voorkeuren van deze gebruiker:",
        json.dumps(profile.public_preferences(preferences), ensure_ascii=False),
    ]
    return "\n".join(parts)


def usage_with_cost(raw: dict | None) -> dict:
    """The provider's usage block with the call's cost under one name, `cost_usd`.

    Each provider reports it differently: OpenCode as `cost` (0 on the free model),
    Runware under `cost_details.upstream_inference_cost`. Everything that books a
    Jev call reads `cost_usd`, so the shape is settled here and nowhere else.
    """
    usage = dict(raw or {})
    usage["cost_usd"] = (ai_budget.reported_price(usage) or 0) / ai_budget.DENOMINATOR
    return usage


def decide(
    state: str, questions: dict | None = None, model: str | None = None
) -> tuple[dict, dict, int]:
    key = api_key()
    if not key:
        raise SystemOneError("RUNWARE_API_KEY ontbreekt")
    effective_questions = (
        questions if questions is not None else questions_for(profile.read_preferences())
    )
    payload = {
        "model": model or model_id(),
        "state": state,
        "questions": effective_questions,
    }
    start = time.perf_counter()
    try:
        reservation = ai_budget.reserve("jev", jev=True)
        response = httpx.post(
            endpoint(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=number("SYSTEMONE_TIMEOUT", float),
        )
    except httpx.HTTPError as exc:
        raise SystemOneUnavailable(f"transport: {type(exc).__name__}") from exc
    latency_ms = int((time.perf_counter() - start) * 1000)
    if response.status_code in (401, 403, 429) or response.status_code >= 500:
        raise SystemOneUnavailable(f"HTTP {response.status_code}")
    if response.status_code >= 400:
        raise SystemOneError(f"HTTP {response.status_code}")
    data = response.json()
    usage = reservation.settle(data.get("usage"))
    ai_log.record(
        "systemone",
        str(payload["model"]),
        [{"role": "user", "content": state}],
        json.dumps(data.get("answers") or data, ensure_ascii=False),
        usage=usage,
        duration_ms=latency_ms,
        limit=3000,  # Every vacancy passes through here; full prompts would swamp the log.
    )
    return data, usage, latency_ms


def _fit_scale(questions: dict | None = None) -> int:
    criteria = (questions or QUESTIONS)["fit"]["criteria"]
    return max(1, len(criteria) - 1)


def _number(raw, maximum: float = 1.0) -> float | None:
    """A missing or malformed answer is not a confident zero."""
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if 0 <= value <= maximum else None


def _side_certainty(fit: dict, scale: int) -> float | None:
    """Probability on the likelier side of the middle, else single-answer confidence."""
    raw = fit.get("probabilities")
    if isinstance(raw, dict) and raw:
        chances = []
        for i in range(scale + 1):
            chance = _number(raw.get(str(i), 0))
            if chance is None:
                return _number(fit.get("confidence"))
            chances.append(chance)
        if 0.999 <= sum(chances) <= 1.001:
            low = sum(chance for i, chance in enumerate(chances) if i * 2 < scale)
            high = sum(chance for i, chance in enumerate(chances) if i * 2 > scale)
            return min(1.0, max(low, high))
    return _number(fit.get("confidence"))


def fit_grade(signals: dict | None) -> str:
    """The nearest grade to the weighted fit score ("slecht" … "uitstekend")."""
    if not signals or signals.get("fit") is None:
        return ""
    criteria = QUESTIONS["fit"]["criteria"]
    try:
        index = round(float(signals["fit"]) / 100 * (len(criteria) - 1))
    except (TypeError, ValueError):
        return ""
    return str(criteria[max(0, min(len(criteria) - 1, index))])


def signals_from_answers(answers: dict, questions: dict | None = None) -> dict:
    fit = answers.get("fit")
    category = answers.get("category")
    if not isinstance(fit, dict):
        fit = {}
    if not isinstance(category, dict):
        category = {}
    confidences: list[float] = []
    scale = _fit_scale(questions)
    score = _number(fit.get("score"), scale)
    fit_value = round(score / scale * 100, 1) if score is not None else None
    for answer in (fit, category):
        if (certainty := _number(answer.get("confidence"))) is not None:
            confidences.append(certainty)

    noul: dict[str, float] = {}
    for key, answer in answers.items():
        if not isinstance(answer, dict) or answer.get("type") != "noul":
            continue
        probability = _number(answer.get("noul"))
        if probability is None:
            continue
        noul[key] = round(probability, 3)
        confidences.append(max(probability, 1 - probability))

    # How sure Jev is about the fit decides; a vacancy that says nothing about a company
    # car must not send every job to the LLM. Without a fit there is nothing to rely on.
    facts_confidence = round(min(confidences), 3) if confidences else 0.0
    fit_confidence = _side_certainty(fit, scale) if fit_value is not None else None
    confidence = round(fit_confidence, 3) if fit_confidence is not None else 0.0
    # Routing combines adjacent grades. A page may only quote the probability of
    # the particular grade it displays, never the probability of an entire side.
    grade_confidence = None
    if fit_value is not None and isinstance(fit.get("probabilities"), dict):
        grade = round(fit_value / 100 * scale)
        chance = _number(fit["probabilities"].get(str(grade)))
        if chance is not None:
            grade_confidence = round(chance, 3)
    return {
        "version": question_version(questions if questions is not None else QUESTIONS),
        "fit": fit_value,
        "category": category.get("choice"),
        "category_probabilities": category.get("probabilities"),
        "confidence": confidence,
        "grade_confidence": grade_confidence,
        "facts_confidence": facts_confidence,
        "noul": noul,
        "escalate": fit_value is None or confidence < confidence_threshold(),
    }


def signals_digest(
    profile_excerpt: str | None = None, *, preferences: dict | None = None, questions: dict | None = None
) -> str:
    """The account-specific inputs of the quick assessment, once per pass."""
    preferences = preferences if preferences is not None else profile.read_preferences()
    questions = questions if questions is not None else questions_for(preferences)
    if profile_excerpt is None:
        profile_excerpt = profile.read_public_excerpt(4000)
    raw = json.dumps(
        {
            "questions": question_version(questions),
            "profile": profile_excerpt[:PROFILE_LIMIT],
            "preferences": profile.public_preferences(preferences),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


def job_signals_key(job, digest: str) -> str:
    raw = json.dumps([digest, *vacancy_inputs(job)], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


def signals_key(
    job, profile_excerpt: str, *, preferences: dict | None = None, questions: dict | None = None
) -> str:
    digest = signals_digest(profile_excerpt, preferences=preferences, questions=questions)
    return job_signals_key(job, digest)
