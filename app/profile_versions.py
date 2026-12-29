"""The profile's history, with what each change actually changed."""

from __future__ import annotations

import difflib
import re
from contextlib import suppress
from datetime import datetime

from . import profile, store
from .workspace_paths import profile_file

MAX_LINES = 30


def _read(row) -> str | None:
    path = profile_file(row["path"], "history")
    return path.read_text() if path else None


def history(limit: int = 15) -> list[dict]:
    """Newest first. Each version is the text before a change; the change made the next newer text."""
    rows = store.list_profile_versions(limit)
    newer = profile.read_profile()
    found = []
    for row in rows:
        before = _read(row)
        lines: list[tuple[str, str]] = []
        if before is not None:
            for line in difflib.unified_diff(before.splitlines(), newer.splitlines(), lineterm="", n=0):
                if line.startswith(("+++", "---", "@@")) or not line[1:].strip():
                    continue
                lines.append(("add" if line[0] == "+" else "del", line[1:]))
            newer = before
        note = row["note"] or ""
        restored = None
        if note.startswith("restored "):
            note, stamp = "Eerdere versie teruggezet", note.removeprefix("restored ")
            if match := re.match(r"^(\d{8}T\d{6}|\d{4}-\d{2}-\d{2}T[^/]+)", stamp):
                with suppress(ValueError):
                    restored = datetime.fromisoformat(match[1]).isoformat()
        found.append({
            "id": row["id"],
            "created_at": row["created_at"],
            "note": note, "restored": restored,
            "added": sum(kind == "add" for kind, _ in lines),
            "removed": sum(kind == "del" for kind, _ in lines),
            "lines": lines[:MAX_LINES],
            "more": max(0, len(lines) - MAX_LINES),
        })
    return found
