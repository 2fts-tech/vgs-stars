"""Notification service for checking expiring authorisations and sending notifications.

This module contains the core business logic for processing expiring authorisations,
grouping them by person, and coordinating email notifications.
"""

import asyncio
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from app.config import (
    CLOUD_TASKS_DISPATCH_DELAY_SECONDS,
    EXPIRY_WARNING_DAYS,
    STARS_ORG_UNIT_ID,
)
from app.models.notifications import (
    AuthSummary,
    CurrencySummary,
    Notification,
    NotificationBatch,
    NotificationStatus,
    NotificationType,
)
from app.models.stars import Auth, Currency, Person, User
from app.services import cloud_tasks, database, email_service, stars_client

logger = logging.getLogger(__name__)


def group_auths_by_person(auths: list[Auth]) -> dict[str, list[Auth]]:
    """Group authorisations by the person (resource ID).

    Args:
        auths: List of Auth objects to group.

    Returns:
        Dictionary mapping resource_id to list of Auth objects.
    """
    logger.debug("Grouping %d auths by person", len(auths))

    auth_groups: dict[str, list[Auth]] = defaultdict(list)
    for auth in auths:
        auth_groups[auth.resource_id].append(auth)

    logger.debug("Grouped auths into %d person groups", len(auth_groups))
    return dict(auth_groups)


async def should_send_notification(auth: Auth) -> bool:
    """Check if a notification should be sent for this authorisation.

    Performs deduplication check to avoid sending duplicate notifications.

    Args:
        auth: Authorisation to check.

    Returns:
        True if notification should be sent, False if already sent.
    """
    return await _not_yet_sent("authId", auth.id)


def currency_key(resource_id: str, currency_id: int, expiry: date | None) -> str:
    """Name one person's currency at one expiry date, for the repeat check.

    Args:
        resource_id: STARS resource ID for the person.
        currency_id: STARS currency id.
        expiry: When it runs out.

    Returns:
        A key such as "R:125129/577/2027-05-01".
    """
    # Redo the currency and the date moves so it gets a fresh warning
    return f"{resource_id}/{currency_id}/{expiry}"


async def _not_yet_sent(field: str, value: int | str) -> bool:
    """Check nothing has gone out or been queued for one auth or currency.

    Args:
        field: Field to match, "authId" or "currencyKey".
        value: The auth ID or currency key.

    Returns:
        True if it still needs an email.
    """
    sent = {NotificationStatus.SENT.value, NotificationStatus.PENDING.value}
    existing = await database.get_notifications(field, value)
    # A failed send does not count so tomorrow gets another go
    if any(notif.get("status") in sent for notif in existing):
        logger.debug("Notification already exists for %s %s, skipping", field, value)
        return False
    return True


def _plural(n: int, one: str, many: str) -> str:
    """Write a count with the right word, as "1 currency" or "3 currencies".

    Args:
        n: How many.
        one: The word for one.
        many: The word for more than one.

    Returns:
        The count as text.
    """
    return f"{n} {one if n == 1 else many}"


def create_notification_batch(
    person: Person,
    user: User,
    auths: list[Auth],
    currencies: list[Currency],
    notification_type: NotificationType,
) -> NotificationBatch:
    """Create a notification batch for a person's auths and currencies.

    Args:
        person: The person, for their name and rank.
        user: User object with email details.
        auths: Expiring authorisations for this person.
        currencies: Amber currencies for this person.
        notification_type: Type of notification to send.

    Returns:
        NotificationBatch instance ready to send.
    """
    # Create auth summaries
    auth_summaries = [
        AuthSummary(
            authId=auth.id,
            mapId=auth.map_id,
            authName=auth.map_name,
            expiryDate=auth.expiry,
        )
        for auth in auths
        if auth.expiry
    ]
    currency_summaries = [
        CurrencySummary(
            currencyId=currency.id,
            currencyName=currency.name,
            expiryDate=currency.expiry,
        )
        for currency in currencies
        if currency.expiry
    ]

    # Only mention the kinds they actually have
    kinds = (
        (len(auth_summaries), "authorisation", "authorisations"),
        (len(currency_summaries), "currency", "currencies"),
    )
    what = " and ".join(_plural(n, one, many) for n, one, many in kinds if n)
    when = (
        "expired or expiring soon"
        if notification_type == NotificationType.EXPIRED
        else "expiring soon"
    )

    return NotificationBatch(
        userId=user.id,
        userEmail=user.email,
        resourceId=person.id,
        resourceName=person.name,
        rank=person.rank,
        notificationType=notification_type,
        subject=f"STARS: {what} {when}",
        status=NotificationStatus.PENDING,
        auths=auth_summaries,
        currencies=currency_summaries,
    )


