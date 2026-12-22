"""Errors that EAGLE can branch on: a readable message and a stable code."""

from fastapi import HTTPException


def api_error(
    status_code: int, code: str, message: str, headers: dict | None = None
) -> HTTPException:
    """Build an HTTPException whose detail is ``{"detail": message, "code": code}``.

    Args:
        status_code: HTTP status to answer with.
        code: Stable, machine-readable reason, such as ``not_unit_admin``.
        message: What the person is told.
        headers: Extra response headers, such as ``WWW-Authenticate``.

    Returns:
        The exception, for the caller to raise.
    """
    return HTTPException(
        status_code=status_code,
        detail={"detail": message, "code": code},
        headers=headers,
    )
