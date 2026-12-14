"""Roster change endpoints: the changes panel, decisions and acknowledgements."""

import asyncio
import logging
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.config import ROSTER_COMMENT_MAX_LENGTH, SCOPE_ROSTER_READ
from app.models.roster import ChangeState, Part, Status
from app.security import require_admin, require_scope
from app.services import cloud_tasks, roster_auth, roster_availability, roster_months

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/roster",
    tags=["roster"],
    dependencies=[Depends(require_scope(SCOPE_ROSTER_READ))],
)


class ChangeResponse(BaseModel):
    """One logged change, listing its fields rather than echoing storage."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )

    change_id: str
    person_id: str
    name: str
    date: date
    from_status: Status | None = None
    from_part: Part | None = None
    to_status: Status
    to_part: Part | None = None
    reason: str | None = None
    state: ChangeState
    updated_by: str
    updated_by_name: str
    updated_at: datetime
    decided_by_name: str | None = None
    decided_at: datetime | None = None
    decision_comment: str | None = None


class ChangesResponse(BaseModel):
    """Changes across every grid, newest first."""

    changes: list[ChangeResponse]


class RejectRequest(BaseModel):
    """Body giving the admin's reason for turning a change down."""

    model_config = ConfigDict(
        populate_by_name=True, extra="forbid", str_strip_whitespace=True
    )

    comment: str = Field(..., min_length=1, max_length=ROSTER_COMMENT_MAX_LENGTH)


class AcknowledgeRequest(BaseModel):
    """Body naming the answer the admin saw, by when it was set."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid"
    )

    updated_at: datetime


@router.get(
    "/changes",
    response_model=ChangesResponse,
)
async def read_changes(state: ChangeState | None = None) -> ChangesResponse:
    """List changes across every grid, for the changes panel.

    Args:
        state: Only changes in this state, as ``?state=pending``.

    Returns:
        The changes, newest first.
    """
    names = {
        person.person_id: person.name
        for person in await roster_auth.list_people(include_inactive=True)
    }
    return ChangesResponse(
        changes=[
            ChangeResponse(
                **change.model_dump(),
                change_id=change_id,
                name=names.get(change.person_id, change.person_id),
            )
            for change_id, change in await roster_availability.list_changes(state)
        ]
    )


async def _decide(
    change_id: str, session: dict, *, approve: bool, comment: str | None = None
) -> dict:
    """Approve or reject a change, turning service errors into HTTP ones.

    Args:
        change_id: The change to decide.
        session: The admin deciding.
        approve: True to write the new answer.
        comment: The admin's reason for a rejection.

    Returns:
        An empty acknowledgement.

    Raises:
        HTTPException: 404 for an unknown change, 409 if it is not pending.
    """
    try:
        await roster_availability.decide(
            change_id,
            approve=approve,
            decided_by=session["personId"],
            decided_by_name=session["name"],
            comment=comment,
        )
    except roster_availability.UnknownChange as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown change"
        ) from e
    except roster_availability.NotPending as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This change has already been decided",
        ) from e

    try:
        # A thread, so a slow Cloud Tasks call does not stall other requests.
        await asyncio.to_thread(
            cloud_tasks.enqueue_roster_email,
            "/roster/tasks/send-user-changes",
            {"change_id": change_id},
        )
    except Exception:  # pylint: disable=broad-exception-caught
        # The decision still stands; the next admin answer change or decision emails it.
        logger.exception("User email queueing failed for %s", change_id)

    logger.info(
        "Change %s %s by %s",
        change_id,
        "approved" if approve else "rejected",
        session["personId"],
    )
    return {}


@router.post("/changes/{change_id}/approve")
async def approve_change(
    change_id: str, session: dict = Depends(require_admin)
) -> dict:
    """Write the requested answer and close the change.

    Args:
        change_id: The change to approve.
        session: The admin doing it.

    Returns:
        An empty acknowledgement.
    """
    return await _decide(change_id, session, approve=True)


@router.post("/changes/{change_id}/reject")
async def reject_change(
    change_id: str, request: RejectRequest, session: dict = Depends(require_admin)
) -> dict:
    """Leave the answer alone and close the change with the admin's reason.

    Args:
        change_id: The change to reject.
        request: The admin's reason.
        session: The admin doing it.

    Returns:
        An empty acknowledgement.
    """
    return await _decide(change_id, session, approve=False, comment=request.comment)


@router.post("/people/{person_id}/days/{day}/acknowledge")
async def acknowledge_entry(
    person_id: str,
    day: date,
    request: AcknowledgeRequest,
    session: dict = Depends(require_admin),
) -> dict:
    """Mark an answer that landed after the freeze as seen by an admin.

    Args:
        person_id: Whose row it is.
        day: The flying date.
        request: When the answer the admin saw was set.
        session: The admin doing it.

    Returns:
        An empty acknowledgement.

    Raises:
        HTTPException: 409 if the answer has changed, needs no acknowledging,
            or already has been.
    """
    try:
        await roster_availability.acknowledge(
            roster_months.owner_month(day),
            person_id,
            day.isoformat(),
            seen=request.updated_at,
            by=session["personId"],
            by_name=session["name"],
        )
    except roster_availability.NothingToAcknowledge as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This answer has changed, or needs no acknowledging",
        ) from e

    logger.info(
        "Answer for person %s on %s acknowledged by %s",
        person_id,
        day.isoformat(),
        session["personId"],
    )
    return {}
