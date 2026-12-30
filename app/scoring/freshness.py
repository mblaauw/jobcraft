"""Only current assessments may inform a score or explain it on a page."""

from __future__ import annotations

from collections.abc import Iterable

from .. import store, systemone
from ..contracts import JobRow
from .digests import current_digest, job_match_digest
from .rules import _row_get
from .signals import signals_of


def verdict_is_fresh(job: JobRow, digest_base: str) -> bool:
    """The stored hash is a per-job digest, not the base profile digest."""
    return _row_get(job, "match_score") is not None and _row_get(job, "profile_hash") == job_match_digest(
        digest_base, job
    )


def signals_current(job: JobRow, signal_digest: str | None = None) -> bool:
    key = _row_get(job, "signals_key")
    if not key:
        return False
    if key.startswith("facts:"):
        return key == f"facts:{systemone.facts_key(job)}"
    return key == systemone.job_signals_key(job, signal_digest or systemone.signals_digest())


def rank_marker(job: JobRow, score: float, digest: str, signal_digest: str) -> str:
    """A rank can be current while an older provider answer is retained for reuse."""
    return ":".join((
        job_match_digest(digest, job), signal_digest, _row_get(job, "profile_hash") or "",
        _row_get(job, "signals_key") or "", str(float(score)),
    ))


def for_display(job: JobRow, digest: str | None = None, signal_digest: str | None = None) -> dict:
    """Project a stored vacancy without showing previous assessments as current ones."""
    row = dict(job)
    has_verdict = row.get("match_score") is not None or row.get("match_reason")
    old_verdict = has_verdict and not verdict_is_fresh(row, digest or current_digest())
    old_signals = row.get("typed_signals") and not signals_current(row, signal_digest)
    if (old_verdict or old_signals) and row.get("rank_score") is not None:
        known = store.meta_get(f"clean_rank:{row['id']}") if row.get("id") else None
        if not known or known != rank_marker(row, row["rank_score"], digest or current_digest(),
                                              signal_digest or systemone.signals_digest()):
            row["rank_score"] = None
    if old_verdict:
        row.update(match_score=None, match_reason=None)
    if old_signals:
        row.update(typed_signals=None, signal_confidence=None)
    return row


def current_signals(job: JobRow, signal_digest: str | None = None) -> dict | None:
    signals = signals_of(job)
    if signals and not signals_current(job, signal_digest):
        return None
    return signals


def effective_fit(signals: dict | None) -> float | None:
    """Shrink the Jev fit toward neutral when its confidence is low."""
    if not signals or signals.get("fit") is None:
        return None
    confidence = max(0.0, min(1.0, float(signals.get("confidence") or 0.0)))
    return round(50.0 + (float(signals["fit"]) - 50.0) * confidence, 1)


def calibrated_fit(signals: dict | None, calibration: tuple[float, float]) -> float | None:
    fit = effective_fit(signals)
    if fit is None:
        return None
    slope, intercept = calibration
    return round(max(0.0, min(100.0, slope * fit + intercept)), 1)


def fit_calibration(
    jobs: Iterable[JobRow], digest: str | None, signal_digest: str | None = None
) -> tuple[float, float]:
    """Least-squares map from Jev fit to the LLM verdict scale.

    Jev answers a different question than the LLM, so its 0-100 scale sits lower
    (measured mean 14 vs 30). Calibrating before blending keeps the ranking from
    being decided by *which* judge happened to see a job.
    """
    pairs: list[tuple[float, float]] = []
    for job in jobs:
        signals = current_signals(job, signal_digest)
        if not signals or signals.get("fit") is None:
            continue
        if digest is not None and verdict_is_fresh(job, digest):
            # The same number the result is applied to: the fit after its confidence is counted in.
            pairs.append((effective_fit(signals), float(job["match_score"])))
    if len(pairs) < 20:
        return (1.0, 0.0)
    n = len(pairs)
    mean_x = sum(x for x, _ in pairs) / n
    mean_y = sum(y for _, y in pairs) / n
    variance = sum((x - mean_x) ** 2 for x, _ in pairs)
    if variance < 1e-6:
        return (1.0, 0.0)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in pairs) / variance
    slope = max(0.2, min(3.0, slope))
    return (round(slope, 3), round(mean_y - slope * mean_x, 2))
