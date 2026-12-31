"""Per account, from the shared vacancy index: how much a vacancy looks like what this person wants.

Two parts, both free and instant:
- the wish: closeness to the functions this person is looking for;
- the neighbours: a vacancy scores like the vacancies it resembles most that this person
  already judged (votes, saved, ignored) or that the AI judged for them.

A vote is the strongest label, so one thumbs down pulls similar vacancies down at once.
"""

from __future__ import annotations

import hashlib
import json

import numpy as np

from . import feedback, job_index, store

NEIGHBOURS = 7
MIN_LABELS = 3
ROWS_AT_ONCE = 2048
MAX_SIMILARITIES = 524288  # cap the temporary float scores and argpartition indices together
WISH_KEY = "taste_wish"
POSITIVE_STATUSES = ("saved", "applied", "interview", "offer", "accepted")


def wish_text(preferences: dict) -> str:
    tracks = preferences.get("tracks") or []
    names = [str(track.get("label") or track.get("name") or track.get("id") or "") for track in tracks]
    words = [str(word) for track in tracks for word in (track.get("keywords") or [])[:8]]
    likes = [str(item.get("tag") or "") for item in preferences.get("likes") or []]
    return ". ".join(part for part in (", ".join(names), ", ".join(words), ", ".join(likes)) if part.strip(", "))


def wish_vector(preferences: dict, *, create: bool = True) -> np.ndarray | None:
    """Stored per account; only the worker (which has the model) can make a new one."""
    text = wish_text(preferences)
    if not text:
        return None
    digest = hashlib.sha256((job_index.model_key() + text).encode()).hexdigest()
    try:
        stored = json.loads(store.meta_get(WISH_KEY) or "{}")
        if isinstance(stored, dict) and stored.get("digest") == digest:
            cached = np.asarray(stored.get("vector"), dtype=np.float32)
            if cached.ndim == 1 and cached.size and np.isfinite(cached).all():
                return cached
    except (TypeError, ValueError, OverflowError):
        pass
    if not create or not job_index.model_available():
        return None  # The worker must embed the new wish before it can affect scores.
    vector = job_index.embed([text])[0]
    store.meta_set(WISH_KEY, json.dumps({"digest": digest, "vector": [round(float(x), 5) for x in vector]}))
    return vector


def label(job, fresh_verdict: bool, reason: str | None = None) -> tuple[float, float] | None:
    """(score 0-100, weight) for what this account or its AI verdict says about a vacancy."""
    vote = job["vote"] or 0
    if vote > 0:
        return 95.0, 3.0
    if (vote < 0 or job["status"] == "ignored") and reason and reason != "soort":
        return None
    if vote < 0:
        return 5.0, 3.0
    if job["status"] in POSITIVE_STATUSES:
        return 85.0, 2.0
    if job["status"] == "ignored":
        return 15.0, 2.0
    if fresh_verdict:
        return float(job["match_score"]), 1.0
    return None


def _percentile(values: np.ndarray) -> np.ndarray:
    if len(values) < 2:
        return np.full(len(values), 50.0)
    # Tied vectors carry identical evidence, regardless of vacancy insertion order.
    _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    midpoints = counts.cumsum() - (counts + 1) / 2
    return midpoints[inverse] / (len(values) - 1) * 100.0


def scores(jobs, preferences: dict, is_fresh, create_wish: bool = True) -> dict[int, float]:
    """Taste per job id, 0-100; empty when there is no index yet."""
    index = job_index.load()
    if index is None:
        return {}
    ids, matrix = index[0], index[1]
    checked = isinstance(index, job_index.Index)
    row_of = index.rows if checked else {int(job_id): row for row, job_id in enumerate(ids)}
    present: list[int] = []
    labelled = []
    reasons = feedback.negative_reasons()
    for job in jobs:
        job_id = job["id"]
        row = row_of.get(job_id)
        if row is None or (checked and (
            (job["source_id"] or "").lower().startswith("import:")
            or index.hashes[row] != (job["content_hash"] or "")
        )):
            continue
        if found := label(job, is_fresh(job), reasons.get(job_id)):
            labelled.append((len(present), found))
        present.append(job_id)
    if not present:
        return {}
    indices = np.fromiter((row_of[i] for i in present), np.intp, len(present))
    parts: list[tuple[float, np.ndarray]] = []

    wish = wish_vector(preferences) if create_wish else wish_vector(preferences, create=False)
    if wish is not None and wish.shape[0] == matrix.shape[1]:
        affinity = np.empty(len(present), dtype=np.float32)
        for start in range(0, len(present), ROWS_AT_ONCE):
            part = slice(start, start + ROWS_AT_ONCE)
            affinity[part] = matrix[indices[part]].astype(np.float32, copy=False) @ wish
        parts.append((0.4, _percentile(affinity)))

    if len(labelled) >= MIN_LABELS:
        positions = np.asarray([position for position, _ in labelled], dtype=np.intp)
        values = np.asarray([found[0] for _, found in labelled], dtype=np.float32)
        weights = np.asarray([found[1] for _, found in labelled], dtype=np.float32)
        k = min(NEIGHBOURS, len(positions) - 1)
        judged = matrix[indices[positions]].astype(np.float32, copy=False)
        neighbours = np.empty(len(present), dtype=np.float32)
        # In pieces: every vacancy against every judgement at once is a table of catalogue x
        # judgements, 580 MB and four seconds at 1,500 judgements, inside the web process
        # that handles the vote. The answer is the same.
        batch = min(ROWS_AT_ONCE, max(1, MAX_SIMILARITIES // len(positions)))
        for start in range(0, len(present), batch):
            stop = min(start + batch, len(present))
            similarity = matrix[indices[start:stop]].astype(np.float32, copy=False) @ judged.T
            own = np.nonzero((positions >= start) & (positions < stop))[0]
            similarity[positions[own] - start, own] = -np.inf  # nobody is their own neighbour
            np.negative(similarity, out=similarity)
            nearest = np.argpartition(similarity, k - 1, axis=1)[:, :k].copy()
            closeness = np.clip(-np.take_along_axis(similarity, nearest, axis=1), 0.01, None) * weights[nearest]
            neighbours[start:stop] = (closeness * values[nearest]).sum(axis=1) / closeness.sum(axis=1)
        parts.append((0.6, neighbours))

    if not parts:
        return {}
    total = sum(weight for weight, _ in parts)
    blended = np.asarray(sum(weight * values for weight, values in parts)) / total
    return {job_id: round(float(value), 1) for job_id, value in zip(present, blended, strict=True)}
