"""Copy every squadron's flight logs from Mongo to Firestore, then check them.

Saves nothing unless you add --save. Safe to run again until the dashboard switches
over in #189. After that it would put old launches over new ones, so delete it::

    poetry run pip install pymongo
    poetry run dotenv run -- python -m scripts.copy_logs
"""

import argparse
import asyncio
from collections import defaultdict
from datetime import UTC, date
from getpass import getpass
from typing import Any

from app.config import UNITS_COLLECTION
from app.models.logs import LogSheet, LogUnit, WeatherHour
from app.services import database, logs

UNITS = ("622vgs", "626vgs", "661vgs", "cgs")
# 661 is the only STARS number we know so far
STARS_NUMBERS = {"661vgs": "206749"}


def build_sheets(launches: list[dict], totals: list[dict]) -> list[LogSheet]:
    """Gather a squadron's launches and aircraft totals into one sheet a day.

    Args:
        launches: Rows from Mongo's log_sheets.
        totals: Rows from Mongo's aircraft.

    Returns:
        One checked sheet per aircraft per day, oldest first.
    """
    days: defaultdict[tuple[str, str], dict[str, Any]] = defaultdict(dict)
    for row in sorted(launches, key=lambda row: row["TakeOffTime"]):
        day = days[row["Date"].date().isoformat(), row["Aircraft"]]
        day.setdefault("launches", []).append(
            {
                "aircraft_commander": row["AircraftCommander"],
                "second_pilot": row["SecondPilot"],
                "duty": row["Duty"],
                "take_off_time": row["TakeOffTime"],
                "landing_time": row["LandingTime"],
                "flight_time": row["FlightTime"],
                "spc": row["SPC"],
                "plf": row["PLF"],
                # Blank means no
                "p1": row.get("P1") is True,
                "p2": row.get("P2") is True,
                "aerotow": row.get("Aerotow"),
            }
        )
    # Highest hours go last so the end of the day wins when one is there twice
    for row in sorted(totals, key=lambda row: row["Hours After"]):
        days[row["Date"].date().isoformat(), row["Aircraft"]].update(
            hours_after=row["Hours After"], launches_after=row["Launches After"]
        )
    return [
        LogSheet.model_validate({"date": day, "aircraft": aircraft, **rest})
        for (day, aircraft), rest in sorted(days.items())
    ]


async def copy_unit(unit: str, source: Any, save: bool) -> None:
    """Check one squadron, then copy it and compare if asked to save.

    Args:
        unit: The squadron's short name.
        source: Its Mongo database.
        save: False for a dry run.

    Raises:
        SystemExit: If Firestore does not match Mongo afterwards.
    """
    # The rows are all checked before anything is saved
    info = LogUnit(**source.info.find_one(), stars_unit_id=STARS_NUMBERS.get(unit))
    sheets = build_sheets(list(source.log_sheets.find()), list(source.aircraft.find()))
    hours = [
        WeatherHour(**{**row, "datetime": row["datetime"].replace(tzinfo=UTC)})
        for row in source.weather.find({}, {"_id": 0}).sort("datetime")
    ]
    template = source.template.find_one({"name": "2965D"})
    launches = sum(len(sheet.launches or []) for sheet in sheets)
    print(f"{unit}: {len(sheets)} sheets, {launches} launches, {len(hours)} hours")
    if not save:
        return

    await database.get_collection(UNITS_COLLECTION).document(unit).set(
        info.model_dump(by_alias=True, exclude_none=True), merge=True
    )
    for sheet in sheets:
        await logs.save_sheet(unit, sheet)
    await logs.save_weather(unit, hours)
    if template:
        await logs.save_template(unit, bytes(template["data"]))

    saved = await logs.read_sheets(unit)
    weather = await logs.read_weather(unit, date.min, date.max)
    blank = await logs.read_template(unit)
    if (saved, weather, blank) != (sheets, hours, template and bytes(template["data"])):
        raise SystemExit(f"{unit} does not match Mongo")
    print(f"{unit}: saved and matches Mongo")


async def main() -> None:
    """Check or copy each squadron in turn."""
    # Only needed on the day so it is not one of our packages
    from pymongo import MongoClient  # pylint: disable=E0401,C0415  # pyright: ignore

    parser = argparse.ArgumentParser()
    parser.add_argument("--save", action="store_true", help="save to Firestore")
    save = parser.parse_args().save
    print("Saving to" if save else "Dry run for", database.get_client().project)
    # Typed in so the password is never saved anywhere
    with MongoClient(getpass("Mongo address: ")) as mongo:
        for unit in UNITS:
            await copy_unit(unit, mongo[unit], save)


if __name__ == "__main__":
    asyncio.run(main())
