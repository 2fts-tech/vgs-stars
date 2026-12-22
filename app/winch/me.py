"""The caller's own winch qualifications: ``GET /winch/me``."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, status

from app.errors import api_error
from app.models.identity import Principal
from app.models.winch import QualificationStatus, WinchMeResponse
from app.security import require_principal
from app.services import units
from app.winch import policy
from app.winch.qualifications import check_now

router = APIRouter(prefix="/winch", tags=["winch"])


@router.get("/me", response_model=WinchMeResponse)
async def get_winch_me(
    principal: Principal = Depends(require_principal),
) -> WinchMeResponse:
    """Read the caller's qualifications from STARS now, saving nothing.

    Raises:
        HTTPException: 403 ``winch_not_enabled`` if the caller's unit doesn't
            use the winch, or 503 ``stars_unavailable`` if STARS fails.
    """
    if await units.get_unit(principal.home_unit_id) is None:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "winch_not_enabled",
            "Your unit isn't set up for the winch.",
        )
    record = await check_now(principal.person_id)
    now = datetime.now(UTC)
    states = policy.effective_qualifications(record, now)
    return WinchMeResponse(
        qualifications={
            name: QualificationStatus(state=state, expiry=getattr(record, name).expiry)
            for name, state in states.items()
        },
        checked_at=record.checked_at,
        allowed_actions=sorted(a.value for a in policy.allowed_actions(record, now)),
    )
