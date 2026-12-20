"""Which STARS person an EAGLE caller is, from their Clerk account.

A Clerk user is linked once, at ``identity_links/clerk:{sub}``, to a person in
the people cache. The first time, the link is made by matching the token's
verified email to exactly one active person across every synced unit. Later
requests use the link. If the linked person has since left, the email is
matched again, so someone who moved squadron carries on.
"""

import logging
from datetime import UTC, datetime
from urllib.parse import quote

from app.config import IDENTITY_LINKS_COLLECTION, ROSTER_PEOPLE_COLLECTION
from app.models.identity import IdentityLink, Principal
from app.models.roster import Role, RosterPerson
from app.services import database
from app.services.roster_auth import person_key

logger = logging.getLogger(__name__)

LINKED_BY_EMAIL = "email"


def _link_ref(sub: str):
    """The link document for a Clerk user id."""
    # Quoting keeps an id like "a/b" one path segment instead of a 500.
    return database.get_collection(IDENTITY_LINKS_COLLECTION).document(
        f"clerk:{quote(sub, safe='')}"
    )


def _normalise(email: str | None) -> str:
    """An address as compared: trimmed and lower case."""
    return (email or "").strip().lower()


def to_principal(person: RosterPerson) -> Principal:
    """The caller as a person stands now in the people cache."""
    return Principal(
        person_id=person.person_id,
        name=person.name,
        home_unit_id=person.squadron_id,
        is_admin=person.role == Role.ADMIN,
    )


async def active_person(unit_id: str, person_id: str) -> RosterPerson | None:
    """Read a synced person who is still in a unit.

    Args:
        unit_id: STARS org unit id.
        person_id: STARS person id.

    Returns:
        The person, or None if they were never synced there or have left.
    """
    snapshot = (
        await database.get_collection(ROSTER_PEOPLE_COLLECTION)
        .document(person_key(person_id, unit_id))
        .get()
    )
    if not snapshot.exists:
        return None
    person = RosterPerson.model_validate(snapshot.to_dict())
    return person if person.is_active else None


async def _people_with_email(email: str) -> list[RosterPerson]:
    """Every active person, in any unit, whose STARS address is this one.

    Firestore can't compare ignoring case and roster_people gains no fields, so
    this reads the whole cache. It only runs when an account has no usable link.
    """
    found = []
    async for snapshot in database.get_collection(ROSTER_PEOPLE_COLLECTION).stream():
        person = RosterPerson.model_validate(snapshot.to_dict())
        if person.is_active and _normalise(person.email) == email:
            found.append(person)
    return found


async def save_link(sub: str, person: RosterPerson, linked_by: str) -> None:
    """Link a Clerk user to a person, replacing any earlier link.

    Args:
        sub: Clerk user id.
        person: The person they are.
        linked_by: ``email``, or the personId of the admin who linked them.
    """
    link = IdentityLink(
        person_id=person.person_id,
        unit_id=person.squadron_id,
        linked_at=datetime.now(UTC),
        linked_by=linked_by,
    )
    await _link_ref(sub).set(link.model_dump(by_alias=True))
    logger.info(
        "Clerk user %s linked to person %s in unit %s by %s",
        sub,
        person.person_id,
        person.squadron_id,
        linked_by,
    )


async def resolve(claims: dict) -> Principal | None:
    """Work out which person a verified Clerk token belongs to.

    Args:
        claims: The token's claims, already checked.

    Returns:
        The caller, or None if the account can't be linked to exactly one
        active person.
    """
    sub = claims["sub"]
    snapshot = await _link_ref(sub).get()
    if snapshot.exists:
        link = IdentityLink.model_validate(snapshot.to_dict())
        person = await active_person(link.unit_id, link.person_id)
        if person is not None:
            return to_principal(person)
        logger.info("Clerk user %s is linked to a leaver, matching again", sub)

    # Only Clerk's own boolean counts, so a stringly "true" can't sneak through
    email = _normalise(claims.get("email"))
    if claims.get("email_verified") is not True or not email:
        logger.warning("Clerk user %s has no verified email to link by", sub)
        return None

    matches = await _people_with_email(email)
    if len(matches) != 1:
        logger.warning(
            "Clerk user %s matched %d people by email, not linked", sub, len(matches)
        )
        return None

    await save_link(sub, matches[0], LINKED_BY_EMAIL)
    return to_principal(matches[0])
