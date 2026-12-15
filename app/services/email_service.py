"""Email service for sending authorisation expiry notifications via Resend.

Provides functions to send notification emails using the Resend API
with HTML and plain text templates.
"""

import html
import itertools
import logging
import re
from collections.abc import Sequence
from datetime import date, timedelta
from email.utils import formataddr, parseaddr
from urllib.parse import urljoin

import resend

from app.config import (
    CLOUD_TASKS_TARGET_URL,
    EMAIL_FROM,
    RESEND_API_KEY,
    ROSTER_CODE_TTL_MINUTES,
    ROSTER_URL,
)
from app.models.notifications import NotificationBatch
from app.models.roster import ChangeState, Part, RosterChange, Status
from app.services import roster_months

logger = logging.getLogger(__name__)

resend.api_key = RESEND_API_KEY

# Every email goes out under the same friendly name
ROSTER_FROM = formataddr(("VGS Notifications", parseaddr(EMAIL_FROM)[1]))

_GITHUB_URL = "https://github.com/mjennings061/vgs-stars"

_ROSTER_CSS = (
    "body { font-family: Arial, sans-serif; line-height: 1.6; color: #333;"
    " margin: 0; }"
    ".main { padding: 0 20px 16px; }"
    "h2 { color: #2c3e50; }"
    "table { border-collapse: collapse; width: 100%; margin: 20px 0; }"
    "th, td { border: 1px solid #ddd; padding: 8px; text-align: left;"
    " vertical-align: top; }"
    "th { background-color: #3498db; color: white; }"
    "tr:nth-child(even) { background-color: #f2f2f2; }"
    ".brand { background-color: #2c3e50; color: white; font-weight: bold;"
    " padding: 12px 20px; }"
    ".btn { display: inline-block; background-color: #3498db; color: white;"
    " text-decoration: none; padding: 10px 20px; border-radius: 4px;"
    " font-weight: bold; }"
    ".code { background-color: #f2f2f2; border: 1px solid #ddd; border-radius: 6px;"
    " text-align: center; font-size: 2em; letter-spacing: 0.2em;"
    " font-weight: bold; padding: 16px; color: #2c3e50; }"
    ".chip { display: inline-block; padding: 0 8px; border-radius: 10px;"
    " font-weight: bold; font-size: 0.9em; white-space: nowrap; }"
    ".y { background-color: #d5f5e3; color: #1e8449; }"
    ".n { background-color: #fadbd8; color: #c0392b; }"
    ".t { background-color: #fdebd0; color: #9c640c; }"
    ".c { background-color: #d6eaf8; color: #1f618d; }"
    ".b { background-color: #eaeded; color: #7f8c8d; }"
    ".ok { color: #1e8449; font-weight: bold; }"
    ".no { color: #c0392b; font-weight: bold; }"
    ".ch { color: #1f618d; font-weight: bold; }"
    ".muted { color: #7f8c8d; font-size: 0.9em; }"
    ".footer { margin-top: 30px; font-size: 0.9em; color: #7f8c8d; }"
)


class EmailServiceError(Exception):
    """Exception raised for email service errors."""


def build_unsubscribe_url(batch_id: str) -> str:
    """Build the unsubscribe URL for a notification batch.

    Args:
        batch_id: Notification batch ID, used as the unguessable token.

    Returns:
        Absolute URL to the unsubscribe endpoint.
    """
    # Cloud Tasks calls this same service, so its target URL gives us our own base.
    return urljoin(CLOUD_TASKS_TARGET_URL, f"/unsubscribe/{batch_id}")


