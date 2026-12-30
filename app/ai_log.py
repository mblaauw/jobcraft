"""Per-account AI call metadata. Content logging is an explicit diagnostic opt-in.

One JSON line per call in `<workspace>/ai-log/YYYY-MM-DD.jsonl`. Living in the account's
own folder means an account export and deletion include it without extra code. Files older
than `AI_LOG_DAYS` are removed, so a prompt does not stay around forever.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from . import activity, config, tenancy, workspace_paths
from .config import env, number

log = logging.getLogger("jobcraft.llm")

MAX_FIELD_CHARS = 60_000
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_OWNER = re.compile(r"[\w-]{1,80}")


def _retention_days() -> int:
    try:
        return max(1, number("AI_LOG_DAYS"))
    except ValueError:
        return 30


def content_enabled() -> bool:
    return env("AI_LOG_CONTENT") == "1"


def _directory(owner: str | None = None) -> Path:
    owner = owner or tenancy.user_id()
    if owner == tenancy.LEGACY_ID:
        return config.DATA_DIR / "ai-log"
    return config.DATA_DIR / "users" / owner / "ai-log"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n[... {len(text) - limit} tekens ingekort]"


def prune(owner: str, now: datetime) -> None:
    activity.prune_daily_files(_directory(owner), now, _retention_days())


def record(
    agent: str,
    model: str,
    messages: list[dict],
    output: str = "",
    *,
    usage: dict | None = None,
    duration_ms: int = 0,
    error: str = "",
    ref: str = "",
    limit: int = MAX_FIELD_CHARS,
) -> None:
    """Never let bookkeeping break the call it describes."""
    usage = usage or {}
    log.info(
        "ai call agent=%s model=%s in=%s out=%s ms=%s status=%s",
        agent,
        model,
        usage.get("input_tokens", 0),
        usage.get("output_tokens", 0),
        duration_ms,
        "error" if error else "ok",
    )
    try:
        now = datetime.now(UTC)
        directory = _directory()
        workspace_paths.ensure_directory(directory)
        path = directory / f"{now:%Y-%m-%d}.jsonl"
        if not workspace_paths.regular(path, missing_ok=True):
            return
        new_day = not path.exists()
        row = {
            "at": now.isoformat(),
            "agent": agent,
            "model": model,
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "cost_usd": float(usage.get("cost_usd") or 0.0),
            "duration_ms": duration_ms,
            # Provider errors can quote the request, including personal data.
            "error": "De aanroep is mislukt." if error else "",
        }
        if content_enabled():
            row.update(
                ref=ref,
                input=[
                    {"role": item.get("role"), "content": _clip(str(item.get("content") or ""), limit)}
                    for item in messages
                ],
                output=_clip(output or "", limit),
                error=error[:500],
            )
        line = json.dumps(row, ensure_ascii=False)
        # One write on an append-only file: the web and worker processes cannot interleave.
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.write(descriptor, (line + "\n").encode())
        finally:
            os.close(descriptor)
        if new_day:
            prune(tenancy.user_id(), now)
    except Exception:
        log.exception("could not write the AI log")


def _owners() -> list[str]:
    owners = [tenancy.LEGACY_ID]
    root = config.DATA_DIR / "users"
    if not root.is_symlink() and root.is_dir():
        owners += sorted(path.name for path in root.iterdir() if not path.is_symlink() and (path / "ai-log").is_dir())
    return owners


def recent(limit: int = 100, *, agent: str = "", owner: str = "", model: str = "") -> list[dict]:
    """Newest first over all accounts, without the bulky prompts."""
    files = [
        (path.stem, name, path)
        for name in ([owner] if owner else _owners())
        if _OWNER.fullmatch(name) and workspace_paths.unlinked(_directory(name))
        for path in _directory(name).glob("*.jsonl")
        if _DAY.fullmatch(path.stem) and workspace_paths.regular(path)
    ]
    found: list[dict] = []
    for day in sorted({item[0] for item in files}, reverse=True):
        for _day, name, path in (item for item in files if item[0] == day):
            offset = 0
            with path.open("rb") as handle:
                for raw in handle:
                    start, offset = offset, offset + len(raw)
                    try:
                        row = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    if (agent and row.get("agent") != agent) or (model and row.get("model") != model):
                        continue
                    messages = row.get("input")
                    input_chars = sum(len(str(item.get("content") or "")) for item in messages
                                      if isinstance(item, dict)) if isinstance(messages, list) else 0
                    output_chars = len(str(row.get("output") or ""))
                    row = _metadata(row, name)
                    found.append(
                        {**row, "owner": name, "day": day, "offset": start,
                         "input_chars": input_chars, "output_chars": output_chars}
                    )
        if len(found) >= limit:
            break
    found.sort(key=lambda row: row.get("at") or "", reverse=True)
    return found[:limit]


def _metadata(row: dict, owner: str) -> dict:
    kept = {key: row[key] if isinstance(row.get(key), str) else "" for key in ("at", "agent", "model")}
    for key in ("input_tokens", "output_tokens", "cost_usd", "duration_ms"):
        kept[key] = row[key] if isinstance(row.get(key), (int, float)) else 0
    kept["error"] = "De aanroep is mislukt." if row.get("error") else ""
    if content_enabled() and tenancy.current() and tenancy.user_id() == owner and "ref" in row:
        kept["ref"] = row["ref"]
    return kept


def read(owner: str, day: str, offset: int) -> dict | None:
    """One complete call. The path is built only from validated parts."""
    if not _OWNER.fullmatch(owner) or not _DAY.fullmatch(day) or offset < 0:
        return None
    path = _directory(owner) / f"{day}.jsonl"
    if not workspace_paths.regular(path):
        return None
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            row = json.loads(handle.readline())
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict):
        return None
    visible = _metadata(row, owner)
    if content_enabled() and tenancy.current() and tenancy.user_id() == owner:
        if isinstance(row.get("input"), list):
            visible["input"] = [item for item in row["input"] if isinstance(item, dict)]
        for key in ("output", "error"):
            if isinstance(row.get(key), str):
                visible[key] = row[key]
    else:
        visible["content_hidden"] = "input" in row or "output" in row
    return {**visible, "owner": owner, "day": day, "offset": offset}
