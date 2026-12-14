"""Roster endpoints: sign-in, the squadron, months and answers.

A person signs in with a six-digit code emailed to them, and holds a session
token afterwards. The spec is https://claude.ai/artifact/PxKjZRia9zLnGtDWJBoytp.
"""

import asyncio
import logging
from datetime import UTC, date, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from google.api_core.exceptions import Conflict
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from app.config import (
    ROSTER_COMMENT_MAX_LENGTH,
    SCOPE_ROSTER_JOBS,
    SCOPE_ROSTER_READ,
)
from app.models.roster import (
    Part,
    Role,
    RosterEntry,
    RosterMonth,
    Status,
)
from app.security import require_admin, require_scope, verify_session
from app.services import (
    cloud_tasks,
    email_service,
    roster_auth,
    roster_availability,
    roster_courses,
    roster_days,
    roster_months,
)

logger = logging.getLogger(__name__)

# A course runs a week or two, so two months of dates is already generous.
MAX_GRID_DATES = 62

router = APIRouter(
    prefix="/roster",
    tags=["roster"],
    dependencies=[Depends(require_scope(SCOPE_ROSTER_READ))],
)

# Only the background jobs key can call these routes, and nothing else.
tasks_router = APIRouter(
    prefix="/roster/tasks",
    tags=["roster"],
    dependencies=[Depends(require_scope(SCOPE_ROSTER_JOBS))],
)


def _invalid_code() -> HTTPException:
    """Build the one rejection every failed verification shares.

    Returns:
        The 401 to raise.
    """
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired code",
    )


class RequestCodeRequest(BaseModel):
    """Body of a sign-in code request."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    person_id: str = Field(..., alias="personId")


class RequestCodeResponse(BaseModel):
    """Nonce tying an emailed code to the browser that asked for it."""

    nonce: str


class SendCodeRequest(BaseModel):
    """Body of the Cloud Task that emails a sign-in code."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., pattern=r"^\d{6}$")
    key: str = Field(..., pattern=r"^[0-9a-f]{64}$")