def render_email_template(
    batch: NotificationBatch, unsubscribe_url: str | None = None
) -> resend.Emails.SendParams:
    """Build the expiry email for a person's auths and amber currencies.

    Args:
        batch: NotificationBatch with authorisations and currencies to include.
        unsubscribe_url: Link to include in the footer, if available.

    Returns:
        Resend send parameters.
    """
    today = roster_months.uk_today()
    auths = sorted(batch.auths, key=lambda a: a.expiry_date)
    currencies = sorted(batch.currencies, key=lambda c: c.expiry_date)
    first = min(item.expiry_date for item in [*auths, *currencies])
    total = _count(len(auths) + len(currencies), "item")
    earliest = _long_day(first, today)
    body = (
        f"<p>You have <strong>{total}</strong> in STARS expiring soon. "
        f"The earliest expiry is <strong>{earliest}</strong>.</p>"
    )
    text = [
        f"You have {total} in STARS expiring soon. "
        f"The earliest expiry is {earliest}."
    ]
    # Two tables because auths and currencies get renewed in different ways
    sections = [
        (
            "Authorisation",
            [(a.auth_name, a.expiry_date) for a in auths],
            "Renew authorisations through your QESO.",
        ),
        (
            "Currency",
            [(c.currency_name, c.expiry_date) for c in currencies],
            "Currencies renew when the training or check is logged in STARS.",
        ),
    ]
    for heading, items, how in sections:
        if not items:
            continue
        rows = [
            [name, _note(_long_day(day, today), [_left(day, today)])]
            for name, day in items
        ]
        body += _table([heading, "Expires"], rows) + f'<p class="muted">{how}</p>'
        text += [
            f"{name}: {_long_day(day, today)}, {_left(day, today)}."
            for name, day in items
        ] + [how]
    return _roster_email(
        batch.user_email,
        batch.subject,
        _greeting(batch.resource_name, batch.rank),
        body,
        text,
        button=None,
        system="STARS",
        unsubscribe_url=unsubscribe_url,
    )


