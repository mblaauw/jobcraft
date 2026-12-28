"""Owner-local revision checks for profile proposals. Call under the workspace edit lock."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import config, store, tenancy
from .workspace_paths import profile_file, unlinked


class StaleDraft(ValueError):
    """The proposal or the inputs it was made from have changed."""


def source(previous: dict | None = None) -> dict:
    """Compare only answers present at generation. Later appends stay unprocessed."""
    from . import profile

    preferences = profile.read_preferences()
    preferences.pop("updated_at", None)  # may be generated at read time
    path = config.user_path(profile.ANSWER_LOG_FILE)
    log = path.read_bytes() if path.exists() else b""
    rows = store.list_answers()
    if previous is not None:
        log = log[: previous["through"]]
        rows = rows[: previous["rows"]]
    inputs = [
        tenancy.user_id(), profile.read_profile(), preferences, store.meta_get("answer_log_offset"),
        hashlib.sha256(log).hexdigest(), [dict(row) for row in rows],
    ]
    digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return {"digest": digest, "through": len(log), "rows": len(rows)}


def current(snapshot: dict | None) -> bool:
    if not isinstance(snapshot, dict) or any(
        type(snapshot.get(key)) is not int or snapshot[key] < 0 for key in ("through", "rows")
    ):
        return False
    return source(snapshot) == snapshot


def pending(directory: Path) -> tuple[Path, dict] | None:
    raw = store.meta_get("consolidation_draft")
    if raw == "":  # explicitly closed, never resurrect an older proposal
        return None
    if not unlinked(directory):
        return None
    candidates = [raw] if raw else sorted(map(str, directory.glob("consolidation-*.json")), reverse=True)
    for candidate in candidates:
        path = profile_file(candidate, "drafts")
        if path is None:
            continue
        try:
            content = path.read_bytes()
            data = json.loads(content)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("status") == "pending":
            data["draft_key"] = hashlib.sha256(path.name.encode() + content).hexdigest()
            data["stale"] = not current(data.get("source"))
            return path, data
    return None


def checked(draft_key: str, *, discard: bool = False) -> tuple[Path, dict]:
    from . import profile

    pair = profile.pending_draft()
    if pair is None:
        raise StaleDraft
    path, data = pair
    if data.pop("draft_key") != draft_key or (data.pop("stale") and not discard):
        raise StaleDraft
    return path, data
