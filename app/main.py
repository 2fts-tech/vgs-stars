"""FastAPI application for STARS authorisation expiry notifications.

Main entry point for the stateless REST API designed to scale to zero when idle.
Scheduling is handled externally via cloud scheduler, cron, or similar.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from app.config import SCOPE_STARS, configure_logging
from app.routes import (
    auths,
    health,
    me,
    roster,
    roster_changes,
    roster_courses,
    roster_jobs,
    unsubscribe,
)
from app.security import require_scope
from app.services import database
from app.winch import links as winch_links
from app.winch import me as winch_me

# Configure logging as early as possible.
configure_logging()

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    """Application lifespan context manager for startup and shutdown events.

    Handles:
    - Startup: Initialise Firestore connection
    - Shutdown: Close Firestore connection gracefully

    Args:
        fastapi_app: FastAPI application instance.

    Yields:
        Control back to FastAPI during application lifetime.
    """
    # Startup
    logger.info("Starting STARS authorisation expiry notification service...")

    # Load app
    _ = fastapi_app

    try:
        # Initialise database connection
        database.get_client()
        logger.info("Firestore connection initialised")

        logger.info("Application startup complete")

    except Exception as e:
        logger.error("Failed to initialise application: %s", e, exc_info=True)
        raise

    yield

    # Shutdown
    logger.info("Shutting down application...")
    try:
        await database.close_client()
        logger.info("Firestore connection closed")
    except Exception as e:
        logger.error("Error during shutdown: %s", e, exc_info=True)

    logger.info("Application shutdown complete")


# Create FastAPI application
app = FastAPI(
    title="STARS Authorisation Expiry Notifications",
    description=(
        "API for checking and notifying about expiring STARS engineering "
        "authorisations"
    ),
    version="0.1.0",
    lifespan=lifespan,
)


# Global exception handler
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Handle uncaught exceptions globally.

    Args:
        request: FastAPI request object.
        exc: Exception that was raised.

    Returns:
        JSON response with error details.
    """
    logger.error(
        "Unhandled exception for %s %s: %s",
        request.method,
        request.url,
        exc,
        exc_info=True,
    )

    # Never expose internal error details to clients in production
    # Full error details are logged above for debugging
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Internal server error.",
        },
    )


# Register routers
app.include_router(health.router)
app.include_router(auths.router)
app.include_router(unsubscribe.router)
app.include_router(roster.router)
app.include_router(roster.tasks_router)
app.include_router(roster_jobs.router)
app.include_router(roster_courses.router)
app.include_router(roster_changes.router)
app.include_router(me.router)
app.include_router(winch_links.router)
app.include_router(winch_me.router)


# Root endpoint
@app.get("/")
async def root(_: dict = Depends(require_scope(SCOPE_STARS))):
    """Root endpoint with API information.

    Returns:
        Dictionary with API details and links.
    """
    return {
        "service": "STARS Authorisation Expiry Notifications",
        "version": "0.1.0",
        "status": "running",
        "endpoints": {
            "health": "/health",
            "readiness": "/health/ready",
            "notify_expiry": "POST /auths/notify-auth-expiry",
            "notify_expiry_single": "POST /auths/notify-auth-expiry/user",
            "send_notification": "POST /auths/send_notification",
            "list_expiring": "GET /auths/expiring",
            "test_email": "POST /auths/test-email",
            "roster_request_code": "POST /roster/auth/request-code",
            "roster_verify_code": "POST /roster/auth/verify-code",
            "roster_me": "GET /roster/auth/me",
            "roster_logout": "POST /roster/auth/logout",
            "roster_people": "GET /roster/people",
            "roster_months": "GET /roster/months",
            "roster_create_month": "POST /roster/months",
            "roster_month": "GET /roster/months/{month}",
            "roster_month_dates": "PATCH /roster/months/{month}/dates",
            "roster_month_freeze": "PATCH /roster/months/{month}/freeze",
            "roster_remove_month": "DELETE /roster/months/{month}",
            "roster_grid": "GET /roster/months/{month}/grid",
            "roster_set_entry": "PUT /roster/people/{person_id}/days/{day}",
            "roster_acknowledge": (
                "POST /roster/people/{person_id}/days/{day}/acknowledge"
            ),
            "roster_day_notes": "PATCH /roster/days/{day}",
            "roster_courses": "GET /roster/courses",
            "roster_create_course": "POST /roster/courses",
            "roster_course": "GET /roster/courses/{course_id}",
            "roster_course_dates": "PATCH /roster/courses/{course_id}/dates",
            "roster_course_freeze": "PATCH /roster/courses/{course_id}/freeze",
            "roster_remove_course": "DELETE /roster/courses/{course_id}",
            "roster_course_grid": "GET /roster/courses/{course_id}/grid",
            "roster_changes": "GET /roster/changes",
            "roster_approve": "POST /roster/changes/{change_id}/approve",
            "roster_reject": "POST /roster/changes/{change_id}/reject",
            "docs": "/docs",
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
