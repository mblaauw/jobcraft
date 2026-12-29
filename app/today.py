"""The overview: what to do today to get closer to an interview, and what is new.

Everything here is derived from what is already stored (the application board, the
ranking, the profile): it costs no AI and is never older than the page.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from . import (
    applications,
    career_position,
    document_contact,
    matching,
    onboarding,
    profile,
    ranking,
    store,
    systemone,
    tenancy,
)
from .scoring import reasons
from .util import now_local

MAX_TASKS = 5
VISIT_KEY = "overview_last_visit"
WEEKDAYS = ("ma", "di", "wo", "do", "vr", "za", "zo")
MONTHS = ("jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec")


def when(days: int, moment: date) -> str:
    """"vandaag", "morgen", "do 6 nov": how people talk about a deadline."""
    if days == 0:
        return "vandaag"
    if days == 1:
        return "morgen"
    return f"{WEEKDAYS[moment.weekday()]} {moment.day} {MONTHS[moment.month - 1]}"


def _who(card: dict) -> str:
    job = card["job"]
    return job["company"] or job["title"] or "deze werkgever"


def tasks(columns: list[dict], today: date | None = None) -> list[dict]:
    """At most five things, most urgent first, each with one button."""
    today = today or now_local().date()
    found: list[tuple[int, int, dict]] = []
    for column in columns:
        status = column["status"]
        for card in column["cards"]:
            job = card["job"]
            due = card.get("due")
            board_link = f"/sollicitaties#sollicitatie-{job['id']}"
            if applications.reminder_paused(card, today):
                continue
            deadline = due and due["days"] >= 0
            tag = f"Deadline {when(due['days'], date.fromisoformat(due['date']))}" if deadline else ""
            urgent = bool(deadline and due["days"] <= 2)
            # A confirmed date comes before optional practice, regardless of the stage.
            days = due["days"] if deadline else date.max.toordinal()
            if status == "interview":
                found.append((days, 100, {
                    "title": f"Bereid je gesprek bij {_who(card)} voor",
                    "why": "Ken de vragen die je kunt verwachten en weet wat je zelf wilt vragen.",
                    "href": f"/jobs/{job['id']}#inzicht", "label": "Bereid je voor", "tag": tag or "Gesprek",
                    "urgent": urgent,
                }))
            elif status == "offer":
                found.append((days, 95, {
                    "title": f"Beslis over het aanbod van {_who(card)}",
                    "why": "Vraag bedenktijd en leg het naast wat je zocht voordat je ja zegt.",
                    "href": board_link, "label": "Bekijk het aanbod", "tag": tag or "Aanbod", "urgent": urgent,
                }))
            elif status == "saved":
                if (due and due["days"] < 0) or (not due and not card.get("planned")):
                    continue
                ready = card["documents"]["cv"] and card["documents"]["letter"]
                if not due and card.get("apply_by"):
                    tag = f"Controleer de sluitingsdatum ({card['apply_by']})"
                found.append((days, 55 if ready else 45, {
                    "title": f"{'Verstuur' if ready else 'Maak'} je sollicitatie voor {job['title'] or _who(card)}",
                    "why": (f"{_who(card)}. Controleer je cv en brief voordat je ze zelf verstuurt." if ready else f"{_who(card)}. Kijk welke documenten de werkgever vraagt."),
                    "href": f"/jobs/{job['id']}/sollicitatie" if ready else f"/jobs/{job['id']}",
                    "label": "Bekijk documenten" if ready else "Bekijk vacature",
                    "tag": tag,
                    "urgent": urgent,
                }))
            elif status == "applied" and deadline:
                found.append((days, 60, {
                    "title": f"Controleer je sollicitatie bij {_who(card)}",
                    "why": "Je hebt een deadline ingevuld. Kijk wat je nog moet doen.",
                    "href": board_link, "label": "Bekijk sollicitatie", "tag": tag, "urgent": urgent,
                }))
            elif status == "applied" and (card.get("days_here") or 0) >= applications.FOLLOW_UP_DAYS:
                found.append((days, 60, {
                    "title": f"Neem contact op met {_who(card)}",
                    "why": f"Je reageerde {card['days_here']} dagen geleden. Vraag gerust naar de planning.",
                    "href": board_link, "label": "Zo pak je het aan", "tag": "Nabellen",
                }))
    if profile.pending_draft():
        found.append((date.max.toordinal(), 40, {
            "title": "Bekijk het voorstel voor je profiel",
            "why": "Je laatste antwoorden zijn verwerkt. Je ziet eerst wat er verandert.",
            "href": "/profile?tab=notities#bijwerken", "label": "Bekijk het voorstel", "tag": "",
        }))
    found.sort(key=lambda item: (item[0], -item[1]))
    return [task for _days, _weight, task in found[:MAX_TASKS]]


def week(columns: list[dict], today: date | None = None) -> dict:
    """Momentum: what went out this week, what is waiting, what led to a talk."""
    today = today or now_local().date()
    start = (today - timedelta(days=today.weekday())).isoformat()
    sent_week = sum(
        1
        for column in columns
        for card in column["cards"]
        if start <= ((card.get("milestones") or card.get("since") or {}).get("applied") or "") <= today.isoformat()
    )
    count = {column["status"]: len(column["cards"]) for column in columns}
    return {
        "sent_week": sent_week,
        "waiting": count["applied"],
        "talks": count["interview"],
        "rate": applications.funnel(columns)["rate"],
    }


SITTING = timedelta(minutes=30)
VISIT_MARK_KEY = "overview_new_since"


def last_visit() -> str | None:
    """Since when a vacancy counts as new on the overview: the last view of the previous sitting.

    Views less than half an hour apart are one sitting and keep the same mark. Every action
    on the overview comes back to it, and so does Back from a vacancy; if each view moved the
    mark, saving one of five new vacancies would turn the other four into "nothing new"."""
    now = datetime.now(UTC)
    previous = store.meta_get(VISIT_KEY)
    store.meta_set(VISIT_KEY, now.isoformat())
    try:
        same_sitting = bool(previous) and now - datetime.fromisoformat(previous) < SITTING
    except ValueError:
        same_sitting = False
    if same_sitting:
        return store.meta_get(VISIT_MARK_KEY) or None
    store.meta_set(VISIT_MARK_KEY, previous or "")
    return previous


def new_matches(limit: int, since: str | None) -> tuple[list[dict], int]:
    """The best new vacancies within reach, and how many arrived since the last visit.

    Picking and counting run in SQL on the stored travel estimates, like the job list,
    so the page never walks every vacancy.
    """
    digest, signal_digest = matching.current_digest(), systemone.signals_digest()
    picks = [
        ranking.for_display(job, digest, signal_digest)
        for job in store.list_jobs_page(limit, 0, "new", sort="rank", within_travel=True, only_unvoted=True)
    ]
    preferences = profile.read_preferences()
    for item in picks:
        item["reason_line"] = reasons.reason_line(item, preferences)
        item["check"] = reasons.check_next(item, preferences)
        item["travel"] = ranking.travel_of(item)
        item["is_new"] = bool(since and (item["first_seen"] or "") > since)
        item["signals"] = ranking.signals_of(item)
    if not since:
        return picks, 0
    counts = store.job_status_counts(list_filters={"seen_after": since}, only_unvoted=True)
    total, far = counts.get("new", (0, 0))
    return picks, total - far


def tip() -> str:
    """The first of "what pays off most this week" from the position analysis, if there is one."""
    position = career_position.load() or {}
    steps = position.get("best_next_steps") or []
    return str(steps[0]) if steps else ""


def summary(task_list: list[dict], fresh: int) -> str:
    """One sentence that says what today is about."""
    parts = []
    if task_list:
        parts.append("één ding om te doen" if len(task_list) == 1 else f"{len(task_list)} dingen om te doen")
    if fresh:
        parts.append("één nieuwe vacature die past" if fresh == 1 else f"{fresh} nieuwe vacatures die passen")
    if not parts:
        return "Niets dringends vandaag. Een goed moment om nieuwe vacatures te bekijken."
    text = " en ".join(parts)
    return f"Vandaag: {text}."


def start_state() -> str:
    """open: the quick start lacks its essentials; questions: only the optional questions are left."""
    if tenancy.user_id() == tenancy.LEGACY_ID or store.meta_get("start_finished_at"):
        return "done"  # the first account predates the quick start
    if not onboarding.swipe_queue() and (int(store.meta_get("start_swipe_done") or 0) or onboarding.exchanges_saved()):
        return "questions"
    return "open"


def first_name() -> str:
    """The first name from Jouw gegevens; a username is not a name to greet someone by."""
    words = document_contact.load()["name"].split()
    return words[0] if len(words) >= 2 else ""
