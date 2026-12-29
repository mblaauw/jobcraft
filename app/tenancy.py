"""Request-local ownership, also explicitly captured for background tasks."""

from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from types import MappingProxyType

_principal = ContextVar("principal", default=None)
LEGACY_ID = "legacy"


def current():
    return _principal.get()


def _require_user():
    user = current()
    if user is None:
        raise RuntimeError("Personal data requires an explicit account scope")
    return user


def user_id() -> str:
    return _require_user()["id"]


def require_owner(task: dict) -> None:
    """Personal handlers may only run inside the active owner bound by the queue."""
    if current() is None or user_id() != task.get("owner"):
        raise RuntimeError("unknown task owner")


def display_name() -> str:
    user = _require_user()
    return user.get("display_name") or user.get("username") or ""


@contextmanager
def scope(user):
    """Scope an owner explicitly; None clears ownership for shared work."""
    principal = MappingProxyType(dict(user)) if user is not None else None
    if principal is not None:
        owner = principal.get("id")
        if not isinstance(owner, str) or not owner.strip() or owner in (".", "..") or "/" in owner or "\\" in owner:
            raise ValueError("Invalid account identifier")
    token = _principal.set(principal)
    try:
        yield
    finally:
        _principal.reset(token)


def legacy_scope():
    """Explicit access to the original workspace for initialization and local maintenance."""
    return scope({"id": LEGACY_ID, "username": "owner", "display_name": "Owner", "role": "user"})


def capture(function):
    """Freeze the caller's ownership for a newly spawned worker thread."""
    context = copy_context()
    return lambda *args, **kwargs: context.copy().run(function, *args, **kwargs)
