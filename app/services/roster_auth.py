"""Sign-in codes, sessions and the people cache for the roster."""

import asyncio
import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from google.cloud import firestore
from google.cloud.firestore_v1 import FieldFilter

from app.config import (
    ROSTER_CODE_MAX_ATTEMPTS,
    ROSTER_CODE_REQUESTS_COLLECTION,
    ROSTER_CODE_REQUESTS_PER_HOUR,
    ROSTER_CODE_TTL_MINUTES,
    ROSTER_CODES_COLLECTION,
    ROSTER_G1_CURRENCY_IDS,
    ROSTER_G2_CURRENCY_ID,
    ROSTER_PEOPLE_COLLECTION,
    ROSTER_REMEMBER_DEVICE_DAYS,
    ROSTER_SESSION_HOURS,
    ROSTER_SESSIONS_COLLECTION,
    STARS_ORG_UNIT_ID,
)
from app.models.roster import RosterCode, RosterPerson, RosterSession
from app.services import cloud_tasks, database, email_service, stars_client, units

logger = logging.getLogger(__name__)


class RateLimited(Exception):
    """Raised when a person has asked for too many codes in the last hour."""


def _hash(value: str) -> str:
    """Hash a secret for storage, matching how API keys are stored.

    Args:
        value: Plain text secret.

    Returns:
        Hex SHA-256 digest.
    """
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def person_key(person_id: str, unit_id: str = STARS_ORG_UNIT_ID) -> str:
    """Build the document id for a person in a squadron.

    Args:
        person_id: STARS person identifier.
        unit_id: STARS org unit id; the roster's own squadron unless given.

    Returns:
        Document id of the form ``{squadronId}:{personId}``.
    """
    # Quoting keeps an id like "a/b" one path segment instead of a 500.
    return f"{unit_id}:{quote(person_id, safe='')}"


async def get_person(
    person_id: str, unit_id: str = STARS_ORG_UNIT_ID
) -> RosterPerson | None:
    """Read a cached squadron member who has not left.

    Args:
        person_id: STARS person identifier.
        unit_id: STARS org unit id; the roster's own squadron unless given.

    Returns:
        The person, or None if they are not on the squadron or have left.
    """
    col = database.get_collection(ROSTER_PEOPLE_COLLECTION)
    snapshot = await col.document(person_key(person_id, unit_id)).get()
    if not snapshot.exists:
        return None
    person = RosterPerson.model_validate(snapshot.to_dict())
    # Every sign-in step and session check comes through here, so a leaver is out.
    return person if person.is_active else None


async def list_people(include_inactive: bool = False) -> list[RosterPerson]:
    """Read the cached squadron, in name order.

    Args:
        include_inactive: Also return people who have left, for old answers.

    Returns:
        The squadron, which is empty until the people cache is seeded.
    """
    col = database.get_collection(ROSTER_PEOPLE_COLLECTION)
    # ponytail: equality filter only, so the automatic single-field index serves it.
    query = col.where(filter=FieldFilter("squadronId", "==", STARS_ORG_UNIT_ID))
    people = [
        RosterPerson.model_validate(doc.to_dict()) async for doc in query.stream()
    ]
    kept = [person for person in people if person.is_active or include_inactive]
    return sorted(kept, key=lambda person: person.name)


