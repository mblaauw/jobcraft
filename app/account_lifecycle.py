"""Coordinate live work and deletion across the web and worker processes."""

import fcntl
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager

from . import config, runtime_lock, tenancy


class AccountBusy(RuntimeError):
    """The owner is still working, or their account is being removed."""


@contextmanager
def access(owner: str | None, *, delete: bool = False, wait: bool = False) -> Iterator[None]:
    if owner is None or owner == tenancy.LEGACY_ID:
        yield
        return
    # Keep the inode outside the workspace: a late waiter must never lock a new
    # file in a directory that deletion just removed. Only the worker may wait.
    name = hashlib.sha256(owner.encode()).hexdigest()
    with runtime_lock._open(config.DATA_DIR / ".account-locks", name) as handle:
        mode = fcntl.LOCK_EX if delete else fcntl.LOCK_SH
        try:
            fcntl.flock(handle, mode if wait else mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AccountBusy("Er loopt nog een taak of verzoek. Probeer het straks opnieuw.") from None
        yield
