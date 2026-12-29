"""One shared renderer; lazy CSRF binding avoids authentication import cycles."""

import hashlib
from datetime import UTC, datetime

from fastapi.templating import Jinja2Templates
from jinja2 import pass_context

from . import config, profile, profile_view, tenancy
from .util import LOCAL_TZ

templates = Jinja2Templates(directory=str(config.TEMPLATES_DIR))


def _asset_version() -> str:
    digest = hashlib.sha256()
    for path in sorted(config.STATIC_DIR.glob("*")):
        if path.suffix in {".js", ".css", ".svg"}:
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


templates.env.globals["asset_version"] = _asset_version()


def _amsterdam(value):
    """Convert a UTC ISO timestamp to the account's local Europe/Amsterdam time."""
    if not value:
        return value
    try:
        text = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(LOCAL_TZ).isoformat()
    except ValueError:
        return value


def _csrf_input(request):
    from .auth import csrf_input

    return csrf_input(request)


def ai_available() -> bool:
    from . import runtime

    return getattr(runtime.manager, "client", None) is not None


def _owns_page(context) -> bool:
    """The outer 500 handler can still see request.state.user after the scope has ended."""
    user = getattr(context["request"].state, "user", None)
    return user is not None and tenancy.current() is not None and user["id"] == tenancy.user_id()


@pass_context
def _new_match_count(context) -> int:
    from . import notifications

    return notifications.badge_count() if _owns_page(context) else 0


@pass_context
def _open_coach_count(context) -> int:
    from . import cv_ai

    return cv_ai.open_count() if _owns_page(context) else 0


def _has_profile(user: dict) -> bool:
    """Whether the signed-in account looks for work; the rail must never take a page down."""
    try:
        return tenancy.current() is not None and user["id"] == tenancy.user_id() and profile.seeker(user)
    except Exception:
        return False


@pass_context
def _background_work(context) -> dict:
    from . import background_work

    try:
        if _owns_page(context):
            return background_work.overview()
    except Exception:  # A status strip must never take a page down.
        pass
    return {"running": [], "done": []}


def _judgement_reasons() -> dict:
    from . import judgements

    return judgements.REASONS


templates.env.globals["ai_available"] = ai_available
templates.env.globals["background_work"] = _background_work
templates.env.globals["judgement_reasons"] = _judgement_reasons
templates.env.globals["csrf_input"] = _csrf_input
templates.env.globals["new_match_count"] = _new_match_count
templates.env.globals["account_has_profile"] = _has_profile
templates.env.globals["open_coach_count"] = _open_coach_count
templates.env.filters["amsterdam"] = _amsterdam
templates.env.filters["prose"] = profile_view.render
templates.env.filters["teaser"] = profile_view.teaser
templates.env.filters["hidden_heading"] = profile.is_hidden_heading
