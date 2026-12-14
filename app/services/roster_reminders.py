"""Who is due a reminder to fill in their dates, and which admin summaries are due."""

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import NamedTuple
from zoneinfo import ZoneInfo

from app.config import ROSTER_REMINDER_EVERY_DAYS, ROSTER_TIMEZONE
from app.models.roster import Role, Status
from app.services import roster_auth, roster_availability, roster_courses, roster_months

logger = logging.getLogger(__name__)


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
