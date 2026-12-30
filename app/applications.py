"""Application board: where each application stands, with its deadline and notes."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from . import matching, ranking, store, systemone, vacancy_text
from .store.ingestion import parser_cutoff
from .util import LOCAL_TZ, now_local

OUTCOMES = {
    "rejected": "Afgewezen",
    "accepted": "Aanbod aangenomen",
    "declined": "Aanbod afgeslagen",
    "withdrawn": "Sollicitatie ingetrokken",
}
COLUMNS = (
    ("saved", "Bewaard"),
    ("applied", "Gereageerd"),
    ("interview", "Gesprek"),
    ("offer", "Aanbod"),
    *OUTCOMES.items(),
)
STATUSES = tuple(key for key, _label in COLUMNS)
SENT = ("applied", "interview", "offer", *OUTCOMES)  # past the point a list row may change
REMINDERS = ("active", "done", "tomorrow", "keep")
FOLLOW_UP_DAYS = 7
HINTS = {
    "saved": 'Een herinnering? Kies "Ik wil reageren" of vul een deadline in bij Bijwerken.',
    "applied": "Verstuurd, wacht op antwoord",
    "interview": "Je gesprekken voorbereiden",
    "offer": "Een keuze maken",
    "rejected": "Afgewezen, ingetrokken of een aanbod beantwoord",
}


def _key(job_id: int) -> str:
    return f"application:{job_id}"


def details(job_id: int) -> dict:
    try:
        return json.loads(store.meta_get(_key(job_id)) or "{}")
    except ValueError:
        return {}


def save_details(
    job_id: int, deadline: str, note: str, status: str = "", *, planned: bool = False, reminder: str = "keep"
) -> None:
    try:
        clean = date.fromisoformat(deadline).isoformat() if deadline else ""
    except ValueError as exc:
        raise ValueError("Vul een geldige deadline in of maak het veld leeg.") from exc
    if len(note.strip()) > 2000:
        raise ValueError("Kort je notitie in tot maximaal 2000 tekens.")
    current = details(job_id)
    since = current.get("since") or {}
    today = now_local().date()
    if status == "applied" and "applied" not in since:
        store.count_event("applications")  # once per vacancy: a click back and forth is not a second application
    if status and status != current.get("status"):
        since[status] = today.isoformat()
    status = status or current.get("status", "")
    data = {"deadline": clean, "note": note.strip(), "status": status, "since": since}
    if status == "saved" and planned:
        data["planned"] = True
    if status in ("interview", "applied", "offer"):
        if reminder == "keep" and status == current.get("status") and reminder_paused(current, today):
            data["reminder"] = current["reminder"]
        elif reminder == "tomorrow":
            data["reminder"] = (today + timedelta(days=1)).isoformat()
        elif reminder == "done":
            data["reminder"] = reminder
    store.meta_set(_key(job_id), json.dumps(data, ensure_ascii=False))


def record_status(job_id: int, status: str) -> None:
    """Remember since when an application has this status, wherever it was changed."""
    if status in STATUSES:
        current = details(job_id)
        save_details(
            job_id, current.get("deadline", ""), current.get("note", ""), status,
            planned=bool(current.get("planned")),
        )


def on_the_list(job: dict) -> dict:
    """Working on an application means it belongs on Sollicitaties, where Vandaag finds it."""
    if job["status"] != "new":
        return job
    store.update_job_status(job["id"], "saved")
    record_status(job["id"], "saved")
    ranking.after_vote(job["id"])
    return {**job, "status": "saved"}


def _days_since(card: dict, status: str, today: date) -> int | None:
    try:
        return (today - date.fromisoformat((card.get("since") or {}).get(status, ""))).days
    except ValueError:
        return None


def next_step(status: str, card: dict, today: date | None = None) -> dict:
    """The one thing that most raises the odds for this application right now."""
    today = today or now_local().date()
    job_id = card["job"]["id"]
    studio = f"/jobs/{job_id}/sollicitatie"
    days = _days_since(card, status, today)
    if status in OUTCOMES:
        return {"text": OUTCOMES[status], "urgent": False}
    if reminder_paused(card, today):
        if card["reminder"] == "done":
            return {"text": "Volgende stap afgerond. Pas je status aan als er iets verandert.", "urgent": False}
        return {"text": "Je krijgt morgen weer een herinnering.", "urgent": False}
    if status == "saved":
        if card.get("due") and card["due"]["days"] < 0:
            return {"text": "Controleer of je nog kunt reageren.", "href": f"/jobs/{job_id}", "label": "Bekijk vacature", "urgent": False}
        if not card.get("planned") and not card.get("due"):
            return {"text": "Bewaard voor later.", "href": studio, "label": "Bekijk de mogelijkheden", "urgent": False}
        if not (card["documents"]["cv"] and card["documents"]["letter"]):
            return {"text": "Controleer welke documenten de werkgever vraagt.", "href": studio, "label": "Maak je sollicitatie", "urgent": True}
        return {"text": "Controleer je documenten en verstuur ze zelf. Kies daarna Gereageerd.", "href": studio, "label": "Bekijk documenten", "urgent": True}
    if status == "applied":
        if days is not None and days >= FOLLOW_UP_DAYS:
            return {"text": f"Je reageerde {days} dagen geleden. Vraag gerust naar de planning.", "follow_up": True, "urgent": True}
        return {"text": "Wacht op antwoord. Na een week kun je zelf contact opnemen.", "follow_up": True, "urgent": False}
    if status == "interview":
        return {"text": "Bereid je gesprek voor: de vragen die je kunt verwachten en wat je terugvraagt.", "href": f"/jobs/{job_id}#inzicht", "label": "Bereid je voor", "urgent": True}
    if status == "offer":
        return {"text": "Reageer nog niet meteen. Vraag bedenktijd, en vergelijk het aanbod met wat je zocht.", "urgent": True}
    raise ValueError(f"Unknown status: {status}")


def reminder_paused(card: dict, today: date) -> bool:
    value = card.get("reminder", "")
    return value == "done" or value == (today + timedelta(days=1)).isoformat()


def _deadline(card: dict, today: date) -> dict | None:
    try:
        moment = date.fromisoformat(card.get("deadline") or "")
    except ValueError:
        return None
    days = (moment - today).days
    return {"date": moment.isoformat(), "days": days}


def board() -> list[dict]:
    today = now_local().date()
    columns: dict[str, dict] = {
        status: {"status": status, "label": label, "hint": HINTS[status], "cards": []}
        for status, label in COLUMNS if status not in OUTCOMES
    }
    columns["rejected"] = {"status": "rejected", "label": "Afgerond", "hint": HINTS["rejected"], "cards": []}
    # Asked once for the whole board, not per card: 150 applications took 330 connections.
    kinds, saved = store.document_kinds(), dict(store.meta_like("application:"))
    digest, signal_digest = matching.current_digest(), systemone.signals_digest()
    # Events remember the first submission even if a later correction resets the stage date.
    history: dict[int, dict[str, str]] = {}
    for event in store.list_job_events(kind="status"):
        if event["value"] in SENT:
            try:
                day = datetime.fromisoformat(event["at"]).astimezone(LOCAL_TZ).date()
            except ValueError:
                continue  # Older records may have an invalid date in the backfill.
            history.setdefault(event["job_id"], {}).setdefault(event["value"], day.isoformat())
    cutoff = parser_cutoff()
    for status in STATUSES:
        group = "rejected" if status in OUTCOMES else status
        for row in store.list_jobs(None, status, include_stale=True, sort="newest"):
            row = ranking.for_display(row, digest, signal_digest)
            try:
                own = json.loads(saved.get(_key(row["id"])) or "{}")
            except ValueError:
                own = {}
            has = kinds.get(row["id"], set())
            card = {**own, "job": row, "status": status, "documents": {"cv": "resume" in has, "letter": "motivatie" in has}}
            card["milestones"] = {**(card.get("since") or {}), **history.get(row["id"], {})}
            card["due"] = _deadline(card, today)
            card["snoozed"] = card.get("reminder") != "done" and reminder_paused(card, today)
            card["next"] = next_step(status, card, today)
            card["days_here"] = _days_since(card, status, today)
            card["apply_by"] = vacancy_text.apply_by(row["description"] or "", legacy=row["id"] <= cutoff)
            columns[group]["cards"].append(card)
    for column in columns.values():
        column["cards"].sort(key=lambda card: card.get("deadline") or "9999")
    return list(columns.values())


def funnel(columns: list[dict]) -> dict:
    """Honest numbers: how many got further, only once there is something to say."""
    sent = talks = 0
    for column in columns:
        for card in column["cards"]:
            stages = set(card.get("milestones") or card.get("since") or {})
            stages.add(column["status"])
            sent += bool(stages.intersection(SENT))
            talks += "interview" in stages
    return {"sent": sent, "talks": talks, "rate": round(100 * talks / sent) if sent >= 5 else None}


def reminders(days: int = 7, today: date | None = None) -> list[dict]:
    """Deadlines coming up for applications that are still open."""
    today = today or now_local().date()
    last = (today + timedelta(days=days)).isoformat()
    due = []
    for column in board():
        if column["status"] in OUTCOMES:
            continue
        for card in column["cards"]:
            deadline = card.get("deadline")
            if deadline and deadline <= last:
                due.append({**card, "overdue": deadline < today.isoformat()})
    return sorted(due, key=lambda card: card["deadline"])