class VerifyCodeRequest(BaseModel):
    """Body of a code verification request."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    nonce: str
    code: str
    remember_device: bool = Field(default=False, alias="rememberDevice")


class SessionResponse(BaseModel):
    """Who is signed in and for how long."""

    model_config = ConfigDict(populate_by_name=True)

    person_id: str = Field(..., alias="personId")
    name: str
    role: Role
    expires_at: datetime = Field(..., alias="expiresAt")


class VerifyCodeResponse(SessionResponse):
    """A new session, including the token that is only ever returned once."""

    token: str


@router.post(
    "/auth/request-code",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=RequestCodeResponse,
)
async def request_code(request: RequestCodeRequest) -> RequestCodeResponse:
    """Email a sign-in code to a person.

    Args:
        request: Payload naming the person signing in.

    Returns:
        The nonce to send back with the code.

    Raises:
        HTTPException: 429 if the person has asked three times this hour.
    """
    try:
        nonce = await roster_auth.request_code(request.person_id)
    except roster_auth.RateLimited as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many code requests, try again later",
        ) from e

    return RequestCodeResponse(nonce=nonce)


@tasks_router.post("/send-code", status_code=status.HTTP_204_NO_CONTENT)
async def send_code(request: SendCodeRequest) -> None:
    """Email a queued sign-in code; called by Cloud Tasks.

    Args:
        request: The code and the hashed nonce it is stored under.

    Raises:
        HTTPException: 502 if Resend fails, so Cloud Tasks retries.
    """
    try:
        await roster_auth.send_queued_code(request.key, request.code)
    except email_service.EmailServiceError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Sign-in code email failed",
        ) from e


@router.post("/auth/verify-code", response_model=VerifyCodeResponse)
async def verify_code(request: VerifyCodeRequest) -> VerifyCodeResponse:
    """Exchange a code for a session token.

    Args:
        request: Payload with the nonce, the code and the remember flag.

    Returns:
        The new session and its token.

    Raises:
        HTTPException: 401 if the nonce or the code was not acceptable.
    """
    session = await roster_auth.verify_code(
        request.nonce, request.code, request.remember_device
    )
    if session is None:
        raise _invalid_code()

    return VerifyCodeResponse.model_validate(session)


@router.get("/auth/me", response_model=SessionResponse)
async def read_me(session: dict = Depends(verify_session)) -> SessionResponse:
    """Report who is signed in, for the dashboard to decide what to show.

    Args:
        session: The caller's resolved session.

    Returns:
        The same body as verification, without the token.
    """
    return SessionResponse.model_validate(session)


@router.post("/auth/logout", status_code=status.HTTP_202_ACCEPTED)
async def logout(session: dict = Depends(verify_session)) -> dict:
    """Delete this session, leaving the person's other sessions alone.

    Args:
        session: The caller's resolved session.

    Returns:
        An empty acknowledgement.
    """
    await roster_auth.delete_session(session["token"])
    logger.info("Session closed for person %s", session.get("personId"))
    return {}


def _unknown_month() -> HTTPException:
    """Build the 404 every month lookup shares.

    Returns:
        The 404 to raise.
    """
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown month")


def _month_start(month: str) -> date:
    """Parse a month out of the path, or reject the request.

    Args:
        month: Year and month, as 2026-11.

    Returns:
        The first of that month.

    Raises:
        HTTPException: 400 if the month is not exactly YYYY-MM.
    """
    try:
        return roster_months.parse_month(month)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Month must be YYYY-MM",
        ) from e


async def queue_opened_email(grid_id: str, opened_at: datetime | None) -> None:
    """Email everyone with blank dates a little after a month or course opens.

    Args:
        grid_id: The month, as 2026-11, or the course's id.
        opened_at: When it opened, so each opening sends its own email.
    """
    try:
        # Queued for later so the admin is not waiting on emails
        await asyncio.to_thread(
            cloud_tasks.enqueue_roster_email,
            "/roster/tasks/send-opened",
            {"grid_id": grid_id, "opened_at": str(opened_at)},
        )
    except Exception:  # pylint: disable=broad-exception-caught
        # It still opens and the next reminder day catches everyone
        logger.exception("Opening email queueing failed for %s", grid_id)


def check_freeze(freeze_at: date, start: date, name: str) -> None:
    """Refuse a freeze date more than a year from the grid it belongs to.

    Args:
        freeze_at: The requested freeze date.
        start: The grid's first day.
        name: The month or course, for the message.

    Raises:
        HTTPException: 400 if the freeze date is over a year away.
    """
    # Catches a mistyped year, which would otherwise leave the grid unfrozen.
    if abs((freeze_at - start).days) > 365:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Freeze date must be within a year of {name}",
        )


class PersonResponse(BaseModel):
    """One squadron member, listing its fields so no email can ride along."""

    model_config = ConfigDict(populate_by_name=True, from_attributes=True)

    person_id: str = Field(..., alias="personId")
    name: str
    initials: str | None = None
    rank: str | None = None
    instruct_cat: str | None = Field(default=None, alias="instructCat")
    role: Role


class PeopleResponse(BaseModel):
    """The squadron, in name order."""

    people: list[PersonResponse]


class MonthsResponse(BaseModel):
    """The months that exist, newest first."""

    months: list[str]


class MonthResponse(BaseModel):
    """A month's dates, its freeze date, and whether it has frozen."""

    # Generated aliases keep __init__ on the field names, which per-field alias= breaks.
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    month: str
    dates: list[date]
    freeze_at: date
    frozen: bool

    @classmethod
    def of(cls, record: RosterMonth) -> "MonthResponse":
        """Answer with a stored month, working out whether it has frozen.

        Args:
            record: The month as Firestore holds it.

        Returns:
            The response body.
        """
        return cls(
            month=record.month,
            dates=record.dates,
            freeze_at=record.freeze_at,
            frozen=roster_months.is_frozen(record.freeze_at),
        )


class CreateMonthRequest(BaseModel):
    """Body naming the month to open."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    month: str


class PatchDatesRequest(BaseModel):
    """Body adding and removing flying dates."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    add: list[date] = Field(default_factory=list, max_length=MAX_GRID_DATES)
    remove: list[date] = Field(default_factory=list, max_length=MAX_GRID_DATES)


