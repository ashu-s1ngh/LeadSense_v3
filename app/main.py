import logging
import os
from errno import EINVAL
from urllib.parse import urlsplit
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.api import leads, agency
from app.core.body_limit import BodyLimitMiddleware
from app.core.config import settings
from app.core.host_check import HostCheckMiddleware
from app.core.security_headers import SecurityHeadersMiddleware
from app.core.uncaught_errors import UncaughtErrorMiddleware
from contextlib import asynccontextmanager
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from app.db.models import Lead
from app.db.session import get_db
from app.services.automation import auto_sync_github_gigs
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path

logger = logging.getLogger(__name__)

# The folder of the dashboard page, found from the place of this file: the folder the server is started in may be any.
DASHBOARD_DIR = Path(__file__).resolve().parent.parent / "frontend"

def dashboard_files(directory: Path = DASHBOARD_DIR) -> StaticFiles:
    """Serves the files of one folder, `index.html` for the folder itself, to `GET` and `HEAD` only.
    Starlette keeps a request inside the folder. Invalid Windows paths are treated as not found; a link that leads
    out of the folder is not followed, and a folder that is not there stops the start."""
    return DashboardStaticFiles(directory=directory, html=True)


class DashboardStaticFiles(StaticFiles):
    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        try:
            return super().lookup_path(path)
        except OSError as error:
            # Windows reports an overlong or otherwise invalid path as EINVAL instead of ENAMETOOLONG.
            if os.name == "nt" and error.errno == EINVAL:
                return "", None
            raise

def build_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler()
    if settings.SCHEDULER_ENABLED:
        scheduler.add_job(
            auto_sync_github_gigs,
            'interval',
            minutes=settings.SYNC_INTERVAL_MINUTES,
            misfire_grace_time=settings.SYNC_INTERVAL_MINUTES * 60,
            id='github_sync',
            max_instances=1,  # a slow run must never overlap the next one
            coalesce=True,  # multiple missed runs within the grace period collapse into one
        )
    return scheduler

def docs_urls() -> dict[str, str | None]:
    """The three arguments of `FastAPI(...)` for the pages that describe the API and the schema they read.
    All three are `None`, which is off, unless the setting is `True` itself: then they are FastAPI's own paths.
    Any other value is off, a text such as "false" too, which would count as true if it were only asked whether
    it is empty. All three are named: without the schema the pages are off as well, but none is left to that."""
    on = settings.API_DOCS_ENABLED is True
    return {
        "docs_url": "/docs" if on else None,
        "redoc_url": "/redoc" if on else None,
        "openapi_url": "/openapi.json" if on else None,
    }

# Nothing else sets logging up: under uvicorn the root logger has no handler, so the app's INFO lines are dropped
# and its warnings are printed bare, without time, level or name. One handler, built once: `addHandler` of the same
# handler twice keeps one. `propagate` is left alone, so a handler on the root (pytest's `caplog`) sees every record.
# The scheduler's own lines go the same way from WARNING up (a missed run, a job that raised), so they can be placed
# in time; its INFO lines (job added, job executed) repeat the job's own and stay out.
# The level of the app's lines is the setting `LOG_LEVEL`, read at each setup. The scheduler's is not: lower, its lines
# would repeat the job's own; at ERROR a missed run would be lost, its one line that says a sync did not happen.
LOG_HANDLER = logging.StreamHandler()
LOG_HANDLER.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

def setup_logging() -> None:
    logger = logging.getLogger("app")
    logger.addHandler(LOG_HANDLER)
    logger.setLevel(settings.LOG_LEVEL)
    scheduler_logger = logging.getLogger("apscheduler")
    scheduler_logger.addHandler(LOG_HANDLER)
    scheduler_logger.setLevel(logging.WARNING)

def undo_logging() -> None:
    logger = logging.getLogger("app")
    logger.removeHandler(LOG_HANDLER)
    logger.setLevel(logging.NOTSET)
    scheduler_logger = logging.getLogger("apscheduler")
    scheduler_logger.removeHandler(LOG_HANDLER)
    scheduler_logger.setLevel(logging.NOTSET)

@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    scheduler = build_scheduler()
    scheduler.start()
    yield
    scheduler.shutdown()
    undo_logging()

app = FastAPI(
    title=f"{settings.PROJECT_NAME} API",
    description="Personal developer opportunity discovery & skill progression engine",
    version="0.1.0",
    lifespan=lifespan,
    **docs_urls(),
)

# Added first, so it is the innermost: the 500 it makes for an error nobody caught leaves through every layer below,
# so it closes the connection while a body is unread and carries the CORS and the security headers like any other
# answer. It raises the error again, so the server still logs it.
app.add_middleware(UncaughtErrorMiddleware)

# Added before the layers that judge a request, so it runs after them: another site's write still gets its 403, and
# the dashboard's browser may read the 413 because CORS adds its headers to it. Neither of those layers reads the body.
app.add_middleware(BodyLimitMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    allow_headers=["Accept", "Content-Type", "Authorization", "X-API-Key"],
)

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

