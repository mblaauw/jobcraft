"""Deterministic vacancy rules; no matching-orchestrator dependency."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

from .. import feedback
from ..contracts import JobRow
from . import eligibility, wishes
from . import signals as ranking


def _norm(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "").lower())


# Words that name almost any job. Split off a role ("Medewerker communicatie") they match
# nearly every vacancy, so only the whole role may contain them.
GENERIC_ROLE_WORDS = frozenset({
    "medewerker", "medewerkers", "manager", "adviseur", "specialist", "assistent",
    "officer", "consultant", "coördinator", "coordinator", "stagiair", "stagiaire",
    "trainee", "junior", "medior", "senior", "hoofd", "leider", "functie", "vacature",
})


def track_keywords(track: dict) -> list[str]:
    """A track's search words, without generic job words; the whole role always counts."""
    name = str(track.get("name") or "").strip().lower()
    return [
        keyword for keyword in track.get("keywords", [])
        if keyword and (keyword.strip().lower() == name or keyword.strip().lower() not in GENERIC_ROLE_WORDS)
    ]


@lru_cache(maxsize=4096)
def _short_term(term: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(term)}(?!\w)")


def has_term(term: str, text: str) -> bool:
    """Short terms match whole words ('it', 'hr'); long ones also inside Dutch compounds."""
    term = term.lower()
    return bool(_short_term(term).search(text)) if len(term) <= 4 else term in text


def _row_get(row, key: str, default=None):
    try:
        return row[key]
    except (IndexError, KeyError):
        return default



@dataclass(slots=True)
class Facts:
    text: str
    overlap: bool | None
    pay: float | None
    travel: dict
    conflicts: bool


def facts(job: JobRow, preferences: dict, travel: dict, *, stored: bool = False) -> Facts:
    """Parse once for both rank and route. Stored search text is already lowercase."""
    search = _row_get(job, "search_text")
    text = search or _norm(
        " ".join([job["title"] or "", job["company"] or "", job["description"] or ""])
    )
    low, high, minimum = eligibility.limits(preferences)
    overlap = eligibility.overlapping_hours(_row_get(job, "hours"), text, low, high) if low or high else None
    pay = wishes.monthly_salary(text, normalized=stored) if minimum else None
    conflicts = overlap is False or (minimum is not None and pay is not None and pay < minimum)
    if stored and not search:
        # Legacy rows without search text exclude the company from hard limits.
        conflicts = bool(eligibility.conflicts(job, preferences))
    return Facts(text, overlap, pay, travel, conflicts)


def rule_score(
    job: JobRow, preferences: dict, feedback_data: dict | None = None, known: Facts | None = None,
) -> tuple[float, list[str]]:
    """Fast deterministic pre-score in 0..100 with short reason notes."""
    inputs = known or facts(job, preferences, ranking.travel_of(job))
    text = inputs.text
    score = 40.0
    notes: list[str] = []

    for track in preferences.get("tracks", []):
        keywords = track_keywords(track)
        hits = sum(1 for kw in keywords if has_term(kw, text))
        if hits:
            score += min(5, hits) * (2.0 * float(track.get("weight", 1.0)))
            notes.append(f"track {track.get('id')}: {hits} keyword(s)")

    for item in preferences.get("likes", []):
        tag = (item.get("tag") or "").lower()
        if tag and has_term(tag, text):
            score += min(3.0, float(item.get("weight", 1.0))) * 1.5

    for item in preferences.get("dislikes", []):
        tag = (item.get("tag") or "").lower()
        if tag and has_term(tag, text):
            # A dislike lowers the score whatever sign its weight was saved with.
            score -= abs(float(item.get("weight", -1.0))) * 2.0
            notes.append(f"dislike: {tag}")

    for keyword in preferences.get("keywords", {}).get("boost", []):
        if keyword and has_term(keyword, text):
            score += 1.0
    for keyword in preferences.get("keywords", {}).get("veto", []):
        if keyword and has_term(keyword, text):
            score -= 12.0
            notes.append(f"veto: {keyword}")

    home = (preferences.get("home") or {}).get("label") or ""
    home_label = _norm(home)
    if home_label and home_label != "nog niet ingesteld" and home_label in text:
        score += 6.0
        notes.append(f"{home} vermeld")
    low, high, _ = eligibility.limits(preferences)
    if low or high:
        overlap = inputs.overlap
        if overlap:
            score += 4.0
            notes.append(f"{int(low or 0)}-{int(high or 60)} uur vermeld")
        elif overlap is False:
            score -= 3.0
            notes.append("uren buiten je voorkeur")
    score += signal_adjust(job, text, preferences.get("hard_filters", {}))

    wish_delta, wish_notes = wishes.score_wishes(
        text, _row_get(job, "title") or "", preferences.get("wishes"), inputs.pay
    )
    score += wish_delta
    notes.extend(wish_notes)

    travel = inputs.travel
    if ranking.geo.too_far(travel):
        score -= 25.0
        notes.append(f"te ver: {travel['label']}")
    elif travel.get("in_range") is True:
        score += 4.0
        notes.append("binnen reisbereik (schatting)")
    elif travel.get("remote"):
        score += 4.0
        notes.append("volledig thuiswerk")
    elif travel.get("auto"):
        notes.append("mobiel werk met auto")

    fb_delta, fb_notes = feedback.rule_adjust(
        text, _row_get(job, "company"), _row_get(job, "source_id"), feedback_data, normalized=known is not None
    )
    score += fb_delta
    notes.extend(fb_notes)

    return max(0.0, min(100.0, score)), notes



@lru_cache(maxsize=1)
def hard_filter_keywords() -> dict:
    return yaml.safe_load(
        (Path(__file__).resolve().parent.parent / "data" / "hard_filter_keywords.yaml").read_text()
    )


def signal_adjust(job: JobRow, text: str, filters: dict) -> float:
    """Same typed dealbreakers in the preview and the deterministic rank."""
    score = 0.0
    noul = (ranking.signals_of(job) or {}).get("noul") or {}

    def probability(key: str) -> float | None:
        try:
            return float(noul[key])
        except (KeyError, TypeError, ValueError):
            return None

    phone = probability("phone_sales_main")
    if filters.get("no_phone_main"):
        if phone is not None and phone >= 0.75:
            score -= 15.0
        elif phone is None and any(
            word in text for word in hard_filter_keywords().get("no_phone_main", [])
        ):
            score -= 10.0
    if filters.get("no_structural_evenings") and (probability("evening_weekend") or 0) >= 0.75:
        score -= 12.0
    if filters.get("no_heavy_physical") and (probability("physically_heavy") or 0) >= 0.75:
        score -= 12.0
    if filters.get("day_work_only"):
        day = probability("day_hours")
        if day is not None and day <= 0.25:
            score -= 10.0
    if filters.get("wants_guidance") and (probability("guidance") or 0) >= 0.75:
        score += 4.0
    return score
