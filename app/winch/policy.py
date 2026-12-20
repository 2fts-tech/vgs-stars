"""Who may do what on the winch, from their cached STARS qualifications.

Pure functions: no Firestore and no HTTP. Each refusal is a 403 whose detail
carries a readable message and a stable code that EAGLE can branch on.
"""

from datetime import UTC, date, datetime, timedelta
from enum import Enum
from functools import partial
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status

from app.models.winch import QualificationRecord, QualificationStatus

AMBER_WINDOW = timedelta(days=30)
SQUADRON_TZ = ZoneInfo("Europe/London")
MAX_CACHE_AGE = timedelta(days=7)
VALID_STATES = frozenset({"green", "amber"})
QUALIFICATIONS = ("c005", "e004", "c003", "rolling")


def refuse(code: str, message: str) -> HTTPException:
    """Build the 403 for a refused winch action."""
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"detail": message, "code": code},
    )


def _as_utc(moment: datetime) -> datetime:
    """Treat a naive datetime as UTC so it compares with an aware one."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


def _london_date(moment: datetime) -> date:
    """The squadron's calendar date at `moment` (naive counts as UTC)."""
    return _as_utc(moment).astimezone(SQUADRON_TZ).date()


def effective_state(qual: QualificationStatus, now: datetime) -> str | None:
    """The cached state, re-checked against its expiry at `now`.

    STARS expiries are calendar dates, valid through their last day, as the
    roster reminders treat them. Days are Europe/London dates.
    """
    if qual.state is None:
        return None
    state = qual.state.lower()
    if state not in VALID_STATES or qual.expiry is None:
        return state
    remaining = _london_date(qual.expiry) - _london_date(now)
    if remaining < timedelta(0):
        return "red"
    if remaining <= AMBER_WINDOW:
        return "amber"
    return state


def is_valid(qual: QualificationStatus, now: datetime) -> bool:
    """Whether the qualification is green or amber at `now`."""
    return effective_state(qual, now) in VALID_STATES


def _usable(record: QualificationRecord | None, now: datetime) -> QualificationRecord:
    """The record, unless it is missing or too old to trust."""
    if record is None or _as_utc(now) - _as_utc(record.checked_at) > MAX_CACHE_AGE:
        raise refuse(
            "qualifications_unavailable",
            "Your STARS qualifications can't be checked right now. "
            "Try again once STARS is back.",
        )
    return record


def effective_qualifications(
    record: QualificationRecord | None, now: datetime
) -> dict[str, str | None]:
    """Effective state of each winch qualification, or 403 if there's no cache."""
    record = _usable(record, now)
    return {
        name: effective_state(getattr(record, name), now) for name in QUALIFICATIONS
    }


class Action(str, Enum):
    """Winch actions a person may be allowed to take."""

    DAILY_INSPECTION = "daily_inspection"
    SIGN_ON = "sign_on"
    SIGN_ON_WITH_TRAINEE = "sign_on_with_trainee"
    LAUNCH = "launch"  # also burns and corrections
    CABLE_CHECK = "cable_check"
    FINISH = "finish"
    REPAIR = "repair"  # as the worker or the supervisor


def _valid(states: dict[str, str | None], *names: str) -> bool:
    """Whether any of the named qualifications is green or amber."""
    return any(states[name] in VALID_STATES for name in names)


def _current(record: QualificationRecord | None, now: datetime) -> dict:
    """Effective states, refusing anyone without valid rolling currency."""
    states = effective_qualifications(record, now)
    if not _valid(states, "rolling"):
        raise refuse(
            "rolling_currency_invalid",
            "Your rolling winch currency (Skylaunch Winching) isn't valid.",
        )
    return states


def _require_any_winch_qual(record: QualificationRecord | None, now: datetime):
    """Rolling currency plus any of C005, E004 or C003."""
    if not _valid(_current(record, now), "c005", "e004", "c003"):
        raise refuse(
            "winch_qual_required",
            "You need a valid C005, E004 or C003 to do this.",
        )


def check_daily_inspection(record: QualificationRecord | None, now: datetime):
    """A daily inspection needs rolling currency and C005."""
    if not _valid(_current(record, now), "c005"):
        raise refuse(
            "c005_required", "You need a valid C005 to do the daily inspection."
        )


def check_sign_on(
    record: QualificationRecord | None, now: datetime, *, with_trainee: bool
):
    """Signing on alone needs C005; signing on with a trainee needs E004 or C003."""
    states = _current(record, now)
    instructor = _valid(states, "e004", "c003")
    if with_trainee and not instructor:
        if _valid(states, "c005"):
            raise refuse(
                "trainee_not_allowed",
                "You need a valid E004 or C003 to sign on with a trainee.",
            )
        raise refuse(
            "instructor_qual_required",
            "You need a valid E004 or C003 to sign on with a trainee.",
        )
    if not with_trainee and not _valid(states, "c005"):
        if instructor:
            raise refuse(
                "trainee_required",
                "Without a valid C005 you can only sign on with a trainee.",
            )
        raise refuse("c005_required", "You need a valid C005 to sign on.")


def check_launch(record: QualificationRecord | None, now: datetime):
    """Recording a launch, burn or correction."""
    _require_any_winch_qual(record, now)


def check_cable_check(record: QualificationRecord | None, now: datetime):
    """Signing the cable check."""
    _require_any_winch_qual(record, now)


def check_finish(record: QualificationRecord | None, now: datetime):
    """Finishing the day."""
    _require_any_winch_qual(record, now)


def check_repair(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    worker_id: str,
    worker: QualificationRecord | None,
    supervisor_id: str,
    supervisor: QualificationRecord | None,
    now: datetime,
):
    """A repair needs a C005 worker and a different C005 supervisor.

    Rolling currency isn't needed. This checks the named people, not whoever
    records the repair.
    """
    if worker_id == supervisor_id:
        raise refuse("repair_same_person", "The repair supervisor can't be the worker.")
    if not _valid(effective_qualifications(worker, now), "c005"):
        raise refuse(
            "repair_worker_unqualified", "The repair worker needs a valid C005."
        )
    if not _valid(effective_qualifications(supervisor, now), "c005"):
        raise refuse(
            "repair_supervisor_unqualified",
            "The repair supervisor needs a valid C005.",
        )


def _check_repair_worker(record: QualificationRecord | None, now: datetime):
    """Whether this person could be a repair worker or supervisor."""
    if not _valid(effective_qualifications(record, now), "c005"):
        raise refuse(
            "repair_worker_unqualified", "The repair worker needs a valid C005."
        )


_CHECKS = {
    Action.DAILY_INSPECTION: check_daily_inspection,
    Action.SIGN_ON: partial(check_sign_on, with_trainee=False),
    Action.SIGN_ON_WITH_TRAINEE: partial(check_sign_on, with_trainee=True),
    Action.LAUNCH: check_launch,
    Action.CABLE_CHECK: check_cable_check,
    Action.FINISH: check_finish,
    Action.REPAIR: _check_repair_worker,
}


def allowed_actions(record: QualificationRecord | None, now: datetime) -> set[Action]:
    """Every action the person may take now; empty if their cache is unusable."""
    allowed = set()
    for action, check in _CHECKS.items():
        try:
            check(record, now)
        except HTTPException:
            continue
        allowed.add(action)
    return allowed