@app.middleware("http")
async def reject_foreign_origin_writes(request: Request, call_next):
    # CORS only hides the answer from other sites; the browser still sends the request.
    origin = request.headers.get("origin")
    if request.method not in SAFE_METHODS and request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        return JSONResponse(status_code=403, content={"detail": "Origin not allowed"}, headers={"Connection": "close"})
    if request.method not in SAFE_METHODS and origin is not None:
        try:
            origin_parts = urlsplit(origin)
            request_parts = urlsplit(str(request.url))
            origin_port = origin_parts.port
            request_port = request_parts.port
            if origin_port is None:
                origin_port = 443 if origin_parts.scheme == "https" else 80
            if request_port is None:
                request_port = 443 if request_parts.scheme == "https" else 80
            same_origin = (
                origin_parts.scheme == request_parts.scheme
                and origin_parts.hostname is not None
                and origin_parts.hostname.lower() == (request_parts.hostname or "").lower()
                and origin_port == request_port
                and not (origin_parts.path or origin_parts.query or origin_parts.fragment)
                and origin_parts.username is None
                and origin_parts.password is None
            )
        except ValueError:
            same_origin = False
        if not same_origin and origin.lower() not in settings.CORS_ORIGINS:
            # This answer never reaches the body-limit layer, and that site's page may still be sending a body:
            # left open, the server would take in the rest of it, however long.
            return JSONResponse(status_code=403, content={"detail": "Origin not allowed"}, headers={"Connection": "close"})
    return await call_next(request)

# Added after every layer that judges or reads a request, so it runs before them and none of them sees a request
# under a name that is not ours: its 400 gets no CORS headers, the origin check does not run, and the router builds
# no redirect from that name.
# So it also answers before the body-limit layer, and closes the connection itself, as the 403 above does.
app.add_middleware(HostCheckMiddleware, allowed_hosts=settings.ALLOWED_HOSTS)

# Added last, so it is the outermost: every answer passes it on its way out, the refusals of the layers above
# included, and each carries the same table of security headers. It only adds to an answer; it lets every request in.
app.add_middleware(SecurityHeadersMiddleware)

# Error types whose message is a fixed sentence or holds only our own limits. Any other type gets a fixed
# message: built-in texts can quote the server's pattern or a piece of the input.
PLAIN_ERROR_TYPES = frozenset({
    "missing", "extra_forbidden", "model_attributes_type", "json_invalid",
    "string_type", "string_too_short", "string_too_long", "list_type", "too_long",
    "url_type", "url_parsing", "url_scheme", "url_too_long", "url_not_https", "url_has_credentials", "url_not_public",
    "literal_error",
    "text_has_control_characters", "source_not_manual", "greater_than_equal", "less_than_equal",
})

# The longest name in `loc` that is given back whole. A lead's longest field name has 13 characters, so every
# misspelling of a real field is still named in full.
LOC_PART_MAX = 64

def short_loc(loc) -> list:
    """The place of an error, with every name cut to its first `LOC_PART_MAX` characters: the name of an unknown key
    is the caller's own text and may be as long as the body. Cut by characters, so no character is cut in two;
    nothing is added behind a cut name, and a number (a place in a list) stays a number."""
    return [part[:LOC_PART_MAX] if isinstance(part, str) else part for part in loc]

# The most errors one answer lists. Every unknown key is an error of its own: 5,000 short ones in a body of 55 KB
# got an answer of 440 KB. A lead that is honestly wrong holds 24 faults at most (four texts and 20 tags), so it is
# still told all of them, with a few misspelt keys beside.
ERRORS_MAX = 32
# Follows the listed errors when there were more: a caller who mends those knows why the next answer may be a 422
# again. A fixed text of ours, in the shape of the entries before it; it is about no place, so its `loc` is empty.
MORE_ERRORS = {"type": "more_errors", "loc": [], "msg": "Further errors are not listed"}

@app.exception_handler(RequestValidationError)
async def hide_input_in_validation_errors(request: Request, exc: RequestValidationError):
    # The default answer repeats what was sent (`input`, `ctx`): as large as the request, passwords included.
    found = exc.errors()
    errors = [
        {"type": error["type"], "loc": short_loc(error["loc"]), "msg": error["msg"] if error["type"] in PLAIN_ERROR_TYPES else "Invalid value"}
        for error in found[:ERRORS_MAX]
    ]
    if len(found) > ERRORS_MAX:
        errors.append(MORE_ERRORS)
    return JSONResponse(status_code=422, content={"detail": errors})

app.include_router(leads.router)
app.include_router(agency.router)

@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse(url="/dashboard/", status_code=307)

@app.get("/health")
async def health_check(db: AsyncSession = Depends(get_db)):
    try:
        await db.execute(select(Lead.id).limit(1))
    except SQLAlchemyError as error:
        logger.warning("Database health check failed: %s", type(error).__name__)
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "healthy", "database": "connected"}

# The page, from the API's own address: opened there it needs no second server. Mounted after every route, so it
# stands in front of none; it answers only below `/dashboard/`, where no route is. The layers above stand in front
# of it as of every route, and its answers carry the security headers.
app.mount("/dashboard", dashboard_files(), name="dashboard")