def _create_empty_result() -> dict:
    """Create an empty result dictionary."""
    return {
        "success": True,
        "notifications_sent": 0,
        "notifications_failed": 0,
        "summary": {
            "total_expiring_auths": 0,
            "users_notified": 0,
            "emails_sent": 0,
        },
        "errors": [],
    }


def _create_error_result(error: Exception) -> dict:
    """Create an error result dictionary."""
    return {
        "success": False,
        "notifications_sent": 0,
        "notifications_failed": 0,
        "summary": {
            "total_expiring_auths": 0,
            "users_notified": 0,
            "emails_sent": 0,
        },
        "errors": [str(error)],
    }


async def _expiring_currencies(unit_id: str) -> dict[str, list[Currency]]:
    """Find amber currencies for everyone on the unit with a STARS user.

    Args:
        unit_id: Organisation unit ID.

    Returns:
        Each person's amber currencies, or nothing if STARS will not say.
    """
    try:
        people, _ = await asyncio.to_thread(stars_client.get_people_for_unit, unit_id)
        # Visitors on loan hear about currencies from their own unit
        ours = [p for p in people if str(p.org_unit_id) == str(unit_id)]
        if no_user := [p.id for p in ours if not p.user_id]:
            logger.warning("No STARS user for %s so currencies skipped", no_user)
        return await asyncio.to_thread(
            stars_client.get_expiring_currencies,
            [p.id for p in ours if p.user_id],
        )
    except Exception as e:
        # Auth emails still go out and currencies try again tomorrow
        logger.error("STARS currencies unreadable, auths only today: %s", e)
        return {}


async def _process_person_notification(
    resource_id: str,
    person_auths: list[Auth],
    person_currencies: list[Currency],
    unit_id: str,
    delay_seconds: int,
) -> tuple[bool, str | None]:
    """Process notification for a single person.

    Args:
        resource_id: Resource ID for the person.
        person_auths: List of authorisations for this person.
        person_currencies: Amber currencies for this person.
        unit_id: Expected organisation unit ID.
        delay_seconds: Delay in seconds before dispatching the Cloud Task.

    Returns:
        Tuple of (success, error_message).
    """
    logger.info(
        "Processing %d auths and %d currencies for %s",
        len(person_auths),
        len(person_currencies),
        resource_id,
    )

    # They asked us to stop so we stop
    if await database.is_opted_out(resource_id):
        logger.info("%s unsubscribed from expiry emails, skipping", resource_id)
        return True, "opted_out"

    # Validate the person belongs to the unit
    person = await asyncio.to_thread(stars_client.get_person, resource_id)
    if str(person.org_unit_id) != unit_id:
        logger.error("Invalid unit ID %s. Expected %s", person.org_unit_id, unit_id)
        raise ValueError("Invalid STARS unit ID set")

    # Get user details
    user = await asyncio.to_thread(stars_client.get_user, person.user_id)

    # Filter auths that need notification (deduplication)
    # An auth with no date has nothing to warn about
    auths_to_notify = [
        a for a in person_auths if a.expiry and await should_send_notification(a)
    ]
    # Nobody needs telling about the same currency twice
    currencies_to_notify = [
        c
        for c in person_currencies
        if await _not_yet_sent("currencyKey", currency_key(resource_id, c.id, c.expiry))
    ]

    if not auths_to_notify and not currencies_to_notify:
        logger.info("Everything for %s already notified, skipping", resource_id)
        return True, None

    # Determine notification type (expiring soon vs expired)
    today = date.today()
    has_expired = any(auth.expiry and auth.expiry < today for auth in auths_to_notify)
    notification_type = (
        NotificationType.EXPIRED if has_expired else NotificationType.EXPIRING_SOON
    )

    existing_batch = await database.get_pending_batch_for_user(
        user.id, notification_type=notification_type
    )
    if existing_batch:
        # Skip if a batch is already queued for this user and type.
        logger.info(
            "Pending notification batch already exists for %s, skipping", user.email
        )
        return True, "pending_batch_exists"

    # Create notification batch
    batch = create_notification_batch(
        person, user, auths_to_notify, currencies_to_notify, notification_type
    )

    # Persist the batch before queuing so the task can look it up.
    batch_id = await database.save_notification_batch(batch)

    try:
        cloud_tasks.enqueue_send_notification(batch_id, delay_seconds)
        logger.info("Queued notification batch %s for %s", batch_id, user.email)
        return True, None
    except Exception as e:
        error_msg = f"Failed to queue notification for {user.email}: {e}"
        logger.error("Failed to queue notification: %s", e)
        await database.update_notification_batch(
            batch_id=batch_id,
            status=NotificationStatus.FAILED,
            sent_at=datetime.now(),
            error=str(e),
        )
        return False, error_msg