async def sync_people(unit_id: str = STARS_ORG_UNIT_ID) -> tuple[int, int]:
    """Copy a squadron from STARS into the people cache, marking leavers inactive.

    Args:
        unit_id: STARS org unit id; the roster's own squadron unless given.

    Returns:
        How many people were synced, and how many were newly marked inactive.

    Raises:
        StarsAPIError: If STARS cannot be read.
    """
    people, unreadable = await asyncio.to_thread(
        stars_client.get_people_for_unit, unit_id
    )
    if not people:
        # An error log, so the alert fires instead of the squadron being wiped.
        logger.error("STARS returned nobody for unit %s, cache left as it was", unit_id)
        return 0, 0

    users = await asyncio.to_thread(
        stars_client.get_users, [p.user_id for p in people if p.user_id]
    )
    emails = {user.id: user.email for user in users}
    no_email = [person.id for person in people if person.user_id not in emails]
    if no_email:
        # Their last known address is kept, so one bad answer never wipes it.
        logger.error(
            "No STARS email for %s in unit %s, stored address kept", no_email, unit_id
        )

    # Graded pilots have no instructor category, so their currencies give G1 or G2.
    ungraded = [person.id for person in people if not person.instruct_cat]
    try:
        currencies = await asyncio.to_thread(
            stars_client.get_currency_states,
            [ROSTER_G2_CURRENCY_ID, *ROSTER_G1_CURRENCY_IDS],
            ungraded,
        )
    except stars_client.StarsAPIError:
        # Stored grades stay and the rest still syncs.
        logger.error("STARS currencies unreadable, stored grades kept")
        currencies = None
    else:
        if missing := [pid for pid in ungraded if pid not in currencies]:
            # An error so the alert fires; their stored grades are kept below.
            logger.error("No STARS currencies for %s, stored grades kept", missing)

    col = database.get_collection(ROSTER_PEOPLE_COLLECTION)
    for person in people:
        # A red currency still counts; "none" means it is not on their record.
        held = {
            currency_id
            for currency_id, state in (currencies or {}).get(person.id, {}).items()
            if state not in (None, "none")
        }
        grade = None
        if ROSTER_G2_CURRENCY_ID in held:
            grade = "G2"
        elif held.issuperset(ROSTER_G1_CURRENCY_IDS):
            grade = "G1"
        record = RosterPerson(
            squadron_id=unit_id,
            person_id=person.id,
            name=person.name,
            email=emails.get(person.user_id),
            initials=person.initials,
            rank=person.rank,
            instruct_cat=person.instruct_cat or grade,
        )
        # role is excluded and merge is on, so a rerun keeps admins still in STARS.
        skip = {"role"} if person.user_id in emails else {"role", "email"}
        # No currencies from STARS for them, so their stored grade stays.
        if not person.instruct_cat and person.id not in (currencies or {}):
            skip.add("instruct_cat")
        document = record.model_dump(by_alias=True, exclude=skip)
        await col.document(person_key(person.id, unit_id)).set(document, merge=True)

    # Kept, not deleted, so their answers stay on the grids they filled in.
    seen = {person_key(pid, unit_id) for pid in [*(p.id for p in people), *unreadable]}
    query = col.where(filter=FieldFilter("squadronId", "==", unit_id))
    departed = [
        doc.reference
        async for doc in query.stream()
        if doc.id not in seen and (doc.to_dict() or {}).get("isActive", True)
    ]
    for reference in departed:
        await _mark_left(reference)
    if departed:
        logger.warning(
            "Marked inactive in unit %s: %s", unit_id, [ref.id for ref in departed]
        )

    logger.info(
        "Synced %d people in unit %s, %d newly inactive",
        len(people),
        unit_id,
        len(departed),
    )
    return len(people), len(departed)


async def _mark_left(reference) -> None:
    """Mark a cached person as gone, keeping name and role for old answers."""
    # The address goes, so nothing is sent to someone who has left.
    await reference.update({"isActive": False, "email": firestore.DELETE_FIELD})


async def _deactivate_unsynced_units(unit_ids: set[str]) -> int:
    """Mark inactive everyone still active in a unit that is no longer registered.

    Args:
        unit_ids: The units whose people stay, synced or not.

    Returns:
        How many people were marked inactive.
    """
    col = database.get_collection(ROSTER_PEOPLE_COLLECTION)
    stranded = [
        doc.reference
        async for doc in col.stream()
        if (data := doc.to_dict() or {}).get("squadronId") not in unit_ids
        and data.get("isActive", True)
    ]
    for reference in stranded:
        await _mark_left(reference)
    if stranded:
        logger.warning(
            "Marked inactive, unit no longer registered: %s",
            [ref.id for ref in stranded],
        )
    return len(stranded)


