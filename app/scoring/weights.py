"""Validated deterministic blend configuration; never part of paid cache keys."""

import math
from dataclasses import dataclass

from ..config import env


@dataclass(frozen=True)
class Weights:
    rule: float = 0.10
    fit: float = 0.30
    llm: float = 0.25
    taste: float = 0.35  # the local meaning index; drops out when there is none

    def __post_init__(self) -> None:
        values = self.rule, self.fit, self.llm, self.taste
        if any(not math.isfinite(value) or value < 0 for value in values) or sum(values) <= 0:
            raise ValueError(
                "Scoring weights must be finite, nonnegative and have a positive total"
            )


def read_weights() -> Weights:
    """MATCH_WEIGHT_RULE/FIT/LLM/TASTE override defaults, with missing parts renormalized."""
    defaults = Weights()
    return Weights(
        **{
            key: float(env(f"MATCH_WEIGHT_{key.upper()}", str(getattr(defaults, key))))
            for key in ("rule", "fit", "llm", "taste")
        }
    )


def blend(
    rule: float,
    fit: float | None,
    llm: float | None,
    taste_score: float | None,
    vote: int,
    weights: Weights | None = None,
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
