"""Unit admins linking a Clerk account to one of their people by hand.

Used when the account's email doesn't match exactly one person in STARS.
"""

from fastapi import APIRouter, Depends, status

from app.errors import api_error
from app.models.identity import IdentityLink, LinkRequest, Principal
from app.security import require_principal
from app.services import identity, roster_auth

router = APIRouter(prefix="/units/{unit_id}", tags=["winch"])


@router.post(
    "/links",
    status_code=status.HTTP_201_CREATED,
    response_model=IdentityLink,
)
async def link_account(
    unit_id: str,
    body: LinkRequest,
    principal: Principal = Depends(require_principal),
) -> IdentityLink:
    """Link a Clerk account to a person in the admin's own unit.

    Args:
        unit_id: STARS org unit id from the path.
        body: The Clerk user id and the person they are.
        principal: The signed-in caller.

    Returns:
        The link as stored.

    Raises:
        HTTPException: 403 ``not_unit_admin`` unless the caller is an admin of
            this unit, 404 ``person_not_found`` unless the person is in it, or
            403 ``linked_elsewhere`` if the account is someone's in another unit.
    """
    if not principal.is_admin or principal.home_unit_id != unit_id:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "not_unit_admin",
            "Only this unit's admins can link accounts",
        )

    person = await roster_auth.get_person(body.person_id, unit_id)
    if person is None:
        raise api_error(
            status.HTTP_404_NOT_FOUND, "person_not_found", "No such person in this unit"
        )

    # An admin may put right their own unit's links, never take another unit's
    current = await identity.linked_person(body.clerk_sub)
    if current is not None and current.squadron_id != unit_id:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "linked_elsewhere",
            "This account belongs to someone in another unit",
        )

    return await identity.save_link(body.clerk_sub, person, principal.person_id)
