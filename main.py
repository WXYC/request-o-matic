"""Main application entry point with dependency injection and lifespan management."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from wxyc_fastapi.healthcheck import liveness_router
from wxyc_fastapi.observability import (
    flush_posthog,
    init_error_tracking,
    init_sentry,
    shutdown_posthog,
)

from config.settings import get_settings
from core.dependencies import close_http_client
from core.groq_tracing import install_groq_retry_breadcrumbs
from core.logging import setup_logging
from routers.admin import router as admin_router
from routers.health import build_readiness_router
from routers.parse import router as parse_router
from routers.request import drain_quarantine_tasks
from routers.request import router as request_router
from routers.slack_commands import router as slack_commands_router
from routers.slack_interactivity import router as slack_interactivity_router

load_dotenv()

settings = get_settings()

init_sentry(
    dsn=settings.sentry_dsn,
    service_name="request-o-matic",
    environment=settings.deployment_environment,
    release=settings.app_version,
    # Tracing is off until the Sentry removal (#302). init_sentry defaults this
    # to 1.0; error capture stays on for the parity window (Backend-Service#3415).
    traces_sample_rate=0.0,
)

install_groq_retry_breadcrumbs()

# Configure logging
# In production, log to /app/logs which is writable by appuser
log_file = None
if settings.log_level != "DEBUG":
    log_dir = Path("/app/logs") if Path("/app/logs").exists() else Path("logs")
    log_file = log_dir / "request-o-matic.log"
setup_logging(level=settings.log_level, log_file=log_file)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan with proper startup and shutdown."""
    # Startup
    logger.info(f"Starting {settings.app_name} v{settings.app_version}")
    logger.info(f"Log level: {settings.log_level}")
    logger.info(
        f"Slack integration: {'enabled' if settings.enable_slack_integration else 'disabled'}"
    )
    logger.info(f"Lookup delegation: {'enabled' if settings.lookup_service_url else 'disabled'}")

    yield

    # Shutdown
    logger.info("Shutting down application")
    shutdown_posthog()
    # Quarantine Slack work runs in background tasks on the shared client: let it finish first.
    await drain_quarantine_tasks()
    await close_http_client()
    logger.info("All services shut down")


app = FastAPI(
    title=settings.app_name,
    description="Supplement song requests with structured metadata, album artwork, and library catalog info",
    version=settings.app_version,
    lifespan=lifespan,
)

# Staging gets the smaller per-process daily ceiling (wxyc-fastapi error-tracking contract).
init_error_tracking(
    service="request-o-matic",
    environment=settings.deployment_environment,
    daily_ceiling=50
    if settings.deployment_environment.strip().lower() in ("staging", "stage")
    else 100,
    release=settings.app_version,
    app=app,
)


@app.middleware("http")
async def posthog_flush_middleware(request: Request, call_next):
    """Flush PostHog events after each request to prevent data loss."""
    response = await call_next(request)
    flush_posthog()
    return response


# Include routers - health check at root, others versioned.
# Liveness + readiness come from wxyc_fastapi (shared across LML, rom, semantic-index);
# the probe functions still live locally in routers/health.py.
app.include_router(liveness_router, tags=["health"])
app.include_router(build_readiness_router(), tags=["health"])

# V1 API (new)
app.include_router(parse_router, prefix="/api/v1", tags=["parse"])
app.include_router(request_router, prefix="/api/v1", tags=["request"])

# Backwards compatibility - mount at root as well
app.include_router(parse_router, prefix="", tags=["parse-legacy"])
app.include_router(request_router, prefix="", tags=["request-legacy"])

# Admin API for request-line ban management (#151). Mounted at root so the
# routes are reachable as ``/admin/bans`` — operators don't think about the
# ``/api/v1`` prefix for admin tooling.
app.include_router(admin_router)

# Slack interactivity callback for the in-Slack "Ban requester" button (#152).
# Mounted at root as ``/slack/interactivity`` -- this is the literal URL
# configured as the Slack app's (single) interactivity Request URL. Since #240
# it also receives the /request-mods modal's submission, because Slack sends
# every modal submission in the app to this one URL.
app.include_router(slack_interactivity_router)

# Slack slash commands (#240). Mounted at root as ``/slack/commands`` -- the
# literal URL configured as /request-mods' Request URL. Slash-command URLs are
# per-command rather than per-app, but /request-mods still has exactly one, and
# staging and production share a single Slack app: the command reaches whichever
# environment that URL names and only that one.
app.include_router(slack_commands_router)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )
