"""Roster jobs started by our own timers and email queue."""

import asyncio
import logging
from datetime import date, datetime

import resend
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.config import ROSTER_DUTY_CURRENCY_ID, SCOPE_ROSTER_JOBS
from app.models.roster import ChangeState, Role
from app.security import require_scope
from app.services import (
    email_service,
    roster_auth,
    roster_availability,
    roster_months,
    roster_reminders,
    stars_client,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/roster/tasks",
    tags=["roster"],
    dependencies=[Depends(require_scope(SCOPE_ROSTER_JOBS))],
)


class SyncPeopleResponse(BaseModel):
    """What the people sync changed."""

    synced: int
    deactivated: int
    failed_units: list[str] = Field(default_factory=list, alias="failedUnits")


class AdminSummaryResponse(BaseModel):
    """A month or course freezing today, and who still has blank dates on it."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )

    title: str
    person_ids: list[str]


class RemindersResponse(BaseModel):
    """What the reminder job sent today."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    reminders: list[str]
    admin_summaries: list[AdminSummaryResponse]


class SendChangesRequest(BaseModel):
    """Body naming the change whose quiet period has ended."""

    change_id: str


class SendOpenedRequest(BaseModel):
    """Body naming the month or course that opened."""

    grid_id: str
    opened_at: datetime


@router.post("/sync-people", response_model=SyncPeopleResponse)
async def sync_people() -> SyncPeopleResponse:
    """Copy the roster's squadron and every registered unit from STARS.

    A unit that fails is listed and logged as an error, which raises the alert;
    the response is still 200 so the other units' work stands.

    Returns:
        How many people were synced and newly marked inactive, and failed units.
    """
    synced, deactivated, failed = await roster_auth.sync_all_people()
    return SyncPeopleResponse(
        synced=synced, deactivated=deactivated, failedUnits=failed
    )


@router.post("/reminders", response_model=RemindersResponse)
async def send_reminders() -> RemindersResponse:
    """Email reminders, TBC check-ins and freeze-day admin summaries in one batch.

    Returns:
        The reminders and admin summaries sent today.

    Raises:
        HTTPException: 502 if Resend fails.
    """
    today = roster_months.uk_today()
    reminders, summaries = await roster_reminders.plan(today)
    check_ins = await roster_reminders.check_ins(today)
    key = f"batch-roster-reminders/{today}"
    await _send(reminders, summaries, check_ins, today, key)
    # Midweek gives DS/DE time to chase anyone short before the weekend
    if today.weekday() == 2:
        await _send_weekend_checks(today)
    return RemindersResponse(
        reminders=[r.person_id for r in reminders],
        admin_summaries=[AdminSummaryResponse.model_validate(s) for s in summaries],
    )


@router.post("/send-opened", status_code=status.HTTP_204_NO_CONTENT)
async def send_opened(request: SendOpenedRequest) -> None:
    """Email everyone with blank dates once a new month or course has opened.

    Args:
        request: The month or course that opened, and when.

    Raises:
        HTTPException: 502 if Resend fails, so Cloud Tasks retries.
    """
    today = roster_months.uk_today()
    reminders, _ = await roster_reminders.plan(
        today, (request.opened_at, request.grid_id)
    )
    # A month brought back emails again but a second go never doubles up
    key = f"batch-roster-opened/{request.grid_id}/{request.opened_at}"
    await _send(reminders, [], [], today, key)