async def sync_all_people() -> tuple[int, int, list[str]]:
    """Sync the roster's squadron and every registered unit, each once.

    One unit failing is logged as an error, so the alert fires, and the rest
    still sync. People in a unit that is no longer registered are marked
    inactive, so they stop resolving as EAGLE callers.

    Returns:
        People synced and newly marked inactive across all units, and the ids of
        the units that failed.
    """
    unit_ids = {STARS_ORG_UNIT_ID}
    registered = None
    try:
        unit_ids.update(unit.unit_id for unit in await units.list_units())
        # A unit document that can't be read still keeps its people
        registered = await units.registered_ids()
    except Exception:  # pylint: disable=broad-exception-caught
        # The roster's own squadron must still sync if the registry can't be read.
        logger.exception("Registered units unreadable, syncing %s only", unit_ids)

    synced, deactivated, failed = 0, 0, []
    for unit_id in sorted(unit_ids):
        try:
            unit_synced, unit_deactivated = await sync_people(unit_id)
        except Exception:  # pylint: disable=broad-exception-caught
            # Logged with its traceback; the next unit still syncs.
            logger.exception("People sync failed for unit %s", unit_id)
            failed.append(unit_id)
            continue
        synced += unit_synced
        deactivated += unit_deactivated
    if registered is not None:
        # Not when the registry is unreadable, or every other unit would be wiped
        deactivated += await _deactivate_unsynced_units(unit_ids | registered)
    return synced, deactivated, failed


async def _take_request_allowance(person_id: str, now: datetime) -> None:
    """Consume one of the person's hourly code requests.

    Args:
        person_id: STARS person identifier.
        now: Current UTC time.

    Raises:
        RateLimited: If the hourly allowance is already used up.
    """
    client = database.get_client()
    col = database.get_collection(ROSTER_CODE_REQUESTS_COLLECTION)
    ref = col.document(person_key(person_id))
    cutoff = now - timedelta(hours=1)

    @firestore.async_transactional
    async def take(transaction) -> bool:
        """Prune old timestamps and record this request if there is room."""
        snapshot = await ref.get(transaction=transaction)
        stamps = (
            (snapshot.to_dict() or {}).get("requestedAt", []) if snapshot.exists else []
        )
        recent = [s for s in stamps if datetime.fromisoformat(s) > cutoff]
        if len(recent) >= ROSTER_CODE_REQUESTS_PER_HOUR:
            return False
        recent.append(now.isoformat())
        transaction.set(ref, {"squadronId": STARS_ORG_UNIT_ID, "requestedAt": recent})
        return True

    if not await take(client.transaction()):
        raise RateLimited


def _spent(data: dict, now: datetime) -> bool:
    """Check whether a stored code can no longer be used.

    Args:
        data: The stored code record.
        now: The current time.

    Returns:
        True if the code is used, expired or locked by wrong attempts.
    """
    return bool(
        data.get("used")
        or datetime.fromisoformat(data["expiresAt"]) <= now
        or data.get("attempts", 0) >= ROSTER_CODE_MAX_ATTEMPTS
    )


async def request_code(person_id: str) -> str:
    """Issue a sign-in code and email it, if the person can receive one.

    Args:
        person_id: STARS person identifier.

    Returns:
        The nonce tying the code to this browser.

    Raises:
        RateLimited: If the person's hourly allowance is used up.
    """
    now = datetime.now(UTC)

    # Before the lookup, so an unknown person is rate limited identically.
    await _take_request_allowance(person_id, now)

    nonce = secrets.token_hex(16)
    person = await get_person(person_id)
    if person is None or not person.email:
        logger.info("Sign-in code requested for unknown or emailless person")
        return nonce

    code = f"{secrets.randbelow(1_000_000):06d}"
    record = RosterCode(
        squadron_id=STARS_ORG_UNIT_ID,
        person_id=person_id,
        code_hash=_hash(code),
        expires_at=now + timedelta(minutes=ROSTER_CODE_TTL_MINUTES),
    )

    col = database.get_collection(ROSTER_CODES_COLLECTION)
    await col.document(_hash(nonce)).set(record.model_dump(by_alias=True, mode="json"))

    # Queued, because Resend can take 30s and Cloud Run throttles CPU after a reply.
    try:
        cloud_tasks.enqueue_signin_code(code, _hash(nonce))
        logger.info("Sign-in code queued for person %s", person_id)
    except Exception:  # pylint: disable=broad-exception-caught
        # The contract is always 202, so a queue failure must not surface here.
        logger.exception("Sign-in code queueing failed for person %s", person_id)

    return nonce


