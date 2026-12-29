"""Shared file and metadata boundaries for account exports and host backups."""

import re
from pathlib import PurePosixPath

_TYPES = {
    "jobs": {".docx", ".pdf", ".json", ".txt", ".md"},
    "profile": {".json", ".md"},
    "templates": {".docx", ".json", ".jpg", ".jpeg", ".png"},
    "seed": {".docx", ".jpg", ".jpeg", ".png", ".md"},
}
_JOB_KEY = re.compile(
    r"(?:(?:application|judgement|plan|job_facts|clean_rank|doc_status|verdict_wanted):"
    r"|insight(?:_status)?:[^:]+:|document_sequence:)([0-9]{1,18})(?::.*)?"
)


def job_reference(key: str) -> int | None:
    match = _JOB_KEY.fullmatch(key)
    return int(match[1]) if match else None


def published(parts: tuple[str, ...], *, directory=False, own_logs=False) -> bool:
    """Only known workspace artifacts. The caller checks file types and ownership."""
    if not parts or any(part.startswith(".") or "\\" in part for part in parts):
        return False
    if own_logs and parts[0] in {"ai-log", "activity"}:
        return len(parts) == 2 and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}\.jsonl", parts[1]))
    if parts[0] not in _TYPES:
        return False
    if {s.casefold() for s in parts} & {
        "vacancy-readings", "ai-log", "http-cache", "backups", "bootstrap-accounts.json", "feedback.json"
    }:
        return False
    if directory:
        return True
    return len(parts) >= 2 and PurePosixPath(parts[-1]).suffix.lower() in _TYPES[parts[0]]