async def _send(
    reminders: list[roster_reminders.Reminder],
    summaries: list[roster_reminders.AdminSummary],
    check_ins: list[roster_reminders.CheckIn],
    today: date,
    idempotency_key: str,
) -> None:
    """Email reminders, TBC check-ins and admin summaries in one batch.

    Args:
        reminders: Who to remind about their blank dates.
        summaries: Freeze-day lists for the admins.
        check_ins: Who to nudge about TBC dates due an answer today.
        today: Today in the UK, to count the days to each freeze.
        idempotency_key: Stops a rerun sending the same emails twice.

    Raises:
        HTTPException: 502 if Resend fails.
    """
    emails = [
        email_service.roster_reminder_email(r.email, r.name, r.rank, r.gaps, today)
        for r in reminders
    ]
    recipients = [r.person_id for r in reminders]
    # A separate nudge for each person whose TBC dates are due today
    for c in check_ins:
        emails.append(email_service.roster_tbc_email(c.email, c.name, c.rank, c.dates))
        recipients.append(c.person_id)
    for summary in summaries:
        for address in summary.admin_emails:
            emails.append(
                email_service.roster_missing_email(
                    address, summary.title, summary.missing
                )
            )
            recipients.append(f"admin summary {summary.title}")
    await _deliver(emails, recipients, idempotency_key)


async def _send_weekend_checks(today: date) -> None:
    """Email attending DS/DE who on the coming weekend has checks to renew.

    Args:
        today: Today in the UK.

    Raises:
        HTTPException: 502 if STARS or Resend fails, so Cloud Scheduler retries.
    """
    try:
        checks = await roster_reminders.weekend_checks(today)
    except stars_client.StarsAPIError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Weekend checks failed",
        ) from e
    if checks is None:
        return
    tables = [("Currency", checks.currencies), ("Authorisation", checks.auths)]
    emails = [
        email_service.roster_weekend_checks_email(
            address, checks.saturday, checks.attending, checks.needing, tables
        )
        for _, address in checks.recipients
    ]
    # Named after the weekend so a second go never sends it twice
    await _deliver(
        emails,
        [person_id for person_id, _ in checks.recipients],
        f"batch-roster-weekend-checks/{checks.saturday}",
    )


async def _deliver(
    emails: list[resend.Emails.SendParams],
    recipients: list[str],
    idempotency_key: str,
) -> None:
    """Send a batch of emails, logging any that Resend turns away.

    Args:
        emails: The emails to send.
        recipients: Who each email is for, as a person id or a label.
        idempotency_key: Stops a rerun sending the same emails twice.

    Raises:
        HTTPException: 502 if Resend fails.
    """
    errors = []
    if emails:
        try:
            # A thread, so a slow Resend does not stall every other request.
            errors = await asyncio.to_thread(
                email_service.send_batch, emails, idempotency_key
            )
        except email_service.EmailServiceError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Emails failed",
            ) from e
        for error in errors:
            # Logged by person id, never by address.
            logger.error(
                "Email not sent to %s: %s",
                recipients[error["index"]],
                error["message"],
            )

    logger.info("Sent %d of %d emails", len(emails) - len(errors), len(emails))


@router.post("/send-changes", status_code=status.HTTP_204_NO_CONTENT)
async def send_changes(request: SendChangesRequest) -> None:
    """Email the admins every change awaiting approval, once changes go quiet.

    Args:
        request: The change whose quiet period has ended.

    Raises:
        HTTPException: 502 if Resend fails, so Cloud Tasks retries.
    """
    changes = await roster_availability.list_changes(notified=False)
    # Newest first; a newer change has its own task coming, which sends the lot.
    if not changes or changes[0][0] != request.change_id:
        return

    # A change decided during the quiet period is left out but still marked.
    waiting = [change for _, change in changes if change.state == ChangeState.PENDING]
    if waiting:
        emails = [
            email_service.roster_changes_email(person.email, waiting)
            for person in await roster_auth.list_people()
            if person.role == Role.ADMIN and person.email
        ]
        if not emails:
            # Left unmarked, so the next change's email still lists them.
            logger.error("No admin email for the roster changes email")
            return
        try:
            # A thread, so a slow Resend does not stall every other request.
            errors = await asyncio.to_thread(
                email_service.send_batch,
                emails,
                f"batch-roster-changes/{request.change_id}",
            )
        except email_service.EmailServiceError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Change emails failed",
            ) from e
        for error in errors:
            logger.error("Change email not sent to an admin: %s", error["message"])

    await roster_availability.mark_notified([change_id for change_id, _ in changes])
    logger.info("Admins emailed about %d changes", len(waiting))


