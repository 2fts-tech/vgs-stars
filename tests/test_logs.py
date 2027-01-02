"""Behavioural tests for flight logs, weather and the blank log sheet."""

# pylint: disable=redefined-outer-name

import os
from datetime import datetime
from io import BytesIO
from zipfile import ZipFile

import pytest
from google.cloud.firestore_v1.async_document import AsyncDocumentReference

from app.config import UNITS_COLLECTION
from app.services import logs
from scripts.copy_logs import build_sheets

pytestmark = pytest.mark.skipif(
    "FIRESTORE_EMULATOR_HOST" not in os.environ,
    reason="needs the Firestore emulator: gcloud emulators firestore start",
)

SHEETS = "/logs/999vgs/sheets"
LAUNCH = {
    "aircraftCommander": "Doe",
    "secondPilot": None,
    "duty": "GIF",
    "takeOffTime": "2026-06-20T04:31:00",
    "landingTime": "2026-06-20T04:37:00",
    "flightTime": 6,
    "spc": 1,
    "plf": False,
    "p1": True,
    "p2": False,
    "aerotow": False,
}
SHEET = {
    "date": "2026-06-20",
    "aircraft": "ZE999",
    "launches": [LAUNCH],
    "hoursAfter": 1200,
    "launchesAfter": 300,
}


@pytest.fixture
def units(seed):
    """Two made-up squadrons."""
    # Nothing remembered from the last test
    logs._sheets.clear()  # pylint: disable=protected-access
    for unit in ("999vgs", "622vgs"):
        seed.collection(UNITS_COLLECTION).document(unit).set(
            {"name": unit, "location": "Nowhere", "latitude": 1.5, "longitude": -2.5}
        )
    return seed


def _hour(moment: str, temperature: float) -> dict:
    """Build one hour of weather.

    Args:
        moment: When it was.
        temperature: How warm it was.

    Returns:
        The hour as the dashboard sends it.
    """
    return {
        "datetime": moment,
        "temperature_2m": temperature,
        "relative_humidity_2m": 90,
        "dew_point_2m": 1,
        "precipitation": 0,
        "surface_pressure": 1009,
        "cloud_cover_low": 0,
        "wind_speed_10m": 2,
        "wind_direction_10m": 164,
        "wind_gusts_10m": 4,
    }


def _workbook(part: str = "xl/workbook.xml") -> bytes:
    """Build the smallest file that passes for a workbook.

    Args:
        part: The one file to put inside.

    Returns:
        The file.
    """
    data = BytesIO()
    with ZipFile(data, "w") as file:
        file.writestr(part, "<workbook/>")
    return data.getvalue()


@pytest.mark.usefixtures("units")
def test_a_sheet_is_saved_then_replaced(client):
    """A second upload replaces the day's launches and shows up straight away."""
    assert client.get(SHEETS).json() == {"sheets": []}
    assert client.put(SHEETS, json=SHEET).status_code == 200
    assert client.get(SHEETS).json() == {"sheets": [SHEET]}

    # The same day again without the aircraft totals keeps the old ones
    again = {**SHEET, "launches": [LAUNCH, {**LAUNCH, "duty": "G/S"}]}
    sent = {key: again[key] for key in ("date", "aircraft", "launches")}
    assert client.put(SHEETS, json=sent).status_code == 200
    assert client.get(SHEETS).json() == {"sheets": [again]}

    # Other squadrons never see it
    assert client.get("/logs/622vgs/sheets").json() == {"sheets": []}


@pytest.mark.usefixtures("units")
@pytest.mark.parametrize(
    "bad",
    [
        {"landingTime": "2026-06-20T04:30:00"},
        {"flightTime": 241},
        {"takeOffTime": "2026-06-20T04:31:00Z"},
        {"takeOffTime": "2026-06-19T04:31:00"},
        {"typo": 1},
    ],
)
def test_one_bad_launch_refuses_the_whole_sheet(client, bad):
    """Nothing from a sheet is saved if any of its rows is wrong."""
    sheet = {**SHEET, "launches": [LAUNCH, {**LAUNCH, **bad}]}
    assert client.put(SHEETS, json=sheet).status_code == 422
    assert client.get(SHEETS).json() == {"sheets": []}


