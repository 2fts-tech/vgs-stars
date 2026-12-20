"""Security dependencies for the FastAPI application."""

import asyncio
import logging

import jwt
from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from google.auth import exceptions as google_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from app.config import (
    API_KEY_HEADER_NAME,
    CLERK_AUDIENCE,
    CLERK_ISSUER,
    CLERK_JWKS_URL,
    JOBS_AUDIENCE,
    JOBS_SERVICE_ACCOUNT,
    SCOPE_ROSTER_JOBS,
    SCOPE_STARS,
)
from app.models.identity import Principal
from app.models.roster import Role
from app.services import api_keys, identity, roster_auth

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


# Asymmetric only, so a token signed with the public key as an HMAC secret fails
CLERK_ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512"]


def new_clerk_key_client() -> jwt.PyJWKClient:
    """Build the client that fetches and caches Clerk's signing keys.

    Returns:
        A client holding the key set for an hour; an unknown key id refetches.
    """
    return jwt.PyJWKClient(CLERK_JWKS_URL, cache_keys=True, lifespan=3600, timeout=5)


_clerk_keys = new_clerk_key_client()


async def verify_clerk_token(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> dict:
    """Check an EAGLE caller's Clerk token without calling Clerk.

    Args:
        credentials: Bearer credentials from the Authorization header, if any.

    Returns:
        The token's claims, including ``sub``, ``email`` and ``email_verified``.

    Raises:
        HTTPException: 401 if the token is absent, badly signed, expired or made
            by or for someone else, or 503 if Clerk's keys can't be fetched.
    """
    invalid = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"detail": "Sign-in required", "code": "invalid_token"},
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not credentials:
        raise invalid

    token = credentials.credentials
    try:
        # A key fetch is slow so everyone else carries on meanwhile
        signing_key = await asyncio.to_thread(
            _clerk_keys.get_signing_key_from_jwt, token
        )
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=CLERK_ALGORITHMS,
            issuer=CLERK_ISSUER.rstrip("/"),
            audience=CLERK_AUDIENCE,
            leeway=10,
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWKClientConnectionError as exc:
        logger.error("Could not fetch Clerk signing keys: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"detail": "Authentication unavailable", "code": "auth_unavailable"},
        ) from exc
    except jwt.PyJWTError as exc:
        # Only the kind of failure, never the token itself
        logger.warning("Clerk token refused: %s", type(exc).__name__)
        raise invalid from exc


async def require_principal(claims: dict = Depends(verify_clerk_token)) -> Principal:
    """Resolve a Clerk caller to the STARS person they are.

    Args:
        claims: The verified token's claims.

    Returns:
        The caller, as their person record stands now.

    Raises:
        HTTPException: 403 ``identity_unlinked`` if the account isn't linked and
            can't be matched to exactly one person, or 503 if Firestore is down.
    """
    try:
        principal = await identity.resolve(claims)
    except Exception as exc:  # pragma: no cover - defensive logging
        logger.error("Identity lookup failed: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"detail": "Authentication unavailable", "code": "auth_unavailable"},
        ) from exc

    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "detail": "This account isn't linked to a STARS person. "
                "Ask your unit admin to link it.",
                "code": "identity_unlinked",
            },
        )
    return principal
