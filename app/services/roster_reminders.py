"""Who is due a reminder to fill in their dates, and which admin summaries are due."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from app.config import (
    ROSTER_CHECK_AUTHS,
    ROSTER_CHECK_CURRENCIES,
    ROSTER_CHECK_GROUPS,
    ROSTER_CHECK_SKIP_UNDATED,
    ROSTER_DUTY_CURRENCY_ID,
    ROSTER_REMINDER_EVERY_DAYS,
    ROSTER_TIMEZONE,
    STARS_ORG_UNIT_ID,
)
from app.models.roster import Role, RosterPerson, Status
from app.models.stars import Auth, Currency
from app.services import (
    roster_auth,
    roster_availability,
    roster_courses,
    roster_months,
    stars_client,
)

logger = logging.getLogger(__name__)

# STARS puts this in front of ground crew names
GROUND_CREW = "{Grnd}"

# Every currency id and auth code points at the weekend checks row it belongs on
_ROW_OF: dict[int | str, int | str] = {
    **{cid: cid for cid, _ in ROSTER_CHECK_CURRENCIES},
    **{
        key: label
        for label, _, codes, ids in ROSTER_CHECK_GROUPS
        for key in (*codes, *ids)
    },
    **{code: code for code in ROSTER_CHECK_AUTHS},
}
# Current to Fly is the one row ground crew are left off
_FLY = ROSTER_CHECK_CURRENCIES[0][0]


class Gap(NamedTuple):
    """Blank dates on one month or course that has not frozen yet."""

    title: str
    dates: list[date]
    freeze_at: date


@dataclass(frozen=True)
class Reminder:
    """A person with blank dates on grids that have not frozen yet."""

    person_id: str
    name: str
    rank: str | None
    email: str
    gaps: list[Gap]


@dataclass(frozen=True)
class AdminSummary:
    """Everyone who still had a blank date on the day a month or course froze."""

    title: str
    person_ids: list[str]
    missing: list[tuple[str, int]]
    admin_emails: list[str]


@dataclass(frozen=True)
class CheckIn:
    """A person with TBC dates they said they would firm up by today."""

    person_id: str
    name: str
    rank: str | None
    email: str
    dates: list[tuple[date, str | None]]


class CheckRow(NamedTuple):
    """One currency or auth and who attending has let it lapse or nearly so."""

    label: str
    note: str | None
    bold: bool
    expired: list[tuple[str, date | None]]
    due: list[tuple[str, date | None]]


@dataclass(frozen=True)
class WeekendChecks:
    """Who attending the coming weekend has checks to renew, for DS/DE."""

    saturday: date
    attending: int
    needing: int
    currencies: list[CheckRow]
    auths: list[CheckRow]
    recipients: list[tuple[str, str]]


def is_due(today: date, opened: datetime | None) -> bool:
    """Say whether today is a reminder day, which is the same day for everyone.

    Args:
        today: Today in the UK.
        opened: When the newest month or course opened, if any has a time stored.

    Returns:
        True every ROSTER_REMINDER_EVERY_DAYS days after the newest opening.
    """
    if opened is None:
        # Nothing new has opened yet so stick to the old days
        return today.toordinal() % ROSTER_REMINDER_EVERY_DAYS == 0
    days = (today - opened.astimezone(ZoneInfo(ROSTER_TIMEZONE)).date()).days
    # Opening day already had its own email
    return days > 0 and days % ROSTER_REMINDER_EVERY_DAYS == 0


async def plan(
    today: date, opened: tuple[datetime, str] | None = None
) -> tuple[list[Reminder], list[AdminSummary]]:
    """Work out today's reminders and admin summaries.

    Args:
        today: Today in the UK.
        opened: When and which month or course just opened, to plan its email.

    Returns:
        The reminders due, and a summary for each month or course freezing today.
    """
    months = await roster_months.get_months(set(await roster_months.list_months()))
    grids = [(f"{roster_months.parse_month(m.month):%B}", m.month, m) for m in months]
    grids += [(c.title, c.course_id, c) for c in await roster_courses.list_courses()]
    newest = max(
        ((grid.opened_at, key) for _, key, grid in grids if grid.opened_at),
        default=None,
    )
    if opened is not None:
        # Only the newest opening sends so a few at once still make one email
        if newest != opened:
            return [], []
        due = [(title, grid) for title, _, grid in grids if grid.freeze_at > today]
    else:
        anchor = newest[0] if newest else None
        due = [
            (title, grid)
            for title, _, grid in grids
            if grid.freeze_at == today
            or (grid.freeze_at > today and is_due(today, anchor))
        ]
    if not due:
        return [], []

    people = await roster_auth.list_people()
    admin_emails = [p.email for p in people if p.role == Role.ADMIN and p.email]
    # Only dates still to come can be answered, so past blanks are not chased.
    dates = sorted({day for _, grid in due for day in grid.dates if day >= today})
    answers = await roster_availability.read_dates(
        dates, [person.person_id for person in people]
    )
    # Each date belongs to the grid that freezes it first, as the save route decides.
    locks = await roster_courses.lock_dates(dates)
    seen: set[str] = set()
    gaps: dict[str, list[Gap]] = {}
    summaries: list[AdminSummary] = []
    for title, grid in sorted(due, key=lambda item: item[1].freeze_at):
        wanted = {
            day.isoformat()
            for day in grid.dates
            if day >= today and locks.get(day) == grid.freeze_at
        } - seen
        seen |= wanted
        missing = []
        for person in people:
            # Any answer or pending change counts; only an untouched date is blank.
            blanks = sorted(wanted.difference(*answers.get(person.person_id, ({}, {}))))
            if blanks:
                missing.append((person, len(blanks)))
                if grid.freeze_at > today:
                    # Keep the actual dates so the email can list them
                    gaps.setdefault(person.person_id, []).append(
                        Gap(title, [*map(date.fromisoformat, blanks)], grid.freeze_at)
                    )
        # Freeze day only: a missed run or a freeze set after the run sends no summary.
        if grid.freeze_at == today and missing:
            if not admin_emails:
                logger.error("No admin email for the %s freeze summary", title)
                continue
            summaries.append(
                AdminSummary(
                    title,
                    [p.person_id for p, _ in missing],
                    [(p.name, count) for p, count in missing],
                    admin_emails,
                )
            )

    reminders: list[Reminder] = []
    for person in people:
        if person.person_id not in gaps:
            continue
        if not person.email:
            logger.info("Reminder due but no email: person %s", person.person_id)
            continue
        reminders.append(
            Reminder(
                person.person_id,
                person.name,
                person.rank,
                person.email,
                gaps[person.person_id],
            )
        )
    return reminders, summaries


async def check_ins(today: date) -> list[CheckIn]:
    """Find everyone with a TBC they said they would firm up by today.

    Args:
        today: Today in the UK.

    Returns:
        One check-in per person, listing each due TBC date and its comment.
    """
    months = await roster_months.get_months(set(await roster_months.list_months()))
    grids = [*months, *await roster_courses.list_courses()]
    # Only dates still to come can be firmed up
    dates = sorted({day for grid in grids for day in grid.dates if day > today})
    people = await roster_auth.list_people()
    answers = await roster_availability.read_dates(
        dates, [person.person_id for person in people]
    )
    found = []
    for person in people:
        entries, pending = answers.get(person.person_id, ({}, {}))
        # A change waiting on an admin means they already made up their mind
        due = [
            (date.fromisoformat(day), entry.comment)
            for day, entry in sorted(entries.items())
            if entry.status == Status.TBC
            and entry.check_by == today
            and day not in pending
        ]
        if not due:
            continue
        if not person.email:
            logger.info("Check-in due but no email: person %s", person.person_id)
            continue
        found.append(
            CheckIn(person.person_id, person.name, person.rank, person.email, due)
        )
    return found


def _lapsed(
    held: dict[str, list[Currency]],
    auths: list[Auth],
    names: dict[str, str],
    today: date,
    last: date,
) -> tuple[list[tuple[int | str, str, bool, date | None]], dict[str, str]]:
    """Pick out the currencies and auths that run out by the last day.

    Args:
        held: Each person's currencies from STARS.
        auths: The unit's auths expiring by the last day.
        names: Each attending person's name by person id.
        today: Today in the UK.
        last: The Sunday after the coming weekend.

    Returns:
        Each lapse as its row, person id, expired or not and date, and STARS's name
        for each single auth code.
    """
    hits: list[tuple[int | str, str, bool, date | None]] = []
    for person_id, currencies in held.items():
        if person_id not in names:
            continue
        for c in currencies:
            row = _ROW_OF.get(c.id)
            # Ground crew never fly so that row would only cry wolf
            if row is None or (
                row == _FLY and names[person_id].startswith(GROUND_CREW)
            ):
                continue
            red = c.state == "red" or (c.expiry is not None and c.expiry < today)
            if c.expiry is None:
                # Red with no date means never done so it counts as expired
                if red and c.id not in ROSTER_CHECK_SKIP_UNDATED:
                    hits.append((row, person_id, True, None))
            elif red or c.expiry <= last:
                hits.append((row, person_id, red, c.expiry))

    # Single auths take their row name from STARS
    labels: dict[str, str] = {}
    for a in auths:
        code = next(iter(a.map_name.split()), "")
        row = _ROW_OF.get(code)
        if row is not None and a.resource_id in names and a.expiry and a.expiry <= last:
            labels.setdefault(code, a.map_name)
            hits.append((row, a.resource_id, a.expiry < today, a.expiry))
    return hits, labels


def _check_row(
    label: str,
    note: str | None,
    bold: bool,
    people: dict[str, list[tuple[bool, date | None]]],
    names: dict[str, str],
) -> CheckRow:
    """Sort everyone short on one row into expired or due, once each.

    Args:
        label: What the row is called.
        note: What a grouped row covers, if anything.
        bold: Whether the row stands out.
        people: Each person's lapsed items on this row, as expired or not and when.
        names: Each person's name by person id.

    Returns:
        The row, soonest first in each column.
    """
    expired, due = [], []
    for person_id, items in people.items():
        # Anything expired trumps something merely due
        gone = [day for red, day in items if red]
        column, days = (expired, gone) if gone else (due, [day for _, day in items])
        dated = [day for day in days if day]
        column.append((names[person_id], min(dated, default=None)))

    def order(item: tuple[str, date | None]) -> tuple[bool, date, str]:
        # No date goes to the bottom of the pile
        return item[1] is None, item[1] or date.min, item[0]

    return CheckRow(
        label, note, bold, sorted(expired, key=order), sorted(due, key=order)
    )


async def weekend_checks(today: date) -> WeekendChecks | None:
    """Find who attending the coming weekend has checks or auths to renew.

    Args:
        today: Today in the UK.

    Returns:
        The checks and the DS/DE to send them to, or None if there is nobody to tell.

    Raises:
        StarsAPIError: If STARS cannot be read.
    """
    saturday = today + timedelta(days=(5 - today.weekday()) % 7)
    # Running out before next weekend ends makes this weekend the last chance
    last = saturday + timedelta(days=8)
    months = await roster_months.get_months(set(await roster_months.list_months()))
    grids = [*months, *await roster_courses.list_courses()]
    # A weekend taken off every grid is not happening so leave it be
    live = {day for grid in grids for day in grid.dates}
    weekend = [d for d in (saturday, saturday + timedelta(days=1)) if d in live]
    people = await roster_auth.list_people()
    answers = await roster_availability.read_dates(
        weekend, [p.person_id for p in people]
    )
    attending: dict[str, RosterPerson] = {}
    for p in people:
        entries, pending = answers.get(p.person_id, ({}, {}))
        # A change waiting on an admin is what they mean now
        said = {day: e.status for day, e in entries.items()}
        said.update({day: c.to_status for day, c in pending.items()})
        if Status.YES in said.values():
            attending[p.person_id] = p
    if not attending:
        logger.info("Nobody has a Y for %s so no weekend checks", saturday)
        return None

    held = await asyncio.to_thread(
        stars_client.get_currencies,
        [key for key in _ROW_OF if isinstance(key, int)],
        list(attending),
    )
    auths = await asyncio.to_thread(
        stars_client.get_expiring_auths_by_date, STARS_ORG_UNIT_ID, last
    )
    names = {person_id: p.name for person_id, p in attending.items()}
    hits, labels = _lapsed(held, auths, names, today, last)
    found: dict[int | str, dict[str, list[tuple[bool, date | None]]]] = {}
    for row, person_id, red, day in hits:
        found.setdefault(row, {}).setdefault(person_id, []).append((red, day))

    # The top two always show so a clean sheet is still plain to see
    currency_rows = [
        _check_row(name, None, i < 2, found.get(cid, {}), names)
        for i, (cid, name) in enumerate(ROSTER_CHECK_CURRENCIES)
        if i < 2 or cid in found
    ]
    auth_rows = [
        _check_row(label, note, True, found[label], names)
        for label, note, *_ in ROSTER_CHECK_GROUPS
        if label in found
    ] + [
        _check_row(labels[code], None, False, found[code], names)
        for code in ROSTER_CHECK_AUTHS
        if code in found
    ]

    # DS/DE are whoever holds FSC / FLAC in date
    recipients = [
        (person_id, p.email)
        for person_id, p in attending.items()
        if p.email
        and any(
            c.id == ROSTER_DUTY_CURRENCY_ID and c.state in stars_client.CURRENT_STATES
            for c in held.get(person_id, [])
        )
    ]
    if not recipients:
        logger.warning("No DS/DE with an email is attending %s", saturday)
        return None
    needing = len({person_id for row in found.values() for person_id in row})
    return WeekendChecks(
        saturday, len(attending), needing, currency_rows, auth_rows, recipients
    )