@pytest.mark.usefixtures("units")
def test_a_save_that_only_looks_failed_still_shows(client, monkeypatch):
    """The next read goes back to the database after a save goes wrong."""
    client.put(SHEETS, json=SHEET)
    client.get(SHEETS)
    real_set = AsyncDocumentReference.set

    async def save_then_fail(*args, **kwargs):
        await real_set(*args, **kwargs)
        raise OSError("Lost the reply")

    monkeypatch.setattr(AsyncDocumentReference, "set", save_then_fail)
    newer = {**SHEET, "hoursAfter": 1300}
    with pytest.raises(OSError):
        client.put(SHEETS, json=newer)
    assert client.get(SHEETS).json() == {"sheets": [newer]}


def test_a_bad_record_does_not_hide_the_rest(client, units):
    """A stored sheet we cannot read is left out on its own."""
    client.put(SHEETS, json=SHEET)
    units.document("units/999vgs/sheets/2026-06-21:ZE999").set({"date": "never"})
    assert client.get(SHEETS).json() == {"sheets": [SHEET]}


@pytest.mark.usefixtures("units")
def test_only_registered_squadrons_get_in(client):
    """A squadron missing from the lookup can neither read nor save."""
    unit = client.get("/logs/622vgs").json()
    assert (unit["name"], unit["latitude"]) == ("622vgs", 1.5)

    hours = {"json": {"hours": []}}
    for path, body in (
        ("sheets", {"json": SHEET}),
        ("weather", hours),
        ("template", {"content": _workbook()}),
    ):
        assert client.put(f"/logs/123vgs/{path}", **body).status_code == 404
        assert client.put(f"/logs/622vgs/{path}", **body).status_code == 200
    assert client.get("/logs/123vgs/sheets").status_code == 404


@pytest.mark.usefixtures("units")
def test_weather_keeps_hours_it_was_not_sent(client):
    """Hours go on their UK day and a part day adds to what is there."""
    path = "/logs/622vgs/weather"
    late, next_day = "2026-06-20T22:00:00Z", "2026-06-20T23:00:00Z"
    for hours in ([_hour(late, 9), _hour(next_day, 8)], [_hour(late, 10)]):
        assert client.put(path, json={"hours": hours}).status_code == 200
    client.put(path, json={"hours": [_hour("2026-06-20T21:00:00Z", 11)]})

    def temperatures(start: str, end: str) -> list[float]:
        reply = client.get(path, params={"start": start, "end": end})
        return [hour["temperature_2m"] for hour in reply.json()["hours"]]

    assert temperatures("2026-06-20", "2026-06-20") == [11, 10]
    assert temperatures("2026-06-20", "2026-06-21") == [11, 10, 8]


@pytest.mark.usefixtures("units")
def test_the_template_comes_back_as_it_went_in(client):
    """Only a real workbook of a sensible size is kept."""
    path = "/logs/999vgs/template"
    assert client.get(path).status_code == 404

    good = _workbook()
    assert client.put(path, content=good).status_code == 200
    for bad, code in ((b"hi", 400), (_workbook("x"), 400), (b"x" * 1_000_001, 413)):
        assert client.put(path, content=bad).status_code == code
    assert client.get(path).content == good


def test_old_rows_become_one_sheet_a_day():
    """Blank P1 and P2 become no and the later of two totals is kept."""
    day = datetime(2026, 6, 20)
    row = {
        "Date": day,
        "Aircraft": "ZE999",
        "AircraftCommander": "Doe",
        "SecondPilot": None,
        "Duty": "GIF",
        "TakeOffTime": datetime(2026, 6, 20, 4, 31),
        "LandingTime": datetime(2026, 6, 20, 4, 37),
        "FlightTime": 6,
        "SPC": 1,
        "PLF": False,
        "P1": float("nan"),
    }
    totals = [
        {"Date": day, "Aircraft": "ZE999", "Hours After": hours, "Launches After": 300}
        for hours in (1200, 1100)
    ]
    (sheet,) = build_sheets([row], totals)
    launch = {**LAUNCH, "p1": False, "aerotow": None}
    assert sheet.model_dump(mode="json", by_alias=True) == {
        **SHEET,
        "launches": [launch],
    }