async def check_and_notify_expiring_auths(
    unit_id: str | None = None, warning_days: int | None = None
) -> dict:
    """Check for expiring authorisations and send notifications.

    Main function that coordinates the entire notification workflow:
    1. Fetch expiring auths from STARS API
    2. Group by person
    3. Check for deduplication
    4. Create notification batch records
    5. Queue Cloud Tasks to send emails

    Args:
        unit_id: Organisation unit ID (defaults to config).
        warning_days: Days before expiry to warn (defaults to config).

    Returns:
        Dictionary with results summary including counts and errors.
    """
    # Use defaults from config if not provided
    if unit_id is None:
        unit_id = STARS_ORG_UNIT_ID
    if warning_days is None:
        warning_days = EXPIRY_WARNING_DAYS

    # Calculate expiry date threshold
    expiry_date = date.today() + timedelta(days=warning_days)

    logger.info(
        "Checking for auths expiring before %s for unit %s", expiry_date, unit_id
    )

    try:
        # Fetch expiring auths from STARS
        expiring_auths = await asyncio.to_thread(
            stars_client.get_expiring_auths_by_date, unit_id, expiry_date
        )
        currencies_by_person = await _expiring_currencies(unit_id)

        if not expiring_auths and not currencies_by_person:
            logger.info("No expiring authorisations or currencies found")
            return _create_empty_result()

        # Group by person
        auths_by_person = group_auths_by_person(expiring_auths)
        # Anyone with either kind gets one email with both in it
        people = sorted(auths_by_person.keys() | currencies_by_person.keys())
        logger.info(
            "Processing %d users with %d expired auths",
            len(people),
            len(expiring_auths),
        )

        notifications_sent = 0
        notifications_failed = 0
        errors = []
        queue_position = 0

        # Process each person
        for resource_id in people:
            try:
                # Stagger tasks to reduce concurrent email sends.
                delay_seconds = queue_position * CLOUD_TASKS_DISPATCH_DELAY_SECONDS
                success, error_msg = await _process_person_notification(
                    resource_id,
                    auths_by_person.get(resource_id, []),
                    currencies_by_person.get(resource_id, []),
                    unit_id,
                    delay_seconds,
                )
                if success:
                    if error_msg is None:
                        notifications_sent += 1
                        queue_position += 1
                else:
                    notifications_failed += 1
                    if error_msg:
                        errors.append(error_msg)
            except Exception as e:
                notifications_failed += 1
                error_msg = f"Failed to process notifications for {resource_id}: {e}"
                errors.append(error_msg)
                logger.error(error_msg, exc_info=True)

        # Return summary
        result = {
            "success": True,
            "notifications_sent": notifications_sent,
            "notifications_failed": notifications_failed,
            "summary": {
                "total_expiring_auths": len(expiring_auths),
                "users_notified": len(people),
                "emails_sent": notifications_sent,
            },
            "errors": errors,
        }

        logger.info(
            "Notification check complete: %d sent, %d failed",
            notifications_sent,
            notifications_failed,
        )
        return result

    except Exception as e:
        logger.error("Fatal error in notification check: %s", e, exc_info=True)
        return _create_error_result(e)


