"""A person's winch qualifications, read from STARS now. Stores nothing."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time

from fastapi import HTTPException, status

from app.config import WINCH_AUTH_CODES, WINCH_ROLLING_CURRENCY_ID
from app.models.stars import Auth, Currency
from app.models.winch import QualificationRecord, QualificationStatus
from app.services import stars_client

logger = logging.getLogger(__name__)

# STARS's ways of saying a qualification isn't held
NOT_HELD = frozenset({"", "none", "nil"})
# Seconds STARS gets to answer before the caller is told it is down
STARS_BUDGET = 10.0
# Threads of their own, so a slow STARS never holds up sign-in checks
STARS_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="stars")
# Held twice, the better state wins
STATE_RANK = {"green": 3, "amber": 2, "red": 1, "grey": 0}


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
    # An auth's code is the first word of its name, such as "C005 Winch Operator"
    found = [
        (code.lower(), item.currency_state.lower(), item.expiry)
        for item in auths
        if (code := item.map_name.partition(" ")[0]) in WINCH_AUTH_CODES
    ]
    found += [
        ("rolling", item.state.lower(), item.expiry)
        for item in currencies
        if item.id == WINCH_ROLLING_CURRENCY_ID
    ]
    # Best last, so if one is held twice the better state, then later expiry, wins
    found.sort(key=lambda item: (STATE_RANK.get(item[1], -1), item[2] or date.min))

    record = QualificationRecord(checked_at=checked_at)
    for name, state, expiry in found:
        if state not in NOT_HELD:
            # Firestore holds datetimes, not dates; midnight UTC is the same London day
            stored = datetime.combine(expiry, time(), UTC) if expiry else None
            setattr(record, name, QualificationStatus(state=state, expiry=stored))
    return record


async def check_now(person_id: str) -> QualificationRecord:
    """Read a person's winch qualifications from STARS now, saving nothing.

    Args:
        person_id: STARS person id.

    Returns:
        Their record, stamped with the time of reading.

    Raises:
        HTTPException: 503 ``stars_unavailable`` if STARS fails, takes too long
            or sends something unreadable.
    """
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(STARS_BUDGET):
            auths, currencies = await asyncio.gather(
                loop.run_in_executor(
                    STARS_POOL, stars_client.get_eng_auths_for_user, person_id
                ),
                loop.run_in_executor(
                    STARS_POOL,
                    stars_client.get_currencies,
                    [WINCH_ROLLING_CURRENCY_ID],
                    [person_id],
                ),
            )
        return to_record(auths, currencies.get(person_id, []), datetime.now(UTC))
    except (
        stars_client.StarsAPIError,
        TimeoutError,
        # An answer that isn't JSON, or isn't the usual shape
        ValueError,
        TypeError,
        AttributeError,
    ) as exc:
        logger.error("STARS check failed for %s: %s", person_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "detail": "STARS can't be reached right now, "
                "so your qualifications can't be checked.",
                "code": "stars_unavailable",
            },
        ) from exc
