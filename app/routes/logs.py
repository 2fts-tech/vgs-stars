"""Flight log endpoints: raw rows for the dashboard, which does its own sums."""

import logging
from datetime import date
from io import BytesIO
from typing import Annotated
from zipfile import BadZipFile, ZipFile

from fastapi import (
    APIRouter,
    Body,
    Depends,
    HTTPException,
    Path,
    Request,
    Response,
    status,
)

from app.config import LOG_TEMPLATE_MAX_BYTES
from app.models.logs import LogSheet, LogSheets, LogUnit, Weather, WeatherHour
from app.services import logs

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/logs/{unit}", tags=["logs"])

UnitName = Annotated[str, Path(pattern=r"^[a-z0-9]{3,10}$")]


async def known_unit(unit: UnitName) -> LogUnit:
    """Look up the unit in the address.

    Args:
        unit: The unit's short name.

    Returns:
        The unit's details.

    Raises:
        HTTPException: 404 if we do not know it.
    """
    found = await logs.get_unit(unit)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown unit {unit}")
    return found


KNOWN = [Depends(known_unit)]


@router.get("", response_model=LogUnit)
async def read_unit(unit: Annotated[LogUnit, Depends(known_unit)]) -> LogUnit:
    """Get a unit's name, STARS number and where it flies.

    Args:
        unit: The unit's details.

    Returns:
        The same details.
    """
    return unit


@router.get("/sheets", response_model=LogSheets, dependencies=KNOWN)
async def read_sheets(unit: UnitName) -> LogSheets:
    """Get every launch and aircraft total a unit has saved.

    Args:
        unit: The unit's short name.

    Returns:
        One sheet per aircraft per day.
    """
    return LogSheets(sheets=await logs.read_sheets(unit))


@router.put("/sheets", dependencies=KNOWN)
async def save_sheet(unit: UnitName, sheet: LogSheet) -> dict:
    """Save one aircraft's whole day, all of it or none of it.

    A day's launches are replaced, so send them all at once. Totals left out are kept.

    Args:
        unit: The unit's short name.
        sheet: One aircraft's day.

    Returns:
        An empty acknowledgement.
    """
    await logs.save_sheet(unit, sheet)
    logger.info(
        "Sheet saved for %s %s %s with %d launches",
        unit,
        sheet.date,
        sheet.aircraft,
        len(sheet.launches or []),
    )
    return {}


@router.get("/weather", response_model=Weather, dependencies=KNOWN)
async def read_weather(unit: UnitName, start: date, end: date) -> Weather:
    """Get a unit's weather between two days, both included.

    Args:
        unit: The unit's short name.
        start: First day wanted.
        end: Last day wanted.

    Returns:
        The hours we have.
    """
    return Weather(hours=await logs.read_weather(unit, start, end))


@router.put("/weather", dependencies=KNOWN)
async def save_weather(
    unit: UnitName,
    hours: Annotated[list[WeatherHour], Body(embed=True, max_length=20_000)],
) -> dict:
    """Add or replace hours of weather for any unit.

    Args:
        unit: The unit's short name.
        hours: The hours to save.

    Returns:
        An empty acknowledgement.
    """
    await logs.save_weather(unit, hours)
    return {}


@router.get("/template", dependencies=KNOWN)
async def read_template(unit: UnitName) -> Response:
    """Get a unit's blank log sheet.

    Args:
        unit: The unit's short name.

    Returns:
        The file.

    Raises:
        HTTPException: 404 if it has never saved one.
    """
    data = await logs.read_template(unit)
    if data is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No template saved yet")
    return Response(data, media_type="application/octet-stream")


@router.put("/template", dependencies=KNOWN)
async def save_template(unit: UnitName, request: Request) -> dict:
    """Replace a unit's blank log sheet with the file in the body.

    Args:
        unit: The unit's short name.
        request: The request carrying the file.

    Returns:
        An empty acknowledgement.

    Raises:
        HTTPException: 413 if it is too big, or 400 if it is not a workbook.
    """
    data = await request.body()
    if len(data) > LOG_TEMPLATE_MAX_BYTES:
        raise HTTPException(413, "The template must be under 1 MB")
    try:
        # Only reads the list of contents and never unpacks anything
        with ZipFile(BytesIO(data)) as workbook:
            workbook.getinfo("xl/workbook.xml")
    except (BadZipFile, KeyError, NotImplementedError, ValueError) as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "The template is not an Excel file"
        ) from exc

    await logs.save_template(unit, data)
    logger.info("Template saved for %s", unit)
    return {}
