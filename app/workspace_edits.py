"""Short owner-scoped critical sections shared by web, worker and maintenance."""

from __future__ import annotations

import fcntl
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from . import config

_local = threading.local()


@contextmanager
def editing() -> Iterator[None]:
    """Allow nested saves on this thread. Never hold across await or a provider request."""
    directory = config.workspace_dir()
    if getattr(_local, "locked", None) == directory:
        yield
        return
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".edits.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prior = getattr(_local, "locked", None)
        _local.locked = directory
        try:
            yield
        finally:
            _local.locked = prior