async def notify_expiring_auths_for_resource(
    resource_id: str, unit_id: str | None = None, warning_days: int | None = None
) -> dict:
    """Send expiring authorisation notifications for a single resource.

    Persists the batch and sends synchronously, skipping deduplication.

    Args:
        resource_id: STARS resource ID for the person (e.g., "R:125129").
        unit_id: Optional organisation unit ID (defaults to config).
        warning_days: Days before expiry to warn (defaults to config).

    Returns:
        Dictionary with results summary including counts and errors.
    """
    if unit_id is None:
        unit_id = STARS_ORG_UNIT_ID
    if warning_days is None:
        warning_days = EXPIRY_WARNING_DAYS

    today = date.today()
    expiry_date = today + timedelta(days=warning_days)

    logger.info(
        "Checking expiring auths for %s before %s (unit %s)",
        resource_id,
        expiry_date,
        unit_id,
    )

    try:
        # An auth's org unit is the issuing unit, so check the person's instead.
        person = await asyncio.to_thread(stars_client.get_person, resource_id)
        if str(person.org_unit_id) != str(unit_id):
            logger.error("Invalid unit ID %s. Expected %s", person.org_unit_id, unit_id)
            raise ValueError("Invalid STARS unit ID set")

        expiring_auths = [
            auth
            for auth in await asyncio.to_thread(
                stars_client.get_eng_auths_for_user, resource_id
            )
            if auth.expiry and auth.expiry <= expiry_date
        ]
        try:
            currencies = (
                await asyncio.to_thread(
                    stars_client.get_expiring_currencies, [resource_id]
                )
            ).get(resource_id, [])
        except stars_client.StarsAPIError as e:
            # Better to send just the auths than send nothing
            logger.error("STARS currencies unreadable for %s: %s", resource_id, e)
            currencies = []
        if not expiring_auths and not currencies:
            logger.info("Nothing expiring found for %s", resource_id)
            return _create_empty_result()

        user = await asyncio.to_thread(stars_client.get_user, person.user_id)
        notification_type = (
            NotificationType.EXPIRED
            if any(auth.expiry and auth.expiry < today for auth in expiring_auths)
            else NotificationType.EXPIRING_SOON
        )
        batch = create_notification_batch(
            person, user, expiring_auths, currencies, notification_type
        )

        # Save first: the batch ID drives the unsubscribe link and headers.
        batch_id = await database.save_notification_batch(batch)
        result = await send_notification_batch(batch_id)
        # Nothing went out so the reply should not say it did
        if result.get("status") != NotificationStatus.SENT.value:
            return _create_empty_result()

        return {
            "success": True,
            "notifications_sent": 1,
            "notifications_failed": 0,
            "summary": {
                "total_expiring_auths": len(expiring_auths),
                "users_notified": 1,
                "emails_sent": 1,
            },
            "errors": [],
        }

    except Exception as e:
        logger.error(
            "Fatal error in single-user notification check: %s", e, exc_info=True
        )
        return _create_error_result(e)


async def send_notification_batch(batch_id: str) -> dict:
    """Send a queued notification batch by ID.

    Args:
        batch_id: Notification batch ID to send.

    Returns:
        Result payload describing the send outcome.
    """
    batch_doc = await database.get_notification_batch(batch_id)
    if not batch_doc:
        return {
            "success": False,
            "batch_id": batch_id,
            "error": "Notification batch not found",
        }

    current_status = batch_doc.get("status")
    if current_status == NotificationStatus.SENT.value:
        return {
            "success": True,
            "batch_id": batch_id,
            "status": current_status,
            "message": "Notification already sent",
        }

    # Rehydrate the batch to reuse the existing email rendering logic.
    batch_data = dict(batch_doc)
    batch_data.pop("_id", None)
    batch = NotificationBatch.model_validate(batch_data)

    # They unsubscribed after it was queued so it never goes out
    if await database.is_opted_out(batch.resource_id):
        logger.info("Batch %s not sent as they unsubscribed", batch_id)
        status = NotificationStatus.FAILED
        await database.update_notification_batch(batch_id, status, error="Unsubscribed")
        return {"success": True, "batch_id": batch_id, "status": status.value}

    sent_at = datetime.now()
    error: str | None = None
    status = NotificationStatus.SENT

    try:
        email_service.send_notification_email(batch, batch_id=batch_id)
        logger.info("Notification sent to %s", batch.user_email)
    except Exception as e:
        status = NotificationStatus.FAILED
        error = str(e)
        logger.error("Failed to send notification for batch %s: %s", batch_id, e)

    common: dict[str, Any] = {
        "userId": batch.user_id,
        "userEmail": batch.user_email,
        "resourceId": batch.resource_id,
        "resourceName": batch.resource_name,
        "notificationType": batch.notification_type,
        "sentAt": sent_at,
        "status": status,
        "error": error,
    }
    notifications = [
        Notification(
            **common,
            authId=auth_summary.auth_id,
            mapId=auth_summary.map_id,
            authName=auth_summary.auth_name,
            expiryDate=auth_summary.expiry_date,
        )
        for auth_summary in batch.auths
    ]
    # One receipt per currency so tomorrow knows it has been done
    notifications += [
        Notification(
            **common,
            currencyKey=currency_key(batch.resource_id, c.currency_id, c.expiry_date),
            expiryDate=c.expiry_date,
        )
        for c in batch.currencies
    ]

    await database.finalise_notification_batch(
        batch_id=batch_id,
        status=status,
        sent_at=sent_at,
        error=error,
        notifications=notifications,
    )

    if status == NotificationStatus.FAILED:
        raise RuntimeError(f"Failed to send notification batch {batch_id}")

    return {
        "success": True,
        "batch_id": batch_id,
        "status": status.value,
    }
