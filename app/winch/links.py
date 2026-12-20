"""Unit admins linking a Clerk account to one of their people by hand.

Used when the account's email doesn't match exactly one person in STARS.
"""

from fastapi import APIRouter, Depends, HTTPException, status

from app.models.identity import LinkRequest, Principal
from app.security import require_principal
from app.services import identity
from app.winch.policy import refuse

router = APIRouter(prefix="/units/{unit_id}", tags=["winch"])


@router.post("/links", status_code=status.HTTP_201_CREATED)
async def link_account(
    unit_id: str,
    body: LinkRequest,
    principal: Principal = Depends(require_principal),
) -> dict:
    """Link a Clerk account to a person in the admin's own unit.

    Args:
        unit_id: STARS org unit id from the path.
        body: The Clerk user id and the person they are.
        principal: The signed-in caller.

    Returns:
        The link as stored.

    Raises:
        HTTPException: 403 ``not_unit_admin`` unless the caller is an admin of
            this unit, or 404 ``person_not_found`` unless the person is in it.
    """
    if not principal.is_admin or principal.home_unit_id != unit_id:
        raise refuse("not_unit_admin", "Only this unit's admins can link accounts")

    person = await identity.active_person(unit_id, body.person_id)
    if person is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "detail": "No such person in this unit",
                "code": "person_not_found",
            },
        )

    # Replaces any earlier link, so a wrong one is put right the same way
    await identity.save_link(body.clerk_sub, person, principal.person_id)
    return {"clerkSub": body.clerk_sub, "personId": person.person_id, "unitId": unit_id}