def send_notification_email(
    batch: NotificationBatch, batch_id: str | None = None
) -> bool:
    """Send batched notification email via Resend.

    Args:
        batch: NotificationBatch with user and authorisation details.
        batch_id: Persisted batch ID. Enables the unsubscribe link and
            de-duplicates Cloud Tasks retries.

    Returns:
        True if email sent successfully.

    Raises:
        EmailServiceError: If email sending fails.
    """
    logger.info(
        "Sending notification email to %s for %d auths and %d currencies",
        batch.user_email,
        len(batch.auths),
        len(batch.currencies),
    )

    # Rendered outside the try so a template bug is not reported as a send failure.
    unsubscribe_url = build_unsubscribe_url(batch_id) if batch_id else None
    params = render_email_template(batch, unsubscribe_url)

    if unsubscribe_url:
        # RFC 8058 one-click. POST is the endpoint that actually unsubscribes.
        params["headers"] = {
            "List-Unsubscribe": f"<{unsubscribe_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }

    # Idempotency key stops Cloud Tasks retries sending the email twice.
    options: resend.Emails.SendOptions = (
        {"idempotency_key": f"auth-expiry/{batch_id}"} if batch_id else {}
    )

    try:
        email = resend.Emails.send(params, options)
    except Exception as e:
        logger.error("Error sending email to %s: %s", batch.user_email, e)
        raise EmailServiceError(f"Failed to send email: {e}") from e

    logger.info("Email sent to %s (id: %s)", batch.user_email, email.get("id"))
    return True


def send_signin_code_email(
    email_address: str, name: str, rank: str | None, code: str, key: str
) -> bool:
    """Send a roster sign-in code via Resend.

    Args:
        email_address: Where to send the code.
        name: Name of the person signing in.
        rank: Their rank, if STARS has one.
        code: The six-digit code.
        key: Hashed nonce, which de-duplicates Cloud Tasks retries.

    Returns:
        True if the email was sent successfully.

    Raises:
        EmailServiceError: If email sending fails.
    """
    logger.info("Sending roster sign-in code to %s", email_address)

    expires = (
        f"It expires in {ROSTER_CODE_TTL_MINUTES} minutes and can only be used once."
    )
    ignore = "If you did not ask to sign in, you can ignore this email."
    # Big code in a box and no button since they are already on the sign-in page
    params = _roster_email(
        email_address,
        f"Your roster sign-in code is {code}",
        _greeting(name, rank),
        "<p>Enter this code on the roster sign-in page:</p>"
        f'<div class="code">{html.escape(code)}</div>'
        f'<p>{expires}</p><p class="muted">{ignore}</p>',
        [f"Your roster sign-in code is {code}.", expires, ignore],
        button=None,
    )

    # Idempotency key stops Cloud Tasks retries sending the code twice.
    options: resend.Emails.SendOptions = {"idempotency_key": f"signin-code/{key}"}

    try:
        sent = resend.Emails.send(params, options)
    except Exception as e:
        # Same code went out before the email changed so this retry is done
        if getattr(e, "error_type", None) == "invalid_idempotent_request":
            logger.warning("Sign-in code for %s already sent", email_address)
            return True
        logger.error("Error sending sign-in code to %s: %s", email_address, e)
        raise EmailServiceError(f"Failed to send sign-in code: {e}") from e

    logger.info("Sign-in code sent to %s (id: %s)", email_address, sent.get("id"))
    return True


class _Html(str):
    """Markup we built ourselves, so the table leaves it alone."""


def _greeting(name: str, rank: str | None) -> str:
    """Greet someone by rank and surname, as "Hello Flt Lt Jennings,".

    Args:
        name: Their STARS name, such as "[107] Jennings".
        rank: Their rank, if STARS has one.

    Returns:
        The greeting, not yet escaped.
    """
    # Nobody says their STARS number out loud
    surname = re.sub(r"^\[\d+\]\s*", "", name)
    return f"Hello {rank} {surname}," if rank else f"Hello {surname},"


def _day(day: date) -> str:
    """Write a date as "Sat 9 Jan".

    Args:
        day: The date.

    Returns:
        The date as text.
    """
    return f"{day:%a} {day.day} {day:%b}"


def _long_day(day: date, today: date) -> str:
    """Write a date as "Sat 9 Jan", adding the year when it is not this one.

    Args:
        day: The date.
        today: Today, to tell if the year needs saying.

    Returns:
        The date as text.
    """
    # Av Med can be half a year off so the year earns its place
    return _day(day) if day.year == today.year else f"{_day(day)} {day.year}"


def _left(day: date, today: date) -> str:
    """Say how long until a date, as "in 13 days", "today" or "expired 2 days ago".

    Args:
        day: The date.
        today: Today.

    Returns:
        The time left as text.
    """
    left = (day - today).days
    if left == 0:
        return "today"
    # Already gone gets said plainly rather than as a minus number
    return (
        f"in {_count(left, 'day')}"
        if left > 0
        else f"expired {_count(-left, 'day')} ago"
    )


def _dates(days: Sequence[date], sep: str = ", ") -> str:
    """Write dates as "Sat 9, Sun 10 Jan", naming each month once.

    Args:
        days: The dates, in order.
        sep: What goes between dates.

    Returns:
        The dates as text.
    """
    # Only say the month when the next date is in a different one
    return sep.join(
        f"{day:%a} {day.day}"
        + ("" if after and after.month == day.month else f" {day:%b}")
        for day, after in itertools.zip_longest(days, days[1:])
    )


def _count(n: int, one: str, many: str | None = None) -> str:
    """Write a count with the right word, as "1 date" or "3 dates".

    Args:
        n: How many.
        one: The word for one.
        many: The word for more than one, if not just an added s.

    Returns:
        The count as text.
    """
    return f"{n} {one if n == 1 else many or one + 's'}"


def _and(parts: list[str]) -> str:
    """Join parts as "a, b and c".

    Args:
        parts: At least one part.

    Returns:
        The joined text.
    """
    # Commas all the way then "and" before the last one
    return " and ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)


# Each answer gets its own colour so a glance tells you what changed
_CHIPS = {
    Status.YES: "y",
    Status.NO: "n",
    Status.TBC: "t",
    Status.EXTERNAL_COURSE: "c",
}

# Green for yes red for no and blue for an admin edit
_OUTCOMES = {"approved": "ok", "rejected": "no", "changed": "ch"}


def _chip(status: Status | None, part: Part | None) -> _Html:
    """Show an answer as a coloured tag.

    Args:
        status: The answer, if there is one.
        part: Its half of the day, if any.

    Returns:
        The tag.
    """
    # No answer yet gets the grey tag
    css = _CHIPS.get(status, "b") if status else "b"
    return _Html(f'<span class="chip {css}">{_answer(status, part) or "blank"}</span>')


def _note(main: str, lines: list[str]) -> _Html:
    """Put greyed-out lines under some text in a table cell.

    Args:
        main: Markup for the cell, with outside text already escaped.
        lines: Plain text lines to grey out, escaped here.

    Returns:
        The cell.
    """
    muted = "<br>".join(html.escape(line) for line in lines)
    return _Html(f'{main}<br><span class="muted">{muted}</span>' if lines else main)


def _table(headers: list[str], rows: list[list[str]]) -> str:
    """Build a table, escaping every cell that is not our own markup.

    Args:
        headers: Column headings.
        rows: Cells for each row.

    Returns:
        The table.
    """
    head = "".join(f"<th>{h}</th>" for h in headers)
    # Anything a person typed gets made harmless before it goes in a cell
    body = "".join(
        "<tr>"
        + "".join(
            f"<td>{cell if isinstance(cell, _Html) else html.escape(cell)}</td>"
            for cell in row
        )
        + "</tr>"
        for row in rows
    )
    return f"<table><tr>{head}</tr>{body}</table>"


def _roster_email(
    to: str,
    subject: str,
    heading: str,
    body: str,
    text: list[str],
    button: str | None = "Open the roster",
    system: str = "Roster",
    unsubscribe_url: str | None = None,
) -> resend.Emails.SendParams:
    """Build a VGS email with the header strip, as used by the roster.

    Args:
        to: Recipient address.
        subject: Subject line, fixed text only.
        heading: Heading text, escaped here.
        body: Body markup, with outside text already escaped.
        text: Plain text lines for the text part.
        button: Words on the button to the roster, or None for no button.
        system: Which system it is from, "Roster" or "STARS".
        unsubscribe_url: Link to put in the footer, if any.

    Returns:
        Resend send parameters.
    """
    link = (
        f'<p><a class="btn" href="{html.escape(ROSTER_URL)}">{button}</a></p>'
        if button
        else ""
    )
    footer = f"This is an automated notification from the 661 VGS {system} system."
    # Expiry emails get a way out but roster emails come with the job
    leave = (
        f'<br><a href="{html.escape(unsubscribe_url)}">Unsubscribe</a>'
        if unsubscribe_url
        else ""
    )
    # Text and colours only with no pictures so Outlook has nothing to block
    page = (
        f"<html><head><style>{_ROSTER_CSS}</style></head><body>"
        f'<div class="brand">661 VGS {system}</div>'
        f'<div class="main"><h2>{html.escape(heading)}</h2>{body}{link}'
        '<p class="footer">This is an automated notification from the '
        f'<a href="{_GITHUB_URL}">661 VGS {system} system</a>.{leave}</p>'
        "</div></body></html>"
    )
    # Same words again for mail apps that skip the pretty version
    text = [heading, *text]
    if button:
        text.append(f"{button}: {ROSTER_URL}")
    text += [footer, _GITHUB_URL]
    if unsubscribe_url:
        text.append(f"Unsubscribe: {unsubscribe_url}")
    return {
        "from": ROSTER_FROM,
        "to": [to],
        "subject": subject,
        "html": page,
        "text": "\n\n".join(text),
    }


def roster_reminder_email(
    to: str,
    name: str,
    rank: str | None,
    gaps: Sequence[tuple[str, list[date], date]],
    today: date,
) -> resend.Emails.SendParams:
    """Build the reminder for someone with dates still blank.

    Args:
        to: Their address.
        name: Their name.
        rank: Their rank, if STARS has one.
        gaps: Each month or course title, its blank dates and when it freezes.
        today: Today in the UK, to count the days to each freeze.

    Returns:
        Resend send parameters.
    """
    total = _count(sum(len(dates) for _, dates, _ in gaps), "date")
    rows, lines = [], []
    for title, dates, freeze_at in gaps:
        # A countdown nudges harder than a date
        left = f"in {_count((freeze_at - today).days, 'day')}"
        rows.append([title, _dates(dates), _note(_day(freeze_at), [left])])
        lines.append(f"{title}: {_dates(dates)}. Freezes {_day(freeze_at)}, {left}.")
    ask = "Please answer before the freeze dates below."
    return _roster_email(
        to,
        "VGS Roster: Your dates are required",
        _greeting(name, rank),
        f"<p>You have <strong>{total}</strong> with no answer. {ask}</p>"
        + _table(["Roster", "Blank dates", "Freezes"], rows),
        [f"You have {total} with no answer. {ask}", *lines],
    )


def roster_tbc_email(
    to: str, name: str, rank: str | None, dates: Sequence[tuple[date, str | None]]
) -> resend.Emails.SendParams:
    """Build the nudge for someone whose TBC dates were due an answer today.

    Args:
        to: Their address.
        name: Their name.
        rank: Their rank, if STARS has one.
        dates: Each TBC date in order and the comment left on it.

    Returns:
        Resend send parameters.
    """
    total = _count(len(dates), "date")
    ask = "Please change each TBC to Y, N or C."
    # Greyed out when they left no comment so the column never looks broken
    none = _Html('<span class="muted">None</span>')
    rows = [[_day(day), _chip(Status.TBC, None), note or none] for day, note in dates]
    return _roster_email(
        to,
        "VGS Roster: Don't forget your TBC dates",
        _greeting(name, rank),
        f"<p>You said you would know about <strong>{total}</strong> by today. "
        f"{ask}</p>" + _table(["Date", "Answer", "Your comment"], rows),
        [f"Don't forget your TBC dates: {_dates([day for day, _ in dates])}. {ask}"],
        "Update my answers",
    )


def roster_missing_email(
    to: str, title: str, missing: list[tuple[str, int]]
) -> resend.Emails.SendParams:
    """Build the freeze-day email telling an admin who never answered.

    Args:
        to: The admin's address.
        title: The month or course that froze.
        missing: Everyone still with a blank date, and how many they left.

    Returns:
        Resend send parameters.
    """
    people = _count(len(missing), "person", "people")
    # Most blanks first so admins know who to chase
    worst = sorted(missing, key=lambda item: -item[1])
    later = "Any answer they give now comes to you for approval."
    # The title stays out of the subject, so admin-typed text never reaches a header.
    return _roster_email(
        to,
        "VGS Roster: A roster has frozen with gaps",
        f"{title} Roster Gaps",
        f"<p>The {html.escape(title)} roster froze today. "
        f"<strong>{people}</strong> left dates blank:</p>"
        + _table(["Name", "Blank dates"], [[n, str(count)] for n, count in worst])
        + f"<p>{later}</p>",
        [
            f"The {title} roster froze today. {people} left dates blank:",
            *(f"{n}: {count}" for n, count in worst),
            later,
        ],
    )


def _answer(status: Status | None, part: Part | None) -> str:
    """Write an answer the way the grid shows it, such as "Y AM".

    Args:
        status: The answer.
        part: Its half of the day, if any.

    Returns:
        The answer as text.
    """
    return " ".join(value.value for value in (status, part) if value)


def _from_to(change: RosterChange) -> str:
    """Write a change as "Y to N", or "blank to Y" for a new answer.

    Args:
        change: The change.

    Returns:
        The change as text.
    """
    before = _answer(change.from_status, change.from_part) or "blank"
    return f"{before} to {_answer(change.to_status, change.to_part)}"


def roster_changes_email(
    to: str, changes: list[RosterChange]
) -> resend.Emails.SendParams:
    """Build the email telling an admin which changes are waiting for approval.

    Args:
        to: The admin's address.
        changes: The changes waiting, newest first.

    Returns:
        Resend send parameters.
    """
    count = _count(len(changes), "change")
    rest = (
        "was asked for after the freeze and needs"
        if len(changes) == 1
        else "were asked for after the freeze and need"
    ) + " an admin's decision."
    # Before and after side by side so the change jumps out
    rows = [
        [
            c.updated_by_name,
            _day(c.date),
            _chip(c.from_status, c.from_part),
            _chip(c.to_status, c.to_part),
            c.reason or "",
        ]
        for c in changes
    ]
    # The reason is typed by a user, so it stays out of the subject.
    return _roster_email(
        to,
        "VGS Roster: Changes waiting for approval",
        "Changes waiting for approval",
        f"<p><strong>{count}</strong> {rest}</p>"
        + _table(["Name", "Date", "Before", "After", "Reason"], rows),
        [
            f"{count} {rest}",
            *(
                f"{c.updated_by_name}, {_day(c.date)}: {_from_to(c)}. "
                f"Reason: {c.reason or 'none given'}."
                for c in changes
            ),
        ],
        button="Review on the roster",
    )


def roster_user_changes_email(
    to: str, name: str, rank: str | None, changes: list[RosterChange]
) -> resend.Emails.SendParams:
    """Build the email telling a user what admins changed or decided on their answers.

    Args:
        to: The user's address.
        name: The user's name.
        rank: Their rank, if STARS has one.
        changes: Admin edits and decisions on their answers, newest first.

    Returns:
        Resend send parameters.
    """
    rows, lines = [], []
    tally = dict.fromkeys(_OUTCOMES, 0)
    for c in changes:
        said = [f"You said: {c.reason}"] if c.reason else []
        after = _chip(c.to_status, c.to_part)
        if c.state == ChangeState.REJECTED:
            outcome, by = "rejected", c.decided_by_name or ""
            # Said no so the old answer stays put
            asked = f"you asked for {_answer(c.to_status, c.to_part)}"
            after = _note(_chip(c.from_status, c.from_part), [asked])
            notes = [*said, f"Reply: {c.decision_comment}"]
        elif c.decided_by_name:
            outcome, by, notes = "approved", c.decided_by_name, said
        else:
            # An admin just went ahead and changed it
            outcome, by = "changed", c.updated_by_name
            notes = [f"Reason: {c.reason}"] if c.reason else []
        tally[outcome] += 1
        label = f'<span class="{_OUTCOMES[outcome]}">{outcome.capitalize()}</span>'
        rows.append(
            [
                _day(c.date),
                _chip(c.from_status, c.from_part),
                after,
                _note(f"{label} by {html.escape(by)}", notes),
            ]
        )
        what = "answer" if outcome == "changed" else "change"
        head = f"{_day(c.date)}: {by} {outcome} your {what} from {_from_to(c)}"
        lines.append(". ".join([head, *notes]) + ".")
    # Only mention the outcomes that actually happened
    done = [(word, n) for word, n in tally.items() if n]
    coloured = [f'<span class="{_OUTCOMES[w]}">{n} {w}</span>' for w, n in done]
    intro = f"An admin has dealt with {len(changes)} of your roster answers: "
    # The subject is fixed so text an admin typed cannot alter the email's headers.
    return _roster_email(
        to,
        "VGS Roster: Your answers have been updated",
        _greeting(name, rank),
        f"<p>{intro}{_and(coloured)}.</p>"
        + _table(["Date", "Before", "After", "Outcome"], rows),
        [f"{intro}{_and([f'{n} {w}' for w, n in done])}.", *lines],
    )


def roster_week_changes_email(
    to: str, changes: list[RosterChange], names: dict[str, str]
) -> resend.Emails.SendParams:
    """Build the email telling DS/DE which answers for this week have changed.

    Args:
        to: Their address.
        changes: Requests and changes to dates between today and Sunday, newest first.
        names: Each person's name by person id.

    Returns:
        Resend send parameters.
    """
    rows, lines = [], []
    for c in changes:
        # A request approved before this email went out still shows as a request.
        direct = c.state == ChangeState.APPROVED and not c.decided_by_name
        who = f"{'Changed' if direct else 'Requested'} by {c.updated_by_name}"
        # Squash line breaks so nobody can fake a line in the email
        why = f"Reason: {' '.join(c.reason.split())}" if c.reason else "No reason given"
        name = names.get(c.person_id, c.person_id)
        rows.append(
            [
                name,
                _day(c.date),
                _chip(c.from_status, c.from_part),
                _chip(c.to_status, c.to_part),
                _note(html.escape(who), [why]),
            ]
        )
        lines.append(f"{name}, {_day(c.date)}: {_from_to(c)}. {who}. {why}.")
    # Earliest to latest date so readers know which days to look at
    days = sorted({c.date for c in changes})
    span = _dates([days[0], days[-1]] if len(days) > 1 else days, " to ")
    count = _count(len(changes), "answer")
    rest = f"for {span} {'has' if len(changes) == 1 else 'have'} changed."
    return _roster_email(
        to,
        "VGS Roster: This week's answers have changed",
        "This week's answers have changed",
        f"<p><strong>{count}</strong> {rest}</p>"
        + _table(["Name", "Date", "Before", "After", "Who and why"], rows),
        [f"{count} {rest}", *lines],
    )


# Each name on a check row and when it ran out if STARS knows
_Lapsed = list[tuple[str, date | None]]


def _names(people: _Lapsed, year: int, plain: bool = False) -> str:
    """List names with each date beside it, greyed out unless plain.

    Args:
        people: Each name and its expiry, if STARS has one.
        year: The weekend's year, left off any date that shares it.
        plain: Commas and no markup, for the text part.

    Returns:
        The names as a table cell, or as text.
    """

    def when(day: date) -> str:
        # A lapse from years back looks fresh without its year
        return f"{day.day} {day:%b}" + ("" if day.year == year else f" {day.year}")

    if plain:
        return ", ".join(f"{n} {when(d)}" if d else n for n, d in people)
    return _Html(
        "<br>".join(
            html.escape(name)
            + (f' <span class="muted">{when(day)}</span>' if day else "")
            for name, day in people
        )
    )


# One check as its name and what it covers and whether it is bold and who is short
_CheckRow = tuple[str, str | None, bool, _Lapsed, _Lapsed]


def _check_table(
    kind: str, rows: Sequence[_CheckRow], year: int
) -> tuple[str, list[str]]:
    """Build one weekend checks table with an Expired and a Due column.

    Args:
        kind: Heading of the first column, "Currency" or "Authorisation".
        rows: Each row's label, note, bold, expired names and due names.
        year: The weekend's year, left off any date that shares it.

    Returns:
        The table, and a line of plain text per row.
    """
    cells, text = [], []
    for label, note, bold, expired, due in rows:
        name = f"<strong>{html.escape(label)}</strong>" if bold else html.escape(label)
        cells.append(
            [
                _note(name, [note] if note else []),
                _names(expired, year),
                _names(due, year),
            ]
        )
        # Plain text keeps the dates so nothing is lost without the table
        said = [
            f"{word} {_names(who, year, plain=True)}"
            for word, who in (("expired", expired), ("due", due))
            if who
        ]
        text.append(f"{label}: {'; '.join(said) or 'all in date'}.")
    columns = ['<span class="chip n">Expired</span>', '<span class="chip t">Due</span>']
    return _table([kind, *columns], cells), text


def roster_weekend_checks_email(
    to: str,
    saturday: date,
    attending: int,
    needing: int,
    tables: Sequence[tuple[str, Sequence[_CheckRow]]],
) -> resend.Emails.SendParams:
    """Build the Wednesday email telling DS/DE whose checks need renewing.

    Args:
        to: Their address.
        saturday: The Saturday of the coming weekend.
        attending: How many people said Y for the weekend.
        needing: How many of them have something to renew.
        tables: Each table's heading and its rows of label, note, bold, expired, due.

    Returns:
        Resend send parameters.
    """
    sunday = saturday + timedelta(days=1)
    # Only say the month twice when the weekend straddles two
    first = (
        f"{saturday.day}"
        if saturday.month == sunday.month
        else f"{saturday.day} {saturday:%b}"
    )
    heading = f"Auth/Currency Checks for {first}/{sunday.day} {sunday:%b}"
    people = _count(attending, "person", "people")
    verb = "is" if attending == 1 else "are"
    intro = f"{people} {verb} attending this weekend."
    if not needing:
        # Good news gets one line and no tables
        line = f"{intro} Nobody has checks or authorisations to renew."
        return _roster_email(
            to, f"VGS Roster: {heading}", heading, f"<p>{line}</p>", [line]
        )
    body = (
        f"<p><strong>{people}</strong> {verb} attending this weekend. "
        f"<strong>{needing} of them</strong> {'has' if needing == 1 else 'have'}"
        " checks or authorisations to renew.</p>"
    )
    need = "needs" if needing == 1 else "need"
    text = [f"{intro} {needing} of them {need} to renew something."]
    # An empty auth table would just be a header so it stays out
    for kind, rows in tables:
        if rows:
            table, lines = _check_table(kind, rows, saturday.year)
            body += table
            text += lines
    return _roster_email(to, f"VGS Roster: {heading}", heading, body, text)


def send_batch(emails: list[resend.Emails.SendParams], idempotency_key: str) -> list:
    """Send emails in Resend batches of 100, its limit per call.

    Args:
        emails: The emails to send.
        idempotency_key: Stops a rerun with the same emails sending them twice.

    Returns:
        Resend's per-email validation errors, each with the index it refers to.

    Raises:
        EmailServiceError: If a call fails.
    """
    errors = []
    for i, chunk in enumerate(itertools.batched(emails, 100)):
        key = f"{idempotency_key}/{i}"
        # Permissive, so one bad address from STARS does not stop everyone else's.
        options: resend.Batch.SendOptions = {
            "idempotency_key": key,
            "batch_validation": "permissive",
        }
        try:
            sent = resend.Batch.send(list(chunk), options)
        except Exception as e:
            # A rerun with changed data cannot resend, so this slice already went.
            if getattr(e, "error_type", None) == "invalid_idempotent_request":
                logger.warning("Email batch %s already sent today", key)
                continue
            logger.error("Error sending email batch %s: %s", key, e)
            raise EmailServiceError(f"Failed to send email batch: {e}") from e
        errors += [
            {**error, "index": error["index"] + i * 100}
            for error in sent.get("errors") or []
        ]
        logger.info("Sent email batch %s of %d", key, len(chunk))
    return errors
