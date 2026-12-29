"""Application composition: runtime, middleware and route groups."""

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from . import (  # noqa: F401
    auth,
    config,
    cv_model,
    docs,
    errors,
    feedback,
    geo,
    interview_state,
    llm,
    matching,
    memory,
    profile,
    ranking,
    runtime_lock,
    scheduler,
    sources,
    store,
    systemone,
    tasks,
    tenancy,
)
from .routers import admin_ai, admin_usage, cv, jobs, judge, pages, start, studio, workspace
from .routers import profile as profile_routes
from .routers import sources as source_routes
from .routers import tasks as task_routes
from .routers.jobs import (  # noqa: F401
    download_document,
    job_detail,
    job_document,
    job_status,
    job_vote,
    jobs_match_route,
    jobs_page,
)
from .routers.pages import admin_page, dashboard, healthz  # noqa: F401
from .routers.profile import (  # noqa: F401
    profile_accept,
    profile_consolidate,
    profile_discard,
    profile_home,
    profile_page,
    profile_restore,
    profile_save,
    profile_save_draft,
)
from .routers.sources import source_preference, source_toggle, sources_page, sources_scan  # noqa: F401
from .routers.tasks import api_task, api_tasks  # noqa: F401
from .runtime import _resolve_task_owner, _session_lock, get_manager, lifespan  # noqa: F401
from .web import templates  # noqa: F401
from .web_helpers import (  # noqa: F401
    _jobs_return_target,
    _profile_context,
    _profile_meta,
)
from .workflows import (  # noqa: F401
    _doc_status,
    _run_bootstrap,
    _run_document,
    _run_match,
    _run_scan,
    _task_consolidate,
    _task_document,
    _task_match,
    _task_rerank,
    _task_scan,
)

# No generated API pages: they list every route, admin ones included, to any signed-in user.
app = FastAPI(title="Jobcraft", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")
app.middleware("http")(auth.middleware)
errors.install(app)
app.add_exception_handler(cv_model.StaleEdit, cv.edit_conflict)
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.middleware("http")(errors.security_headers)
app.middleware("http")(memory.give_back_after_request)
app.include_router(auth.router)
for group in (pages, source_routes, workspace, jobs, judge, profile_routes, cv, task_routes, start, studio, admin_ai, admin_usage):
    app.include_router(group.router)
