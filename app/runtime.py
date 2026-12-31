"""runtime responsibilities extracted without route changes."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager

from . import (
    auth,
    config,
    docs,
    feedback,
    job_index,
    llm,
    profile,
    runtime_lock,
    scheduler,
    source_http,
    sources,
    store,
    tasks,
    tenancy,
)
from .config import env, number

log = logging.getLogger("jobcraft")

manager: llm.ServerManager | None = None


class AIUnavailable(RuntimeError):
    """No client has been configured for this process."""


def app_role() -> str:
    role = env("APP_ROLE").strip() or "all"
    if role not in runtime_lock.ROLES:
        raise RuntimeError("APP_ROLE must be all, web or worker.")
    return role


@contextmanager
def _private_files():
    # Both processes enter before any startup writes. Keep owner-only defaults for their lifetime.
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


@contextmanager
def services(role: str) -> Iterator[None]:
    """Start what this role owns. Only a role with the worker runs or resets background work."""
    global manager
    background = role != "web"
    with _private_files(), tenancy.scope(None), runtime_lock.exclusive_data_dir(config.DATA_DIR, role):
        manager = None
        try:
            source_http.STOPPING.clear()
            with runtime_lock.initialization(config.DATA_DIR):
                store.init_db()
                if background:
                    from .store.job_list_filters import backfill_list_facts

                    backfill_list_facts()
                if store.load_token_df() is None:
                    feedback.refresh_document_frequency()
                auth.init_auth()
                sources.ensure_sources_file()
                store.sync_sources(sources.load_sources())
                with tenancy.legacy_scope():
                    profile.ensure_dirs()
                    try:
                        if not docs.CV_TEMPLATE.exists():
                            docs.ensure_templates()
                    except Exception as exc:
                        log.warning("document templates unavailable: %s", exc)
            logging.getLogger("httpx").setLevel(logging.WARNING)
            if background:
                store.recover_interrupted_work()
                tasks.recover_interrupted()
            if not config.APP_SKIP_LLM:
                manager = llm.ServerManager()
                manager.start()
                if manager.client is not None:
                    log.info("LLM client ready")
            if background:
                tasks.start_workers(
                    number("TASK_WORKERS"), resolve_owner=_resolve_task_owner
                )
                scheduler.start()
                if job_index.model_available():
                    tasks.enqueue("index", owner=None, dedupe_key="index")
            yield
        finally:
            source_http.STOPPING.set()
            if background:
                scheduler.stop()
                tasks.stop_workers()
            source_http.STOPPING.clear()
            if manager:
                manager.stop()


@asynccontextmanager
async def lifespan(_app):
    with services(app_role()):
        yield


def _resolve_task_owner(owner: str) -> dict | None:
    user = auth._get_user_by_id(owner)
    return auth._public_user(user) if user is not None and user["active"] else None



def get_manager() -> llm.ServerManager:
    if manager is None or manager.client is None:
        raise AIUnavailable("De AI-hulp is nu niet beschikbaar. Probeer het later opnieuw.")
    return manager