@router.post("/send-user-changes", status_code=status.HTTP_204_NO_CONTENT)
async def send_user_changes(request: SendChangesRequest) -> None:
    """Email a user once about recent admin edits and decisions on their answers.

    Args:
        request: The change that started this email.

    Raises:
        HTTPException: 502 if Resend fails, so Cloud Tasks retries.
    """
    changes = await roster_availability.list_changes(user_notified=False)
    person_id = next((c.person_id for i, c in changes if i == request.change_id), None)
    # Sort by when the admin acted, so a decision on an older request still emails.
    theirs = sorted(
        [(i, c) for i, c in changes if c.person_id == person_id],
        key=lambda row: row[1].decided_at or row[1].updated_at,
        reverse=True,
    )
    # Only the user's latest change sends, so several changes arrive as one email.
    if person_id is None or theirs[0][0] != request.change_id:
        return

    person = await roster_auth.get_person(person_id)
    if person is None or not person.email:
        # No address to send to, so mark them done rather than keep trying.
        logger.info("Change email due but no email: person %s", person_id)
    else:
        email = email_service.roster_user_changes_email(
            person.email, person.name, person.rank, [c for _, c in theirs]
        )
        try:
            # Run in the background so slow email does not hold up other requests.
            errors = await asyncio.to_thread(
                email_service.send_batch,
                [email],
                # Including the count means a retry with a new change still sends.
                f"batch-roster-user-changes/{request.change_id}/{len(theirs)}",
            )
        except email_service.EmailServiceError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="User change email failed",
            ) from e
        for error in errors:
            logger.error(
                "Change email not sent to person %s: %s", person_id, error["message"]
            )
        if not errors:
            logger.info("Person %s emailed about %d changes", person_id, len(theirs))

    await roster_availability.mark_notified([i for i, _ in theirs], "userNotified")


@router.post("/send-week-changes", status_code=status.HTTP_204_NO_CONTENT)
async def send_week_changes(request: SendChangesRequest) -> None:
    """Email DS/DE about this week's changed answers, once changes stop for a while.

    Args:
        request: The change whose quiet period has ended.

    Raises:
        HTTPException: 502 if STARS or Resend fails, so Cloud Tasks retries.
    """
    changes = await roster_availability.list_changes(week_notified=False)
    # Only the latest change sends, so changes made close together share one email.
    if not changes or changes[0][0] != request.change_id:
        return

    # Past dates and replaced or turned-down requests are left out but count as sent.
    shown = [
        change
        for _, change in changes
        if change.state not in (ChangeState.SUPERSEDED, ChangeState.REJECTED)
        and change.date >= roster_months.uk_today()
    ]
    if shown:
        people = await roster_auth.list_people()
        try:
            # Run in the background so a slow STARS does not hold up other requests.
            states = await asyncio.to_thread(
                stars_client.get_currency_states,
                [ROSTER_DUTY_CURRENCY_ID],
                [person.person_id for person in people],
            )
        except stars_client.StarsAPIError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="DS/DE check failed",
            ) from e
        holders = {
            person_id
            for person_id, held in states.items()
            if held.get(ROSTER_DUTY_CURRENCY_ID) in stars_client.CURRENT_STATES
        }
        names = {person.person_id: person.name for person in people}
        emails = [
            email_service.roster_week_changes_email(person.email, shown, names)
            for person in people
            if person.person_id in holders and person.email
        ]
        if not emails:
            # Not marked as sent, so the next email still includes them.
            logger.error("No DS/DE email for this week's changes")
            return
        try:
            # Run in the background so slow email does not hold up other requests.
            errors = await asyncio.to_thread(
                email_service.send_batch,
                emails,
                # If this runs again with an extra change, the count lets it still send.
                f"batch-roster-week-changes/{request.change_id}/{len(changes)}",
            )
        except email_service.EmailServiceError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Week change emails failed",
            ) from e
        for error in errors:
            logger.error("Week change email not sent to DS/DE: %s", error["message"])

    await roster_availability.mark_notified([i for i, _ in changes], "weekNotified")
    logger.info("DS/DE emailed about %d changes", len(shown))
