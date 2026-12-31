"""Security dependencies for the FastAPI application."""

import asyncio
import logging

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth import exceptions as google_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from app.config import JOBS_AUDIENCE, JOBS_SERVICE_ACCOUNT
from app.models.roster import Role
from app.services import roster_auth

logger = logging.getLogger(__name__)

bearer_scheme = HTTPBearer(
    description="Roster session token from sign-in",
    auto_error=False,
)

# One shared connection for fetching Google's signing keys
_google_request = google_requests.Request()


async def require_job(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> None:
    """Only let in our own timed jobs and queued tasks.

    Args:
        credentials: Bearer credentials from the Authorization header, if any.

    Raises:
        HTTPException: 401 if the token is bad, or 503 if Google cannot be reached.
    """
    invalid = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not credentials:
        raise invalid

    try:
        # Checking with Google is slow so everyone else carries on meanwhile
        claims = await asyncio.to_thread(
            id_token.verify_oauth2_token,
            credentials.credentials,
            _google_request,
            JOBS_AUDIENCE,
            clock_skew_in_seconds=10,
        )
    except google_exceptions.TransportError as exc:
        logger.error("Could not fetch Google signing keys: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication unavailable",
        ) from exc
    except (TypeError, ValueError, google_exceptions.GoogleAuthError) as exc:
        # Only the kind of failure since some messages repeat the token itself
        logger.warning("Job token refused: %s", type(exc).__name__)
        raise invalid from exc

    if claims.get("email") != JOBS_SERVICE_ACCOUNT or not claims.get("email_verified"):
        logger.warning("Job token from the wrong account refused")
        raise invalid


async def verify_session(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> dict:
    """Resolve a roster session from the Authorization header.

    Args:
        credentials: Bearer credentials parsed from the request.

    Returns:
        The session record, with the role as it stands now rather than as it
        was at sign-in.

    Raises:
        HTTPException: 401 if the token is absent, unknown or expired, or if
            the person has since left the squadron.
    """
    unauthorised = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Sign-in required",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if not credentials:
        raise unauthorised

    try:
        session = await roster_auth.resolve_session(credentials.credentials)
    except Exception as exc:  # pragma: no cover - defensive logging
        logger.error("Session lookup failed: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication unavailable",
        ) from exc

    if session is None:
        raise unauthorised

    # Role and name come from the person, so a demotion or rename bites at once.
    person = await roster_auth.get_person(session["personId"])
    if person is None:
        logger.warning(
            "Session refused for person %s, who has left", session["personId"]
        )
        raise unauthorised

    # The route needs the plain token to delete exactly this session on logout.
    return {
        **session,
        "role": person.role,
        "name": person.name,
        "token": credentials.credentials,
    }


async def require_admin(session: dict = Depends(verify_session)) -> dict:
    """Reject a signed-in person who is not an admin.

    Args:
        session: The caller's resolved session.

    Returns:
        The session record, so the route can log who acted.

    Raises:
        HTTPException: 403 if the person is signed in but not an admin.
    """
    if session["role"] != Role.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admins only",
        )
    return session
