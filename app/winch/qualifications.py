"""A person's winch qualifications, read from STARS now. Stores nothing."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time

from fastapi import HTTPException
from fastapi import status as http_status

from app.config import WINCH_AUTH_CODES, WINCH_ROLLING_CURRENCY_ID
from app.models.stars import Auth, Currency
from app.models.winch import QualificationRecord, QualificationStatus
from app.services import stars_client

logger = logging.getLogger(__name__)

# STARS's ways of saying a qualification isn't held
NOT_HELD = frozenset({"", "none", "nil"})
# Seconds STARS gets to answer before the caller is told it is down
STARS_BUDGET = 10.0
# STARS reads get threads of their own, so a slow STARS never holds up the
# shared pool that sign-in checks use
STARS_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="stars")
# Held twice, the better state wins
STATE_RANK = {"green": 3, "amber": 2, "red": 1, "grey": 0}


def _status(state: str | None, expiry: date | None) -> QualificationStatus:
    """One qualification as stored: lower case state, expiry as a UTC midnight."""
    state = (state or "").strip().lower()
    if state in NOT_HELD:
        return QualificationStatus()
    # Firestore holds datetimes, not dates; midnight UTC is the same London day
    stored = datetime.combine(expiry, time(), UTC) if expiry else None
    return QualificationStatus(state=state, expiry=stored)


def _better(first: QualificationStatus, second: QualificationStatus) -> bool:
    """Whether `first` beats `second`: a better state, then a later expiry."""
    floor = datetime.min.replace(tzinfo=UTC)
    return (STATE_RANK.get(first.state, -1), first.expiry or floor) > (
        STATE_RANK.get(second.state, -1),
        second.expiry or floor,
    )


def to_record(
    auths: list[Auth], currencies: list[Currency], checked_at: datetime
) -> QualificationRecord:
    """Turn a person's STARS auths and currencies into one record.

    Args:
        auths: Their current engineering authorisations.
        currencies: Their currencies; only Skylaunch Winching is used.
        checked_at: When STARS was read.

    Returns:
        The record, with anything not held as no state.
    """
    found: dict[str, QualificationStatus] = {}
    for item in auths:
        code = next(iter(item.map_name.split()), "")
        if code not in WINCH_AUTH_CODES:
            continue
        status = _status(item.currency_state, item.expiry)
        name = code.lower()
        if status.state is not None and (
            name not in found or _better(status, found[name])
        ):
            found[name] = status
    for item in currencies:
        if item.id != WINCH_ROLLING_CURRENCY_ID:
            continue
        status = _status(item.state, item.expiry)
        if status.state is not None and (
            "rolling" not in found or _better(status, found["rolling"])
        ):
            found["rolling"] = status
    return QualificationRecord(**found, checked_at=checked_at)


def fetch(person_id: str) -> QualificationRecord:
    """Read a person's winch qualifications from STARS now.

    Args:
        person_id: STARS person id.

    Returns:
        Their record, stamped with the time of reading.

    Raises:
        StarsAPIError: If STARS can't be read.
    """
    # Both at once, so a slow STARS costs one wait rather than two
    with ThreadPoolExecutor(max_workers=2) as pool:
        auths = pool.submit(stars_client.get_eng_auths_for_user, person_id)
        currencies = pool.submit(
            stars_client.get_currencies, [WINCH_ROLLING_CURRENCY_ID], [person_id]
        )
        try:
            return to_record(
                auths.result(),
                currencies.result().get(person_id, []),
                datetime.now(UTC),
            )
        except (ValueError, TypeError, AttributeError) as e:
            # A body that isn't JSON or the usual shape, or an auth that doesn't
            # fit, is a bad answer, so it is refused like an outage
            raise stars_client.StarsAPIError(f"Unreadable STARS answer: {e}") from e


async def check_now(person_id: str) -> QualificationRecord:
    """Read a person's winch qualifications from STARS, or say it can't be reached."""
    reading = asyncio.get_running_loop().run_in_executor(STARS_POOL, fetch, person_id)
    try:
        return await asyncio.wait_for(reading, STARS_BUDGET)
    except (stars_client.StarsAPIError, TimeoutError) as exc:
        logger.error("STARS check failed for %s: %s", person_id, type(exc).__name__)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "detail": "STARS can't be reached right now, "
                "so your qualifications can't be checked.",
                "code": "stars_unavailable",
            },
        ) from exc
