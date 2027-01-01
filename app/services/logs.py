"""Flight logs, unit info, weather and sheet templates in Firestore."""

import asyncio
import logging
import time
from collections import defaultdict
from datetime import UTC, date
from itertools import batched
from zoneinfo import ZoneInfo

from google.cloud.firestore_v1 import FieldFilter
from pydantic import ValidationError

from app.config import (
    LOG_CACHE_SECONDS,
    LOG_SHEETS_COLLECTION,
    LOG_TEMPLATES_COLLECTION,
    LOG_WEATHER_COLLECTION,
    ROSTER_TIMEZONE,
    STARS_UNIT_MAP_COLLECTION,
)
from app.models.logs import LogSheet, LogUnit, WeatherHour
from app.services import database

logger = logging.getLogger(__name__)

# Each unit's sheets and when we read them
_sheets: dict[str, tuple[float, list[LogSheet]]] = {}
# One at a time per unit so a read never keeps rows from before a save
_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def _stream(collection: str, unit: str, start: str = "", end: str = "~"):
    """Read a unit's documents in date order.

    Args:
        collection: Collection name.
        unit: The unit's short name.
        start: First ISO date wanted, or blank for the oldest.
        end: Last ISO date wanted, or "~" for the newest.

    Returns:
        The stream of snapshots.
    """
    col = database.get_collection(collection)
    first, last = col.document(f"{unit}:{start}"), col.document(f"{unit}:{end}")
    return (
        col.where(filter=FieldFilter("__name__", ">=", first))
        .where(filter=FieldFilter("__name__", "<=", last))
        .stream()
    )


async def get_unit(unit: str) -> LogUnit | None:
    """Look up a unit by its short name.

    Args:
        unit: The unit's short name, such as 661vgs.

    Returns:
        The unit's details, or None if we do not know it.
    """
    doc = await database.get_collection(STARS_UNIT_MAP_COLLECTION).document(unit).get()
    return LogUnit.model_validate(doc.to_dict()) if doc.exists else None


async def read_sheets(unit: str) -> list[LogSheet]:
    """Get every sheet a unit has saved, from memory if we can.

    Args:
        unit: The unit's short name.

    Returns:
        The sheets, oldest first.
    """
    async with _locks[unit]:
        read_at, sheets = _sheets.get(unit, (0.0, []))
        if read_at and time.monotonic() - read_at < LOG_CACHE_SECONDS:
            return sheets

        sheets = []
        async for doc in _stream(LOG_SHEETS_COLLECTION, unit):
            try:
                sheets.append(LogSheet.model_validate(doc.to_dict()))
            except ValidationError as exc:
                # One bad sheet should not hide all the good ones
                logger.error(
                    "Sheet %s left out with %d problems", doc.id, exc.error_count()
                )
        _sheets[unit] = (time.monotonic(), sheets)
        return sheets


async def save_sheet(unit: str, sheet: LogSheet) -> None:
    """Save one sheet in a single write, replacing that day's launches.

    Args:
        unit: The unit's short name.
        sheet: The sheet to save.
    """
    ref = database.get_collection(LOG_SHEETS_COLLECTION).document(
        f"{unit}:{sheet.date.isoformat()}:{sheet.aircraft}"
    )
    async with _locks[unit]:
        # Forget the old rows first in case the save only looks like it failed
        _sheets.pop(unit, None)
        await ref.set(
            sheet.model_dump(mode="json", by_alias=True, exclude_none=True), merge=True
        )


async def read_weather(unit: str, start: date, end: date) -> list[WeatherHour]:
    """Get a unit's weather for a run of UK days.

    Args:
        unit: The unit's short name.
        start: First day wanted.
        end: Last day wanted.

    Returns:
        The hours, oldest first.
    """
    return [
        WeatherHour.model_validate(hour)
        async for doc in _stream(
            LOG_WEATHER_COLLECTION, unit, start.isoformat(), end.isoformat()
        )
        for _, hour in sorted((doc.to_dict() or {}).items())
    ]


async def save_weather(unit: str, hours: list[WeatherHour]) -> None:
    """Save hours of weather, one document per UK day.

    Args:
        unit: The unit's short name.
        hours: The hours to add or replace.
    """
    days: defaultdict[str, dict] = defaultdict(dict)
    for hour in hours:
        day = hour.datetime.astimezone(ZoneInfo(ROSTER_TIMEZONE)).date().isoformat()
        key = hour.datetime.astimezone(UTC).isoformat()
        days[day][key] = hour.model_dump(mode="json")

    col = database.get_collection(LOG_WEATHER_COLLECTION)
    # Fifty days at a time because one giant save gets turned away
    for some_days in batched(days.items(), 50):
        batch = database.get_client().batch()
        for day, rows in some_days:
            # Merging keeps any hours we were not sent
            batch.set(col.document(f"{unit}:{day}"), rows, merge=True)
        await batch.commit()


async def read_template(unit: str) -> bytes | None:
    """Get a unit's blank log sheet.

    Args:
        unit: The unit's short name.

    Returns:
        The file, or None if it has never saved one.
    """
    doc = await database.get_collection(LOG_TEMPLATES_COLLECTION).document(unit).get()
    return (doc.to_dict() or {}).get("data")


async def save_template(unit: str, data: bytes) -> None:
    """Replace a unit's blank log sheet.

    Args:
        unit: The unit's short name.
        data: The file.
    """
    ref = database.get_collection(LOG_TEMPLATES_COLLECTION).document(unit)
    await ref.set({"data": data})