async def send_queued_code(key: str, code: str) -> None:
    """Email a queued code to its owner, but only while it can still be used.

    Args:
        key: Hashed nonce the code is stored under.
        code: The six-digit code.

    Raises:
        EmailServiceError: If Resend fails.
    """
    ref = database.get_collection(ROSTER_CODES_COLLECTION).document(key)
    snapshot = await ref.get()
    data = snapshot.to_dict() if snapshot.exists else None
    if not data or _spent(data, datetime.now(UTC)):
        # Stale or unknown, so drop it rather than have Cloud Tasks retry it.
        logger.warning("Queued sign-in code is no longer usable, not sent")
        return

    if not secrets.compare_digest(data.get("codeHash", ""), _hash(code)):
        # A real task always has the right code, so this is a guess and counts.
        await ref.update({"attempts": firestore.Increment(1)})
        logger.warning("Queued sign-in code did not match, counted as a wrong guess")
        return

    person = await get_person(data["personId"])
    if person is None or not person.email:
        logger.warning("Queued sign-in code has no one to send to")
        return

    # A thread, so a slow Resend does not stall every other request.
    await asyncio.to_thread(
        email_service.send_signin_code_email,
        person.email,
        person.name,
        person.rank,
        code,
        key,
    )


async def verify_code(nonce: str, code: str, remember_device: bool) -> dict | None:
    """Check a code and, if it is right, open a session.

    Args:
        nonce: The nonce returned by the code request.
        code: The six-digit code from the email.
        remember_device: Whether to issue a long-lived session.

    Returns:
        The new session including its plain token, or None if the code, the
        nonce, or the state of either was not acceptable.
    """
    now = datetime.now(UTC)
    client = database.get_client()
    ref = database.get_collection(ROSTER_CODES_COLLECTION).document(_hash(nonce))
    code_hash = _hash(code)

    @firestore.async_transactional
    async def consume(transaction) -> dict | None:
        """Spend the code if it is unused, unexpired and correct."""
        snapshot = await ref.get(transaction=transaction)
        if not snapshot.exists:
            return None

        data = snapshot.to_dict() or {}
        if _spent(data, now):
            return None

        if not secrets.compare_digest(data.get("codeHash", ""), code_hash):
            transaction.update(ref, {"attempts": data.get("attempts", 0) + 1})
            return None

        transaction.update(ref, {"used": True})
        return data

    record = await consume(client.transaction())
    if record is None:
        return None

    person = await get_person(record["personId"])
    if person is None:
        return None

    return await _open_session(person, now, remember_device)


async def _open_session(
    person: RosterPerson, now: datetime, remember_device: bool
) -> dict:
    """Mint a session token for a person.

    Args:
        person: The person signing in.
        now: Current UTC time.
        remember_device: Whether to issue a long-lived session.

    Returns:
        The session fields plus the plain token, which is never stored.
    """
    lifetime = (
        timedelta(days=ROSTER_REMEMBER_DEVICE_DAYS)
        if remember_device
        else timedelta(hours=ROSTER_SESSION_HOURS)
    )
    token = secrets.token_urlsafe(32)
    session = RosterSession(
        squadron_id=person.squadron_id,
        person_id=person.person_id,
        name=person.name,
        role=person.role,
        expires_at=now + lifetime,
    )

    col = database.get_collection(ROSTER_SESSIONS_COLLECTION)
    await col.document(_hash(token)).set(session.model_dump(by_alias=True, mode="json"))

    logger.info("Session opened for person %s", person.person_id)
    return {"token": token, **session.model_dump(by_alias=True, mode="json")}


async def resolve_session(token: str) -> dict | None:
    """Look up a live session by its bearer token.

    Args:
        token: The plain session token from the Authorization header.

    Returns:
        The session fields, or None if it is unknown or expired.
    """
    col = database.get_collection(ROSTER_SESSIONS_COLLECTION)
    snapshot = await col.document(_hash(token)).get()
    if not snapshot.exists:
        return None

    data = snapshot.to_dict() or {}
    if datetime.fromisoformat(data["expiresAt"]) <= datetime.now(UTC):
        return None
    return data


async def delete_session(token: str) -> None:
    """Delete one session, leaving the person's others alone.

    Args:
        token: The plain session token from the Authorization header.
    """
    col = database.get_collection(ROSTER_SESSIONS_COLLECTION)
    await col.document(_hash(token)).delete()
