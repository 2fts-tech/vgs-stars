"""Pydantic models for roster documents stored in Firestore."""

from datetime import date, datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel

# Generated aliases keep __init__ on the field names, which per-field alias= breaks.
DOCUMENT = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="allow")


def normalise_email(email: str | None) -> str | None:
    """An address as stored and compared: trimmed and lower case, or None."""
    return (email or "").strip().lower() or None


class Role(str, Enum):
    """What a signed-in person is allowed to do."""

    MEMBER = "member"
    ADMIN = "admin"


class RosterPerson(BaseModel):
    """A squadron member cached from STARS, plus their roster role."""

    model_config = DOCUMENT

    squadron_id: str
    person_id: str
    name: str
    email: str | None = None
    # Field names match stars.Person, so the sync job is a straight copy.
    initials: str | None = None
    rank: str | None = None
    instruct_cat: str | None = None
    role: Role = Role.MEMBER
    # Leavers are kept for their answers; a missing field means active.
    is_active: bool = True

    @field_validator("email")
    @classmethod
    def _normalise_email(cls, email: str | None) -> str | None:
        """Store addresses trimmed and lower case, so EAGLE can match them exactly."""
        return normalise_email(email)


class RosterCode(BaseModel):
    """A pending sign-in code, keyed in Firestore by the hash of its nonce."""

    model_config = DOCUMENT

    squadron_id: str
    person_id: str
    code_hash: str = Field(..., description="SHA-256 of the code")
    attempts: int = 0
    used: bool = False
    expires_at: datetime


class RosterSession(BaseModel):
    """A signed-in session, keyed in Firestore by the hash of its token."""

    model_config = DOCUMENT

    squadron_id: str
    person_id: str
    name: str
    role: Role = Role.MEMBER
    expires_at: datetime


class RosterMonth(BaseModel):
    """A month of flying dates, keyed in Firestore by ``{squadronId}:{month}``."""

    model_config = DOCUMENT

    squadron_id: str
    month: str = Field(..., description="Year and month, as 2026-11")
    dates: list[date] = Field(default_factory=list)
    freeze_at: date
    # Older months have none so they follow the newest opening
    opened_at: datetime | None = None

    # No frozen flag. It is computed from freeze_at, never stored.


class RosterCourse(BaseModel):
    """A named run of flying dates, keyed by ``{squadronId}:{courseId}``."""

    model_config = DOCUMENT

    squadron_id: str
    course_id: str
    title: str
    dates: list[date] = Field(default_factory=list)
    freeze_at: date
    opened_at: datetime | None = None
    # Removing only hides a course, so nothing about it is lost.
    removed_by: str | None = None
    removed_at: datetime | None = None


class RosterDay(BaseModel):
    """The note boxes above one date, keyed by ``{squadronId}:{date}``."""

    model_config = DOCUMENT

    squadron_id: str
    date: date
    event: str | None = None
    accommodation: str | None = None
    gs: str | None = None
    updated_by: str
    updated_by_name: str
    updated_at: datetime


class Status(str, Enum):
    """What a person said about one date, blank being no entry at all."""

    YES = "Y"
    NO = "N"
    TBC = "TBC"
    # Away on a course elsewhere; nothing to do with the squadron's own courses.
    EXTERNAL_COURSE = "C"


class Part(str, Enum):
    """Which half of the day a Y covers, None being all day."""

    AM = "AM"
    PM = "PM"


class RosterEntry(BaseModel):
    """One person's answer for one date, and who put it there."""

    model_config = DOCUMENT

    status: Status
    part: Part | None = None
    comment: str | None = None
    # The day a TBC promised to firm up by so we can give them a nudge
    check_by: date | None = None
    updated_by: str
    updated_by_name: str
    updated_at: datetime
    # A user's save after the freeze, and which admin acknowledged it and when.
    after_freeze: bool = False
    acknowledged_by: str | None = None
    acknowledged_by_name: str | None = None
    acknowledged_at: datetime | None = None


class RosterPending(BaseModel):
    """The grid's view of a change waiting for an admin."""

    model_config = DOCUMENT

    change_id: str
    to_status: Status
    to_part: Part | None = None
    reason: str | None = None


class RosterAvailability(BaseModel):
    """A person's month, keyed by ``{squadronId}:{month}:{personId}``."""

    model_config = DOCUMENT

    squadron_id: str
    month: str = Field(..., description="Year and month, as 2026-11")
    person_id: str
    entries: dict[str, RosterEntry] = Field(
        default_factory=dict, description="Keyed by ISO date"
    )
    # Kept beside the answers so the grid and the 409 check need no query.
    pending: dict[str, RosterPending] = Field(
        default_factory=dict, description="Keyed by ISO date"
    )

    # A row per person per month, so the grid is forty reads not four hundred.


class ChangeState(str, Enum):
    """Where a logged change stands."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class RosterChange(BaseModel):
    """One write to the roster, appended to ``roster_changes``."""

    model_config = DOCUMENT

    squadron_id: str
    month: str
    person_id: str
    date: date
    # What the answer was before this change, if there was one.
    from_status: Status | None = None
    from_part: Part | None = None
    to_status: Status
    to_part: Part | None = None
    reason: str | None = None
    # Kept with the request so an approved TBC still has its reminder date
    check_by: date | None = None
    state: ChangeState
    updated_by: str
    updated_by_name: str
    updated_at: datetime
    decided_by: str | None = None
    decided_by_name: str | None = None
    decided_at: datetime | None = None
    decision_comment: str | None = None
