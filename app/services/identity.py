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

from google.cloud.firestore_v1 import FieldFilter

from app.config import IDENTITY_LINKS_COLLECTION, ROSTER_PEOPLE_COLLECTION
from app.models.identity import IdentityLink, Principal
from app.models.roster import Role, RosterPerson, normalise_email
from app.services import database
from app.services.roster_auth import get_person

logger = logging.getLogger(__name__)

LINKED_BY_EMAIL = "email"


def _link_ref(sub: str):
    """The link document for a Clerk user id."""
    # Quoting keeps an id like "a/b" one path segment instead of a 500.
    return database.get_collection(IDENTITY_LINKS_COLLECTION).document(
        f"clerk:{quote(sub, safe='')}"
    )


def to_principal(person: RosterPerson) -> Principal:
    """The caller as a person stands now in the people cache."""
    return Principal(
        person_id=person.person_id,
        name=person.name,
        home_unit_id=person.squadron_id,
        is_admin=person.role == Role.ADMIN,
    )


async def _people_with_email(email: str) -> list[RosterPerson]:
    """Every active person, in any unit, whose STARS address is this one.

    The people sync stores addresses lower case, so this is an exact match.
    """
    query = database.get_collection(ROSTER_PEOPLE_COLLECTION).where(
        filter=FieldFilter("email", "==", email)
    )
    found = [RosterPerson.model_validate(doc.to_dict()) async for doc in query.stream()]
    return [person for person in found if person.is_active]


async def linked_person(sub: str) -> RosterPerson | None:
    """The person a Clerk user is linked to, if they are still in that unit.

    Args:
        sub: Clerk user id.

    Returns:
        The person, or None if there is no link or the person has left.
    """
    snapshot = await _link_ref(sub).get()
    if not snapshot.exists:
        return None
    link = IdentityLink.model_validate(snapshot.to_dict())
    person = await get_person(link.person_id, link.unit_id)
    if person is None:
        logger.info("Clerk user %s is linked to a leaver", sub)
    return person


async def save_link(sub: str, person: RosterPerson, linked_by: str) -> IdentityLink:
    """Link a Clerk user to a person, replacing any earlier link.

    Args:
        sub: Clerk user id.
        person: The person they are.
        linked_by: ``email``, or the personId of the admin who linked them.

    Returns:
        The link as stored.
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
    return link


async def resolve(claims: dict) -> Principal | None:
    """Work out which person a verified Clerk token belongs to.

    Args:
        claims: The token's claims, already checked.

    Returns:
        The caller, or None if the account can't be linked to exactly one
        active person.
    """
    sub = claims["sub"]
    person = await linked_person(sub)
    if person is not None:
        return to_principal(person)

    # Only Clerk's own boolean counts, so a stringly "true" can't sneak through
    email = normalise_email(claims.get("email"))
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
