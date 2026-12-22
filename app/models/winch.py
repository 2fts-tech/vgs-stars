"""Pydantic models for winch documents stored in Firestore."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.models.roster import DOCUMENT


class QualificationStatus(BaseModel):
    """One STARS qualification: its state and when it runs out."""

    model_config = DOCUMENT

    # STARS currencyState (green, amber, red or grey); None if not held.
    state: str | None = None
    expiry: datetime | None = None


class QualificationRecord(BaseModel):
    """A person's winch qualifications as STARS gave them.

    Saved only on a winch's current sign-on.
    """

    model_config = DOCUMENT

    c005: QualificationStatus = Field(default_factory=QualificationStatus)
    e004: QualificationStatus = Field(default_factory=QualificationStatus)
    c003: QualificationStatus = Field(default_factory=QualificationStatus)
    rolling: QualificationStatus = Field(default_factory=QualificationStatus)
    checked_at: datetime


class WinchMeResponse(BaseModel):
    """``GET /winch/me``: the caller's winch qualifications and what they may do."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    qualifications: dict[str, QualificationStatus]
    checked_at: datetime
    allowed_actions: list[str]
