"""Daily summary: in the app always, by email only when the operator set up SMTP."""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from html import escape

from . import ranking, store, tenancy
from .config import env, number
from .util import now_local


def smtp_configured() -> bool:
    return bool(env("SMTP_HOST") and env("SMTP_FROM"))


def settings() -> dict:
    return {
        "email": store.meta_get("digest_email") or "",
        "enabled": store.meta_get("digest_enabled") == "1",
    }


def top_jobs(limit: int = 5) -> list[dict]:
    """Best new vacancies since the last email, with no AI call."""
    since = store.meta_get("digest_last_sent") or ""
    return store.list_jobs_page(
        limit, 0, "new", sort="rank", within_travel=True, only_unvoted=True, list_filters={"seen_after": since}
    )


def compose(jobs: list[dict], to_address: str) -> EmailMessage:
    base = env("APP_BASE_URL").rstrip("/")
    message = EmailMessage()
    message["Subject"] = "1 nieuwe vacature voor je" if len(jobs) == 1 else f"{len(jobs)} nieuwe vacatures voor je"
    message["From"] = env("SMTP_FROM")
    message["To"] = to_address
    # Without a public address a link could only point nowhere.
    lines = [
        f"- {job['title']} · {job['company'] or 'Onbekende organisatie'}"
        + (f"\n  {base}/jobs/{job['id']}" if base else "")
        for job in jobs
    ]
    message.set_content("Dit zijn je beste nieuwe vacatures:\n\n" + "\n".join(lines))
    items = "".join(
        "<li>"
        + (
            f'<a href="{escape(base, quote=True)}/jobs/{job["id"]}">{escape(job["title"] or "")}</a>'
            if base
            else escape(job["title"] or "")
        )
        + f" · {escape(job['company'] or 'Onbekende organisatie')}</li>"
        for job in jobs
    )
    message.add_alternative(
        f"<p>Dit zijn je beste nieuwe vacatures:</p><ul>{items}</ul>", subtype="html"
    )
    return message


def deliver(message: EmailMessage) -> None:
    host, port = env("SMTP_HOST"), number("SMTP_PORT")
    accepted = False
    try:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if env("SMTP_USER"):
                smtp.login(env("SMTP_USER"), env("SMTP_PASSWORD"))
            smtp.send_message(message)
            accepted = True
    except OSError:
        # SMTP may reject QUIT after accepting DATA. Retrying would duplicate delivery.
        if not accepted:
            raise


def send_if_due() -> str:
    """Runs inside the owner's scope; never sends twice a day or an empty message."""
    today = now_local().date().isoformat()
    preferences = settings()
    if not (preferences["enabled"] and preferences["email"] and smtp_configured()):
        return "off"
    if store.meta_get("digest_last_date") == today:
        return "already"
    ranking.refresh_travel()
    jobs = top_jobs()
    if not jobs:
        store.meta_set("digest_last_date", today)
        return "empty"
    deliver(compose(jobs, preferences["email"]))
    store.meta_set("digest_last_date", today)
    store.meta_set("digest_last_sent", max(job["first_seen"] or "" for job in jobs))
    store.count_event("digests_sent")
    return f"sent:{tenancy.user_id()}"
