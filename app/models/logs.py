"""Pydantic models for flight logs, unit info and weather."""

from datetime import date
from typing import Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    NaiveDatetime,
    model_validator,
)
from pydantic.alias_generators import to_camel

# Anything we do not recognise is refused so typos never get saved
ROW = ConfigDict(
    alias_generator=to_camel,
    populate_by_name=True,
    extra="forbid",
    str_strip_whitespace=True,
)


class LogUnit(BaseModel):
    """A squadron's details, stored by short name such as ``units/661vgs``."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    name: str
    stars_unit_id: str | None = None
    location: str
    latitude: float
    longitude: float


class Launch(BaseModel):
    """One launch, with the clock times exactly as written on the sheet."""

    model_config = ROW

    aircraft_commander: str = Field(..., min_length=1, max_length=100)
    second_pilot: str | None = Field(None, max_length=100)
    duty: str = Field(..., min_length=1, max_length=20)
    take_off_time: NaiveDatetime
    landing_time: NaiveDatetime
    flight_time: int = Field(..., ge=0, le=240, description="Minutes")
    spc: int = Field(..., ge=0, le=255)
    plf: bool
    p1: bool
    p2: bool
    # Older launches were saved without this so it can be blank
    aerotow: bool | None = None

    @model_validator(mode="after")
    def lands_after_take_off(self) -> Self:
        """Refuse a launch that lands before it takes off.

        Returns:
            The launch, unchanged.

        Raises:
            ValueError: If the landing comes first.
        """
        if self.landing_time < self.take_off_time:
            raise ValueError("Landing is before take-off")
        return self


class LogSheet(BaseModel):
    """One aircraft's day, stored at ``units/{unit}/sheets/{date}:{aircraft}``."""

    model_config = ROW

    date: date
    aircraft: str = Field(..., pattern=r"^[A-Z0-9]{2,10}$")
    # Leaving any of these out keeps what was saved before
    launches: list[Launch] | None = Field(None, min_length=1, max_length=500)
    hours_after: int | None = Field(None, gt=0, le=6_000_000, description="Minutes")
    launches_after: int | None = Field(None, ge=0, le=100_000_000)

    @model_validator(mode="after")
    def has_rows_from_its_own_day(self) -> Self:
        """Refuse an empty sheet or a launch from another day.

        Returns:
            The sheet, unchanged.

        Raises:
            ValueError: If there is nothing to save or a take-off is on another day.
        """
        if self.launches is self.hours_after is self.launches_after is None:
            raise ValueError("The sheet is empty")
        if any(row.take_off_time.date() != self.date for row in self.launches or []):
            raise ValueError("A launch is from another day")
        return self


class LogSheets(BaseModel):
    """Every sheet a unit has saved, oldest first."""

    sheets: list[LogSheet]


class WeatherHour(BaseModel):
    """One hour of weather, named as Open-Meteo names it."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    datetime: AwareDatetime
    temperature_2m: float
    relative_humidity_2m: float
    dew_point_2m: float
    precipitation: float
    surface_pressure: float
    cloud_cover_low: float
    wind_speed_10m: float
    wind_direction_10m: float
    wind_gusts_10m: float


class Weather(BaseModel):
    """Hours of weather, oldest first."""

    hours: list[WeatherHour]