class PatchFreezeRequest(BaseModel):
    """Body moving a month's freeze date."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    freeze_at: date = Field(..., alias="freezeAt")


@router.get(
    "/people",
    response_model=PeopleResponse,
)
async def read_people() -> PeopleResponse:
    """List the squadron for the grid's rows.

    Returns:
        Everyone still on the squadron, without their email address.
    """
    people = await roster_auth.list_people()
    return PeopleResponse(
        people=[PersonResponse.model_validate(person) for person in people]
    )


@router.get(
    "/months",
    response_model=MonthsResponse,
)
async def read_months() -> MonthsResponse:
    """List the months the arrows can move between.

    Returns:
        Months as 2026-11, newest first.
    """
    return MonthsResponse(months=await roster_months.list_months())


@router.post("/months", response_model=MonthResponse)
async def create_month(
    request: CreateMonthRequest, session: dict = Depends(require_admin)
) -> MonthResponse:
    """Open a month with every Saturday and Sunday, or restore a removed one.

    Args:
        request: Payload naming the month.
        session: The admin doing it.

    Returns:
        The new month, or the removed one with its dates as they were.

    Raises:
        HTTPException: 400 for a malformed month, 409 if it already exists.
    """
    _month_start(request.month)
    try:
        record = await roster_months.create_month(request.month)
    except Conflict as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Month already exists",
        ) from e

    logger.info("Month %s created by %s", request.month, session["personId"])
    await queue_opened_email(record.month, record.opened_at)
    return MonthResponse.of(record)


@router.get(
    "/months/{month}",
    response_model=MonthResponse,
)
async def read_month(month: str) -> MonthResponse:
    """Read one month's dates and freeze state.

    Args:
        month: Year and month, as 2026-11.

    Returns:
        The month, with ``frozen`` worked out from today.

    Raises:
        HTTPException: 400 for a malformed month, 404 if it does not exist.
    """
    _month_start(month)
    record = await roster_months.get_month(month)
    if record is None:
        raise _unknown_month()
    return MonthResponse.of(record)


@router.patch("/months/{month}/dates", response_model=MonthResponse)
async def patch_month_dates(
    month: str, request: PatchDatesRequest, session: dict = Depends(require_admin)
) -> MonthResponse:
    """Add or remove flying dates, frozen month or not.

    Args:
        month: Year and month, as 2026-11.
        request: The dates to add and remove.
        session: The admin doing it.

    Returns:
        The updated month.

    Raises:
        HTTPException: 400 for a date in another month, 404 if no such month.
    """
    start = _month_start(month)
    stray = roster_months.outside_month(start, request.add + request.remove)
    if stray:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Dates outside {month}: "
            + ", ".join(day.isoformat() for day in stray),
        )

    record = await roster_months.patch_dates(month, request.add, request.remove)
    if record is None:
        raise _unknown_month()

    logger.info("Month %s dates changed by %s", month, session["personId"])
    return MonthResponse.of(record)


@router.patch("/months/{month}/freeze", response_model=MonthResponse)
async def patch_month_freeze(
    month: str, request: PatchFreezeRequest, session: dict = Depends(require_admin)
) -> MonthResponse:
    """Move the date a month freezes on.

    Args:
        month: Year and month, as 2026-11.
        request: The new freeze date.
        session: The admin doing it.

    Returns:
        The updated month.

    Raises:
        HTTPException: 400 for a malformed month or a wild freeze date, 404 if
            it does not exist.
    """
    check_freeze(request.freeze_at, _month_start(month), month)

    record = await roster_months.set_freeze(month, request.freeze_at)
    if record is None:
        raise _unknown_month()

    logger.info("Month %s freeze moved by %s", month, session["personId"])
    return MonthResponse.of(record)


@router.delete("/months/{month}")
async def remove_month(month: str, session: dict = Depends(require_admin)) -> dict:
    """Hide a month; its answers and notes stay, and opening it again restores it.

    Args:
        month: Year and month, as 2026-11.
        session: The admin doing it.

    Returns:
        An empty acknowledgement.

    Raises:
        HTTPException: 400 for a malformed month, 404 if there is no such month.
    """
    _month_start(month)
    if not await roster_months.remove_month(month, session["personId"]):
        raise _unknown_month()

    logger.info("Month %s removed by %s", month, session["personId"])
    return {}


class EntryResponse(BaseModel):
    """One answer on the grid, listing its fields rather than echoing storage."""

    # Generated aliases keep __init__ on the field names, which per-field alias= breaks.
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )

    status: Status
    part: Part | None = None
    comment: str | None = None
    check_by: date | None = None
    updated_by: str
    updated_by_name: str
    updated_at: datetime
    after_freeze: bool = False
    acknowledged_by_name: str | None = None
    acknowledged_at: datetime | None = None


class PendingResponse(BaseModel):
    """A change waiting for an admin, as the grid shows it."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )

    change_id: str
    to_status: Status
    to_part: Part | None = None
    reason: str | None = None


class GridRow(BaseModel):
    """One person's line across the month."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    person_id: str
    name: str
    instruct_cat: str | None = None
    is_active: bool = True
    entries: dict[str, EntryResponse] = Field(default_factory=dict)
    pending: dict[str, PendingResponse] = Field(default_factory=dict)


class DayResponse(BaseModel):
    """One date's note boxes, and who wrote on them last."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )

    event: str | None = None
    accommodation: str | None = None
    gs: str | None = None
    updated_by_name: str
    updated_at: datetime


