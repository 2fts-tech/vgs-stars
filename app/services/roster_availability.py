"""Who said what about each flying date, one document per person per month."""

from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote

from google.cloud import firestore
from google.cloud.firestore_v1 import FieldFilter

from app.config import (
    ROSTER_AVAILABILITY_COLLECTION,
    ROSTER_CHANGES_COLLECTION,
    ROSTER_HISTORY_DAYS,
    STARS_ORG_UNIT_ID,
)
from app.models.roster import (
    ChangeState,
    RosterAvailability,
    RosterChange,
    RosterEntry,
    RosterPending,
    Status,
)
from app.services import database, roster_months


class ReasonRequired(Exception):
    """A change after the freeze was asked for without saying why."""


class CheckByOutOfRange(Exception):
    """A new check-by date is not between tomorrow and the eve of the day."""


class UnknownChange(Exception):
    """No change has that id."""


class NotPending(Exception):
    """The change has already been decided."""


class NothingToAcknowledge(Exception):
    """The answer has changed, needs no acknowledging, or already has been."""


def _key(month: str, person_id: str) -> str:
    """Build the document id for one person's month.

    Args:
        month: Year and month, as 2026-11.
        person_id: STARS person identifier.

    Returns:
        Document id of the form ``{squadronId}:{month}:{personId}``.
    """
    # Quoting keeps an id like "a/b" one path segment instead of a 500.
    return f"{STARS_ORG_UNIT_ID}:{month}:{quote(person_id, safe='')}"


def _dump(model) -> dict:
    """Turn a model into the document Firestore stores.

    Args:
        model: Any roster model.

    Returns:
        The camelCase, JSON-safe document.
    """
    return model.model_dump(by_alias=True, mode="json")


async def read_dates(
    dates: list[date], person_ids: list[str]
) -> dict[str, tuple[dict[str, RosterEntry], dict[str, RosterPending]]]:
    """Read everyone's answers for a grid's dates, across every month they span.

    Args:
        dates: The grid's dates.
        person_ids: Everyone whose row the grid needs.

    Returns:
        Each person's answers and pending changes on those dates, keyed by
        person id. Anyone with a record for those months is in, even if empty.
    """
    wanted = {day.isoformat() for day in dates}
    months = sorted({roster_months.owner_month(day) for day in dates})
    col = database.get_collection(ROSTER_AVAILABILITY_COLLECTION)
    # Fetching by id needs no composite index, which the emulator cannot enforce.
    refs = [col.document(_key(m, p)) for m in months for p in person_ids]
    if not refs:
        return {}

    rows: dict[str, tuple[dict[str, RosterEntry], dict[str, RosterPending]]] = {}
    async for snapshot in database.get_client().get_all(refs):
        if snapshot.exists:
            record = RosterAvailability.model_validate(snapshot.to_dict())
            entries, pending = rows.setdefault(record.person_id, ({}, {}))
            entries.update(
                {day: e for day, e in record.entries.items() if day in wanted}
            )
            pending.update(
                {day: p for day, p in record.pending.items() if day in wanted}
            )
    return rows


def _write_entry(
    transaction, month: str, person_id: str, day: str, entry: RosterEntry
) -> None:
    """Put an answer on the grid and clear any pending marker for that date.

    Args:
        transaction: The transaction to write in.
        month: Year and month, as 2026-11.
        person_id: Whose row is being written.
        day: The date, as 2026-11-08.
        entry: The answer and who set it.
    """
    ref = database.get_collection(ROSTER_AVAILABILITY_COLLECTION).document(
        _key(month, person_id)
    )
    # Merging writes just this date, so saving two dates at once cannot clash.
    transaction.set(
        ref,
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": month,
            "personId": person_id,
            "entries": {day: _dump(entry)},
            "pending": {day: firestore.DELETE_FIELD},
        },
        merge=True,
    )


