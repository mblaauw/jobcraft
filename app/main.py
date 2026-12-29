"""Application composition: runtime, middleware and route groups."""

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from . import auth, config, cv_model, errors, memory
from . import workflows as workflows  # register the task handlers
from .routers import admin_ai, admin_usage, cv, jobs, judge, pages, start, studio, workspace
from .routers import profile as profile_routes
from .routers import sources as source_routes
from .routers import tasks as task_routes
from .runtime import lifespan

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