class GridResponse(BaseModel):
    """Everything a month's or a course's grid needs, in one call."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    month: str | None = None
    course_id: str | None = None
    title: str | None = None
    dates: list[date]
    freeze_at: date
    frozen: bool
    # A date on a month and a course freezes when the first of them does.
    frozen_dates: list[date]
    days: dict[str, DayResponse]
    rows: list[GridRow]


class SetEntryRequest(BaseModel):
    """Body setting one person's answer for one date."""

    model_config = ConfigDict(
        populate_by_name=True, extra="forbid", str_strip_whitespace=True
    )

    status: Status
    part: Part | None = None
    comment: str | None = Field(default=None, max_length=ROSTER_COMMENT_MAX_LENGTH)
    # Leave it out to keep the old date or send no value to clear it
    check_by: date | None = Field(default=None, alias="checkBy")

    @model_validator(mode="after")
    def _check_answer(self) -> "SetEntryRequest":
        """Refuse extras that do not fit the answer, such as a C with no comment."""
        if self.status == Status.EXTERNAL_COURSE and not self.comment:
            raise ValueError("C needs a comment saying which external course")
        if self.part is not None and self.status != Status.YES:
            raise ValueError("AM and PM only go with Y")
        if self.check_by is not None and self.status != Status.TBC:
            raise ValueError("A check-by date only goes with TBC")
        return self


class SetEntryResponse(BaseModel):
    """Whether the answer landed, or became a request for an admin."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    applied: bool
    change_id: str | None = None


class PatchDayRequest(BaseModel):
    """Body setting some of a date's note boxes; boxes left out are untouched."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event: str | None = Field(default=None, max_length=ROSTER_COMMENT_MAX_LENGTH)
    accommodation: str | None = Field(
        default=None, max_length=ROSTER_COMMENT_MAX_LENGTH
    )
    gs: str | None = Field(default=None, max_length=ROSTER_COMMENT_MAX_LENGTH)

    @model_validator(mode="after")
    def _check_boxes(self) -> "PatchDayRequest":
        """Refuse a body with no box, which would only re-stamp who edited last."""
        if not self.model_fields_set:
            raise ValueError("Send at least one of event, accommodation or gs")
        return self


async def grid_rows(
    dates: list[date], freeze_at: date
) -> tuple[list[GridRow], list[date], dict[str, DayResponse]]:
    """Build every person's row, the locked dates and the notes for one grid.

    Args:
        dates: The grid's dates.
        freeze_at: The grid's own freeze date.

    Returns:
        The rows, by name, the dates that have frozen on any grid, and the
        notes keyed by date.
    """
    people = await roster_auth.list_people(include_inactive=True)
    answers = await roster_availability.read_dates(
        dates, [person.person_id for person in people]
    )
    locks = await roster_courses.lock_dates(dates)

    rows = []
    for person in people:
        entries, pending = answers.get(person.person_id, ({}, {}))
        # A leaver stays on a grid only where they answered one of its dates.
        if not person.is_active and not (entries or pending):
            continue
        rows.append(
            GridRow(
                person_id=person.person_id,
                name=person.name,
                instruct_cat=person.instruct_cat,
                is_active=person.is_active,
                entries={
                    day: EntryResponse.model_validate(entry)
                    for day, entry in entries.items()
                },
                pending={
                    day: PendingResponse.model_validate(change)
                    for day, change in pending.items()
                },
            )
        )

    frozen = [
        day for day in dates if roster_months.is_frozen(locks.get(day, freeze_at))
    ]
    days = {
        day: DayResponse.model_validate(note)
        for day, note in (await roster_days.read_days(dates)).items()
    }
    return rows, frozen, days


@router.get(
    "/months/{month}/grid",
    response_model=GridResponse,
)
async def read_grid(month: str) -> GridResponse:
    """Draw the whole month for the whole squadron.

    Args:
        month: Year and month, as 2026-11.

    Returns:
        Every person as a row, with only the dates they have answered.

    Raises:
        HTTPException: 400 for a malformed month, 404 if it does not exist.
    """
    _month_start(month)
    record = await roster_months.get_month(month)
    if record is None:
        raise _unknown_month()

    rows, frozen_dates, days = await grid_rows(record.dates, record.freeze_at)
    return GridResponse(
        month=record.month,
        dates=record.dates,
        freeze_at=record.freeze_at,
        frozen=roster_months.is_frozen(record.freeze_at),
        frozen_dates=frozen_dates,
        days=days,
        rows=rows,
    )


