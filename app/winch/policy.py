"""Who may do what on the winch, from their cached STARS qualifications.

Pure functions: no Firestore and no HTTP. Each refusal is a 403 whose detail
carries a readable message and a stable code that EAGLE can branch on.
"""

from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status

from app.models.winch import QualificationRecord, QualificationStatus

AMBER_WINDOW = timedelta(days=30)
MAX_CACHE_AGE = timedelta(days=7)
VALID_STATES = frozenset({"green", "amber"})
QUALIFICATIONS = ("c005", "e004", "c003", "rolling")


def refuse(code: str, message: str) -> HTTPException:
    """Build the 403 for a refused winch action."""
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"detail": message, "code": code},
    )


def _as_utc(moment: datetime) -> datetime:
    """Treat a naive datetime as UTC so it compares with an aware one."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


def effective_state(qual: QualificationStatus, now: datetime) -> str | None:
    """The cached state, re-checked against its expiry at `now`."""
    if qual.state is None:
        return None
    state = qual.state.lower()
    if state not in VALID_STATES or qual.expiry is None:
        return state
    remaining = _as_utc(qual.expiry) - _as_utc(now)
    if remaining <= timedelta(0):
        return "red"
    if remaining <= AMBER_WINDOW:
        return "amber"
    return state


def is_valid(qual: QualificationStatus, now: datetime) -> bool:
    """Whether the qualification is green or amber at `now`."""
    return effective_state(qual, now) in VALID_STATES


def _usable(record: QualificationRecord | None, now: datetime) -> QualificationRecord:
    """The record, unless it is missing or too old to trust."""
    if record is None or _as_utc(now) - _as_utc(record.checked_at) > MAX_CACHE_AGE:
        raise refuse(
            "qualifications_unavailable",
            "Your STARS qualifications can't be checked right now. "
            "Try again once STARS is back.",
        )
    return record


def effective_qualifications(
    record: QualificationRecord | None, now: datetime
) -> dict[str, str | None]:
    """Effective state of each winch qualification, or 403 if there's no cache."""
    record = _usable(record, now)
    return {
        name: effective_state(getattr(record, name), now) for name in QUALIFICATIONS
    }
