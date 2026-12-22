"""Pydantic models for who an EAGLE caller is."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app.models.roster import DOCUMENT
from app.models.unit import Unit


class Principal(BaseModel):
    """The STARS person behind a Clerk token, as they stand now."""

    person_id: str
    name: str
    # Their squadron, the unit whose people sync holds them
    home_unit_id: str
    # The admin role on roster_people for that squadron
    is_admin: bool = False


class IdentityLink(BaseModel):
    """The ``identity_links/clerk:{sub}`` document: which person a Clerk user is."""

    model_config = DOCUMENT

    person_id: str
    unit_id: str
    linked_at: datetime
    # "email" when matched by verified email, or the personId of the admin
    linked_by: str


class LinkRequest(BaseModel):
    """A unit admin's request to link a Clerk account to one of their people."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    # Clerk user ids are user_ and base62
    clerk_sub: str = Field(pattern=r"^user_[A-Za-z0-9]{1,64}$")
    # STARS person ids have no published format; person_key quotes them
    person_id: str = Field(min_length=1, max_length=128)


class MeResponse(BaseModel):
    """``GET /me``: who the caller is and their home unit."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    person_id: str
    name: str
    is_admin: bool
    # The home unit; None if it isn't registered for the winch
    unit: Unit | None