@router.put(
    "/people/{person_id}/days/{day}",
    response_model=SetEntryResponse,
    response_model_exclude_none=True,
)
async def set_availability(
    person_id: str,
    day: date,
    request: SetEntryRequest,
    session: dict = Depends(verify_session),
) -> SetEntryResponse:
    """Set one person's answer for one date, whichever grids hold it.

    Args:
        person_id: Whose row is being written.
        day: The flying date.
        request: The answer, its half of the day, its comment and check-by date.
        session: The caller's resolved session.

    Returns:
        Whether the answer was written, or the id of the change it became.

    Raises:
        HTTPException: 400 for a date on no month or course, 404 if the person
            is unknown or has left, 403 if the caller may not do this, 409 if the
            date already has a pending change, 422 if a change after the freeze
            gives no reason or the check-by date is out of range.
    """
    lock = (await roster_courses.lock_dates([day])).get(day)
    if lock is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{day.isoformat()} is not on any month or course",
        )

    if await roster_auth.get_person(person_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown person"
        )

    is_admin = session["role"] == Role.ADMIN
    if not is_admin and person_id != session["personId"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an admin can set someone else's availability",
        )

    # After the freeze, admins see a user's edits; a changed answer needs approval.
    needs_approval = not is_admin and roster_months.is_frozen(lock)
    week = roster_months.in_week(day)
    try:
        change_id, applied = await roster_availability.save(
            # Answers live under the month that holds the date, course or not.
            roster_months.owner_month(day),
            person_id,
            day.isoformat(),
            RosterEntry(
                status=request.status,
                part=request.part,
                comment=request.comment,
                check_by=request.check_by,
                updated_by=session["personId"],
                updated_by_name=session["name"],
                updated_at=datetime.now(UTC),
                after_freeze=needs_approval,
            ),
            needs_approval=needs_approval,
            week=week,
            keep_check_by="check_by" not in request.model_fields_set,
        )
    except roster_availability.CheckByOutOfRange as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=[
                {
                    "loc": ["body", "checkBy"],
                    "msg": f"Pick a date from tomorrow to the day before {day}",
                    "type": "value_error",
                }
            ],
        ) from e
    except roster_availability.PendingExists as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{day.isoformat()} already has a change waiting for an admin",
        ) from e
    except roster_availability.ReasonRequired as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            # Contract: every 422 detail is a list of field errors.
            detail=[
                {
                    "loc": ["body", "comment"],
                    "msg": f"{day.isoformat()} is frozen, so changing an answer"
                    " needs a reason",
                    "type": "missing",
                }
            ],
        ) from e

    if change_id:
        # Send each email this change needs.
        due = {
            "send-changes": not applied,
            "send-user-changes": applied and person_id != session["personId"],
            "send-week-changes": week,
        }
        for path in [path for path, send in due.items() if send]:
            try:
                # A thread, so a slow Cloud Tasks call does not stall other requests.
                await asyncio.to_thread(
                    cloud_tasks.enqueue_roster_email,
                    f"/roster/tasks/{path}",
                    {"change_id": change_id},
                )
            except Exception:  # pylint: disable=broad-exception-caught
                # Saved and on the dashboard; only the next change's email lists it.
                logger.exception("Change email queueing failed for %s", change_id)

    logger.info(
        "Availability for person %s on %s %s by %s",
        person_id,
        day.isoformat(),
        "set" if applied else "requested",
        session["personId"],
    )
    return SetEntryResponse(applied=applied, change_id=None if applied else change_id)


@router.patch("/days/{day}")
async def patch_day(
    day: date, request: PatchDayRequest, session: dict = Depends(require_admin)
) -> dict:
    """Set some of the note boxes above one date, on every grid holding it.

    Args:
        day: The flying date.
        request: Only the boxes to set; an empty string clears one.
        session: The admin doing it.

    Returns:
        An empty acknowledgement.

    Raises:
        HTTPException: 400 for a date on no month or course.
    """
    if not await roster_courses.lock_dates([day]):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{day.isoformat()} is not on any month or course",
        )

    await roster_days.save(
        day,
        request.model_dump(include=request.model_fields_set),
        session["personId"],
        session["name"],
    )
    # The note text stays out of the log, as it can describe cadets.
    logger.info("Notes for %s set by %s", day.isoformat(), session["personId"])
    return {}
