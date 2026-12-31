"""web_helpers responsibilities extracted without route changes."""

from __future__ import annotations

import difflib
import json
import logging
from datetime import UTC, datetime
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

from . import (
    career_position,
    config,
    geo,
    private_notes,
    profile,
    profile_check,
    store,
    tasks,
    tenancy,
)

log = logging.getLogger("jobcraft")



def _profile_meta() -> dict:
    exists = profile.profile_exists()
    updated = store.profile_updated()
    if exists and not updated:
        updated = datetime.fromtimestamp(
            config.user_path(profile.PROFILE_FILE).stat().st_mtime, UTC
        ).isoformat()
    return {"exists": exists, "updated": updated}



def _profile_context(**extra) -> dict:
    from .workflows import proposal_failure

    status = store.meta_get("bootstrap_status") or "idle"
    draft_pair = profile.pending_draft()
    draft = draft_pair[1] if draft_pair else None
    current = profile.read_profile()
    diff = ""
    if draft:
        diff = "\n".join(
            difflib.unified_diff(
                current.splitlines(),
                draft["profile_md"].splitlines(),
                fromfile="huidige profile.md",
                tofile="voorstel",
                lineterm="",
            )
        )
    sections = profile.split_sections(current)
    context = {
        "profile_md": current,
        "profile_sections": sections,
        "profile_warnings": profile_check.warnings(current),
        "preferences": profile.read_preferences(),
        "editor_chars": len(current),
        "editor_lines": (current.count("\n") + 1) if current else 0,
        "versions": store.list_profile_versions(20),
        "seed": profile.seed_status(),
        "bootstrap_status": status,
        "proposal_failure": proposal_failure(status),
        "proposal_full": store.meta_get("consolidation_full") == "1",
        "bootstrapped_at": store.meta_get("profile_bootstrapped_at"),
        "usage": store.usage_total(),
        "draft": draft,
        "draft_diff": diff,
        "draft_profile_text": draft["profile_md"] if draft else "",
        "draft_preferences_text": (
            json.dumps(draft["preferences"], indent=2, ensure_ascii=False) if draft else ""
        ),
        "new_answer_chars": len(profile.new_answer_log()),
    }
    if extra.get("tab") == "notities":
        context["notes"] = private_notes.load()
        context["kept_sections"] = [part for part in sections if part["text"] and part["private"]]
    context.update(extra)
    context["position"] = career_position.load()
    context["position_status"] = career_position.status()
    context["cv_checks"] = career_position.cv_checks(current) if current else []
    context["place_labels"] = sorted(set(geo.PLACE_LABELS.values()), key=str.casefold)
    return context



def _jobs_return_target(url: str) -> str:
    """Keep list/detail context without permitting external or unrelated redirects."""
    if (
        url != url.strip()
        or url.startswith("//")
        or "\\" in url
        or any(ord(char) < 32 for char in url)
    ):
        return "/jobs"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "/jobs"
    valid_path = parts.path in ("/", "/jobs", "/jobs/doorlopen", "/sollicitaties") or (  # "/": choices made on the overview
        parts.path.startswith("/jobs/") and parts.path.removeprefix("/jobs/").isdigit()
    )
    return url if not parts.scheme and not parts.netloc and valid_path else "/jobs"


def remembered_list(request, return_to: str) -> str:
    """The list someone came from. No address in the link (back from the studio, after an action):
    the one remembered for this account, never another account's in the same browser."""
    owner, _, kept = unquote(request.cookies.get("jobs_return", "")).partition("|")
    target = _jobs_return_target(return_to or (kept if owner == tenancy.user_id() else ""))
    known = target == "/#vijf" or urlsplit(target).path in ("/jobs", "/jobs/doorlopen", "/sollicitaties")
    return target if known else "/jobs"


def remember_list(response, target: str) -> None:
    response.set_cookie("jobs_return", quote(f"{tenancy.user_id()}|{target}", safe=""), max_age=6 * 3600,
                        httponly=True, samesite="lax", path="/jobs", secure=config.cookie_secure())


def _with_done(url: str, job_id: int, done: str) -> str:
    """Back on the vacancy itself: say what just happened and land at its buttons."""
    parts = urlsplit(url)
    if parts.path != f"/jobs/{job_id}":
        return url
    query = [(key, value) for key, value in parse_qsl(parts.query) if key != "gedaan"] + [("gedaan", done)]
    return parts._replace(query=urlencode(query), fragment="acties").geturl()


def refresh_travel_for_page() -> None:
    """Travel times for a list: the best-ranked vacancies now, the rest of a large backlog
    (a new account, a move) by the worker, so no page waits on the whole catalogue."""
    from .scoring import signals

    if signals.refresh_travel(signals.PAGE_TRAVEL_BATCH) >= signals.PAGE_TRAVEL_BATCH:
        tasks.enqueue("rerank", owner=tenancy.user_id(), dedupe_key=f"rerank:{tenancy.user_id()}")
