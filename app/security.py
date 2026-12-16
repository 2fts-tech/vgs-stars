"""Security dependencies for the FastAPI application."""

import asyncio
import logging

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from google.auth import exceptions as google_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from app.config import (
    API_KEY_HEADER_NAME,
    JOBS_AUDIENCE,
    JOBS_SERVICE_ACCOUNT,
    SCOPE_ROSTER_JOBS,
    SCOPE_STARS,
)
from app.models.roster import Role
from app.services import api_keys, roster_auth

logger = logging.getLogger(__name__)

api_key_header = APIKeyHeader(
    name=API_KEY_HEADER_NAME,
    description="API key required to access protected endpoints",
    auto_error=False,
)


async def verify_api_key(
    request: Request,
    api_key: str | None = Security(api_key_header),
) -> dict:
    """Validate API key from header using Firestore-backed records only."""
    # Allow dynamic header name from settings if different to default
    if not api_key and request:
        api_key = request.headers.get(API_KEY_HEADER_NAME)

    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key required",
            headers={"WWW-Authenticate": "API-Key"},
        )

    # Firestore-backed keys (no static shortcuts)
    try:
        record = await api_keys.resolve_api_key(api_key)
    except Exception as exc:  # pragma: no cover - defensive logging
        logger.error("API key validation failed: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication unavailable",
            headers={"WWW-Authenticate": "API-Key"},
        ) from exc

    # A key with no scopes is refused everywhere rather than assumed harmless.
    if not record or not record.get("scopes"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key",
            headers={"WWW-Authenticate": "API-Key"},
        )

    return {
        "source": "firestore",
        "name": record.get("name"),
        "scopes": record["scopes"],
    }


def require_scope(scope: str):
    """Only let in callers who are allowed to do this.

    Args:
        scope: Scope the caller's key must list.

    Returns:
        A FastAPI dependency yielding the caller record.
    """

    # Scheduled jobs and queued tasks may also show a Google token instead of a key
    verify = verify_job_caller if scope in JOB_SCOPES else verify_api_key

    async def dependency(caller: dict = Depends(verify)) -> dict:
        """Reject a valid key that is not allowed to do this."""
        if scope not in caller["scopes"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient scope",
            )
        return caller

    return dependency


bearer_scheme = HTTPBearer(
    description="Roster session token from sign-in",
    auto_error=False,
)

# What a Google token from the jobs account is allowed to do
JOB_SCOPES = (SCOPE_STARS, SCOPE_ROSTER_JOBS)

# One shared connection for fetching Google's signing keys
_google_request = google_requests.Request()


async def _verify_google_token(token: str) -> dict:
    """Check a Google token came from the jobs account and was made for this API.

    Args:
        token: The bearer token from the request.

    Returns:
        The caller record, carrying the job scopes.

    Raises:
        HTTPException: 401 if the token is bad, or 503 if Google cannot be reached.
    """
    invalid = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid token",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        # Checking with Google is slow so everyone else carries on meanwhile
        claims = await asyncio.to_thread(
            id_token.verify_oauth2_token,
            token,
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

    return {"source": "google", "name": claims["email"], "scopes": list(JOB_SCOPES)}


async def verify_job_caller(
    request: Request,
    api_key: str | None = Security(api_key_header),
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> dict:
    """Accept an API key, or a Google token from the jobs account.

    Args:
        request: The incoming request.
        api_key: Key from the API key header, if any.
        credentials: Bearer credentials from the Authorization header, if any.

    Returns:
        The caller record with its scopes.

    Raises:
        HTTPException: 401 if neither is valid, or 503 if checking is down.
    """
    # Jobs that still send a key keep using it until the key is deleted
    if api_key or not credentials:
        return await verify_api_key(request, api_key)
    return await _verify_google_token(credentials.credentials)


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
