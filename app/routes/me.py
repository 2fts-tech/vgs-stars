"""The caller's own record across modules: ``GET /me``."""

from fastapi import APIRouter, Depends

from app.models.identity import MeResponse, Principal
from app.security import require_principal
from app.services import units

router = APIRouter(tags=["me"])


@router.get("/me", response_model=MeResponse)
async def get_me(principal: Principal = Depends(require_principal)) -> MeResponse:
    """Who the caller is and their home unit. Never calls STARS.

    Args:
        principal: The signed-in caller.

    Returns:
        The caller, with their unit as registered, or None if it isn't.
    """
    return MeResponse(
        person_id=principal.person_id,
        name=principal.name,
        is_admin=principal.is_admin,
        unit=await units.get_unit(principal.home_unit_id, module=None),
    )