async def save(
    month: str,
    person_id: str,
    day: str,
    entry: RosterEntry,
    *,
    needs_approval: bool,
    week: bool,
    keep_check_by: bool,
) -> tuple[str | None, bool]:
    """Write one person's answer, or ask an admin to approve it.

    A change of answer that needs approval becomes a pending change. A blank
    being filled, or only the comment or check-by date changing, lands straight
    away. Any save closes a change already waiting on that date as superseded, so
    a user saving their original answer again cancels their own request.

    Args:
        month: Year and month, as 2026-11.
        person_id: Whose row is being written.
        day: The date, as 2026-11-08.
        entry: The answer and who set it.
        needs_approval: True for a member writing a frozen date.
        week: True for a date between today and this Sunday.
        keep_check_by: True when the request left the check-by date out.

    Returns:
        The change to email someone about, if any, and whether the answer was saved.

    Raises:
        ReasonRequired: If a pending change would carry no comment.
        CheckByOutOfRange: If a new check-by date is not from tomorrow to the day
            before.
    """
    client = database.get_client()
    ref = database.get_collection(ROSTER_AVAILABILITY_COLLECTION).document(
        _key(month, person_id)
    )
    changes = database.get_collection(ROSTER_CHANGES_COLLECTION)
    # Set only once a change closes, as a timestamp so TTL can read it.
    expire_at = entry.updated_at + timedelta(days=ROSTER_HISTORY_DAYS)
    # Remember what they sent in case the save needs a second go
    sent = entry.check_by

    def change(state: ChangeState, current: RosterEntry | None) -> RosterChange:
        """Record this write in the change log, with the answer it replaces."""
        return RosterChange(
            squadron_id=STARS_ORG_UNIT_ID,
            month=month,
            person_id=person_id,
            date=date.fromisoformat(day),
            from_status=current.status if current else None,
            from_part=current.part if current else None,
            to_status=entry.status,
            to_part=entry.part,
            reason=entry.comment,
            check_by=entry.check_by,
            state=state,
            updated_by=entry.updated_by,
            updated_by_name=entry.updated_by_name,
            updated_at=entry.updated_at,
        )

    @firestore.async_transactional
    async def write(transaction) -> tuple[str | None, bool]:
        """Decide, inside one transaction, whether the answer lands."""
        nonlocal entry
        snapshot = await ref.get(transaction=transaction)
        record = (
            RosterAvailability.model_validate(snapshot.to_dict())
            if snapshot.exists
            else None
        )
        current = record.entries.get(day) if record else None
        pending = record.pending.get(day) if record else None

        saved = current.check_by if current and current.status == Status.TBC else None
        # No date sent means keep the old one so a quick edit never loses it
        keep = keep_check_by and entry.status == Status.TBC
        entry = entry.model_copy(update={"check_by": saved if keep else sent})
        # A new reminder date must fall between tomorrow and the day before
        if (
            entry.check_by
            and entry.check_by != saved
            and not roster_months.uk_today() < entry.check_by < date.fromisoformat(day)
        ):
            raise CheckByOutOfRange

        # The newest save wins so an older request steps aside
        if pending:
            transaction.update(
                changes.document(pending.change_id),
                {
                    "state": ChangeState.SUPERSEDED.value,
                    "decidedBy": entry.updated_by,
                    "decidedByName": entry.updated_by_name,
                    "decidedAt": entry.updated_at.isoformat(),
                    "expireAt": expire_at,
                },
            )

        if needs_approval:
            # AM to PM is a change of answer too, so the part is compared.
            answer = (entry.status, entry.part)
            if current and (current.status, current.part) != answer:
                if not entry.comment:
                    raise ReasonRequired
                change_ref = changes.document()
                transaction.set(
                    change_ref,
                    # Each stays false until its own email has gone out.
                    {
                        **_dump(change(ChangeState.PENDING, current)),
                        "notified": False,
                        **({"weekNotified": False} if week else {}),
                    },
                )
                transaction.set(
                    ref,
                    {
                        "pending": {
                            day: _dump(
                                RosterPending(
                                    change_id=change_ref.id,
                                    to_status=entry.status,
                                    to_part=entry.part,
                                    reason=entry.comment,
                                )
                            )
                        }
                    },
                    merge=True,
                )
                return change_ref.id, False

        # Saving the same answer again leaves it alone and only drops any request
        if (
            (needs_approval or not pending)
            and current
            and (current.status, current.part, current.comment, current.check_by)
            == (entry.status, entry.part, entry.comment, entry.check_by)
        ):
            if pending:
                transaction.set(
                    ref, {"pending": {day: firestore.DELETE_FIELD}}, merge=True
                )
            return None, True
        _write_entry(transaction, month, person_id, day, entry)
        before = (current.status, current.part) if current else None
        changed = before != (entry.status, entry.part)
        # Emails the user when an admin changes their answer, not just its comment.
        notify = entry.updated_by != person_id and changed
        # Emails DS/DE when an answer for this week changes.
        alert = week and changed
        change_ref = changes.document()
        # Appended, never updated, so an overwritten answer stays on the record.
        transaction.set(
            change_ref,
            {
                **_dump(change(ChangeState.APPROVED, current)),
                "expireAt": expire_at,
                **({"userNotified": False} if notify else {}),
                **({"weekNotified": False} if alert else {}),
            },
        )
        return (change_ref.id if notify or alert else None), True

    return await write(client.transaction())


async def decide(
    change_id: str,
    *,
    approve: bool,
    decided_by: str,
    decided_by_name: str,
    comment: str | None = None,
) -> None:
    """Approve or reject a pending change, once.

    Args:
        change_id: The change to decide.
        approve: True to write the new answer, False to leave the old one.
        decided_by: The admin deciding.
        decided_by_name: Their name.
        comment: The admin's reason, sent to the person on a rejection.

    Raises:
        UnknownChange: If there is no such change.
        NotPending: If it has already been decided.
    """
    client = database.get_client()
    ref = database.get_collection(ROSTER_CHANGES_COLLECTION).document(change_id)
    now = datetime.now(UTC)

    @firestore.async_transactional
    async def apply(transaction) -> None:
        """Check it is still pending and close it, so only one admin wins."""
        snapshot = await ref.get(transaction=transaction)
        if not snapshot.exists:
            raise UnknownChange
        record = RosterChange.model_validate(snapshot.to_dict())
        if record.state != ChangeState.PENDING:
            raise NotPending

        day = record.date.isoformat()
        if approve:
            entry = RosterEntry(
                status=record.to_status,
                part=record.to_part,
                comment=record.reason,
                check_by=record.check_by,
                updated_by=record.updated_by,
                updated_by_name=record.updated_by_name,
                updated_at=now,
            )
            _write_entry(transaction, record.month, record.person_id, day, entry)
        else:
            transaction.set(
                database.get_collection(ROSTER_AVAILABILITY_COLLECTION).document(
                    _key(record.month, record.person_id)
                ),
                {"pending": {day: firestore.DELETE_FIELD}},
                merge=True,
            )

        state = ChangeState.APPROVED if approve else ChangeState.REJECTED
        transaction.update(
            ref,
            {
                "state": state.value,
                "decidedBy": decided_by,
                "decidedByName": decided_by_name,
                "decidedAt": now.isoformat(),
                "decisionComment": comment,
                "expireAt": now + timedelta(days=ROSTER_HISTORY_DAYS),
                "userNotified": False,
            },
        )

    await apply(client.transaction())


async def acknowledge(
    month: str, person_id: str, day: str, *, seen: datetime, by: str, by_name: str
) -> None:
    """Record that an admin has seen an answer that landed after the freeze.

    Args:
        month: Year and month, as 2026-11.
        person_id: Whose row it is.
        day: The date, as 2026-11-08.
        seen: When the answer the admin saw was set, so a newer one is refused.
        by: The admin.
        by_name: Their name.

    Raises:
        NothingToAcknowledge: If the answer has changed, needs no acknowledging,
            or already has been.
    """
    ref = database.get_collection(ROSTER_AVAILABILITY_COLLECTION).document(
        _key(month, person_id)
    )

    @firestore.async_transactional
    async def apply(transaction) -> None:
        """Check it is still the answer the admin saw, so only one admin wins."""
        snapshot = await ref.get(transaction=transaction)
        entry = (
            RosterAvailability.model_validate(snapshot.to_dict()).entries.get(day)
            if snapshot.exists
            else None
        )
        if (
            entry is None
            or not entry.after_freeze
            or entry.acknowledged_at is not None
            or entry.updated_at != seen
        ):
            raise NothingToAcknowledge
        # Merging touches only these fields, so the answer itself is untouched.
        transaction.set(
            ref,
            {
                "entries": {
                    day: {
                        "acknowledgedBy": by,
                        "acknowledgedByName": by_name,
                        "acknowledgedAt": datetime.now(UTC).isoformat(),
                    }
                }
            },
            merge=True,
        )

    await apply(database.get_client().transaction())


async def list_changes(
    state: ChangeState | None = None,
    notified: bool | None = None,
    user_notified: bool | None = None,
    week_notified: bool | None = None,
) -> list[tuple[str, RosterChange]]:
    """List logged changes across every grid, newest first.

    Args:
        state: Only changes in this state, or every change.
        notified: Only changes the admins have, or have not, been emailed about.
        user_notified: Only changes whose user has, or has not, been emailed about them.
        week_notified: Only changes DS/DE have, or have not, been emailed about.

    Returns:
        Each change with its id.
    """
    query = database.get_collection(ROSTER_CHANGES_COLLECTION).where(
        filter=FieldFilter("squadronId", "==", STARS_ORG_UNIT_ID)
    )
    if state is not None:
        query = query.where(filter=FieldFilter("state", "==", state.value))
    if notified is not None:
        query = query.where(filter=FieldFilter("notified", "==", notified))
    if user_notified is not None:
        query = query.where(filter=FieldFilter("userNotified", "==", user_notified))
    if week_notified is not None:
        query = query.where(filter=FieldFilter("weekNotified", "==", week_notified))

    # ponytail: sorted here to avoid a composite index; page it if the log gets big.
    rows = [
        (doc.id, RosterChange.model_validate(doc.to_dict()))
        async for doc in query.stream()
    ]
    return sorted(rows, key=lambda row: row[1].updated_at, reverse=True)


async def mark_notified(change_ids: list[str], field: str = "notified") -> None:
    """Record that these changes have been emailed about.

    Args:
        change_ids: The changes the email covered.
        field: Who was emailed: the admins, the user or DS/DE.
    """
    col = database.get_collection(ROSTER_CHANGES_COLLECTION)
    batch = database.get_client().batch()
    for change_id in change_ids:
        batch.update(col.document(change_id), {field: True})
    await batch.commit()
