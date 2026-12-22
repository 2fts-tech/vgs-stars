"""Tests for reading winch qualifications live from STARS."""

# Fixtures shadow their own names by design in pytest.
# pylint: disable=redefined-outer-name

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

import pytest
import requests
from fastapi import HTTPException

from app.models.stars import Auth, Currency
from app.services import stars_client
from app.winch import qualifications

CHECKED = datetime(2026, 12, 20, 12, tzinfo=UTC)


def auth(map_name: str, state: str, expiry: date | None = None) -> Auth:
    """An engineering auth as STARS returns it."""
    return Auth.model_validate(
        {
            "id": 1,
            "mapId": 100,
            "mapName": map_name,
            "state": "Authorised",
            "currencyState": state,
            "mapLevel": "1",
            "resourceId": "R:1",
            "resourceName": "J Doe",
            "orgUnitId": 999,
            "orgUnit": "999 VGS",
            "expiry": expiry,
        }
    )


def rolling(state: str, expiry: date | None = None, currency_id: int = 23271):
    """A currency as STARS returns it, Skylaunch Winching unless told otherwise."""
    return Currency(
        id=currency_id, name="Skylaunch Winching", state=state, expiry=expiry
    )


def midnight(day: date) -> datetime:
    """How an expiry day is stored."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def test_auths_matched_by_code():
    """C005, E004 and C003 come from the first word of mapName; others are ignored."""
    record = qualifications.to_record(
        [
            auth("C005 Winch Operator", "green", date(2027, 6, 1)),
            auth("E004 Winch Instructor", "amber", date(2027, 1, 10)),
            auth("C003 Winch Examiner", "red", date(2026, 11, 1)),
            auth("AM001 Something Else", "green", date(2027, 6, 1)),
        ],
        [],
        CHECKED,
    )

    assert record.c005.state == "green"
    assert record.c005.expiry == midnight(date(2027, 6, 1))
    assert record.e004.state == "amber"
    assert record.c003.state == "red"
    assert record.rolling.state is None
    assert record.checked_at == CHECKED
    assert set(record.model_dump(by_alias=True)) == {
        "c005",
        "e004",
        "c003",
        "rolling",
        "checkedAt",
    }


def test_rolling_from_currency_23271():
    """Rolling currency is Skylaunch Winching; other currencies are ignored."""
    record = qualifications.to_record(
        [],
        [
            rolling("amber", date(2026, 1, 1), currency_id=20417),
            rolling("green", date(2027, 1, 31)),
        ],
        CHECKED,
    )

    assert record.rolling.state == "green"
    assert record.rolling.expiry == midnight(date(2027, 1, 31))


def test_none_and_nil_mean_not_held():
    """STARS's ways of saying "not held" all store as no state."""
    for state in ("none", "nil", "None", ""):
        record = qualifications.to_record(
            [auth("C005 Winch Operator", state)], [rolling(state)], CHECKED
        )
        assert record.c005.state is None, state
        assert record.rolling.state is None, state

    record = qualifications.to_record([], [], CHECKED)
    assert record.e004.state is None
    assert record.e004.expiry is None


def test_grey_stays_grey():
    """Grey is kept, lower case, so the rules can refuse it."""
    record = qualifications.to_record(
        [auth("C005 Winch Operator", "Grey", date(2027, 6, 1))], [], CHECKED
    )

    assert record.c005.state == "grey"


def test_duplicate_code_best_state_wins():
    """Held twice, the better state wins, then the later expiry."""
    record = qualifications.to_record(
        [
            auth("C005 Winch Operator", "red", date(2027, 9, 1)),
            auth("C005 Winch Operator", "green", date(2027, 3, 1)),
            auth("E004 Winch Instructor", "green", date(2027, 3, 1)),
            auth("E004 Winch Instructor", "green", date(2027, 8, 1)),
        ],
        [],
        CHECKED,
    )

    assert record.c005.state == "green"
    assert record.c005.expiry == midnight(date(2027, 3, 1))
    assert record.e004.expiry == midnight(date(2027, 8, 1))


def test_fetch_calls_stars_with_timeout(mocker):
    """Both STARS reads get the time limit, and rolling asks for 23271 only."""
    auths = mocker.patch.object(
        stars_client,
        "get_eng_auths_for_user",
        return_value=[auth("C005 Winch Operator", "green", date(2027, 6, 1))],
    )
    currencies = mocker.patch.object(
        stars_client,
        "get_currencies",
        return_value={"R:1": [rolling("green", date(2027, 6, 1))]},
    )

    record = qualifications.fetch("R:1", timeout=2)

    auths.assert_called_once_with(
        "R:1", timeout=2, skip_unreadable=True, failure_level=logging.WARNING
    )
    currencies.assert_called_once_with(
        [23271],
        ["R:1"],
        timeout=2,
        skip_unreadable=False,
        failure_level=logging.WARNING,
    )
    assert record.c005.state == "green"
    assert record.rolling.state == "green"
    assert record.checked_at.tzinfo is not None


@pytest.fixture
def stars_green(mocker):
    """STARS answering with C005 and rolling green."""
    mocker.patch.object(
        stars_client,
        "get_eng_auths_for_user",
        return_value=[auth("C005 Winch Operator", "green", date(2027, 6, 1))],
    )
    return mocker.patch.object(
        stars_client,
        "get_currencies",
        return_value={"R:1": [rolling("green", date(2027, 6, 1))]},
    )


def stars_http(mocker, auths_body, currencies_body=None):
    """Answer STARS's auths and currencies URLs with raw JSON bodies.

    A body that is an exception is raised by ``response.json()`` instead.
    """

    def get(url, **_kwargs):
        body = auths_body if "/eng/personnel/" in url else currencies_body
        response = mocker.Mock()
        if isinstance(body, Exception):
            response.json.side_effect = body
        else:
            response.json.return_value = body or {"data": []}
        return response

    return mocker.patch.object(stars_client.requests, "get", side_effect=get)


def raw_auth(map_name: str, state, expiry="2027-06-01") -> dict:
    """An engineering auth exactly as STARS sends it."""
    return {
        "id": 1,
        "mapId": 100,
        "mapName": map_name,
        "state": "Authorised",
        "currencyState": state,
        "mapLevel": "1",
        "resourceId": "R:1",
        "resourceName": "J Doe",
        "orgUnitId": 999,
        "orgUnit": "999 VGS",
        "expiry": expiry,
    }


def test_fetch_skips_unreadable_auth(mocker):
    """One auth STARS sends without a state doesn't cost the person the rest."""
    stars_http(
        mocker,
        {
            "data": [
                raw_auth("AM001 Something Else", None),
                raw_auth("C005 Winch Operator", "green", expiry=None),
                raw_auth("E004 Winch Instructor", "amber"),
            ]
        },
    )

    record = qualifications.fetch("R:1", timeout=2)

    assert record.c005.state == "green"
    assert record.c005.expiry is None
    assert record.e004.state == "amber"


def test_fetch_unreadable_answer_is_stars_error(mocker):
    """A body that isn't JSON counts as STARS being down."""
    stars_http(mocker, stars_client.requests.JSONDecodeError("bad", "<html>", 0))

    with pytest.raises(stars_client.StarsAPIError):
        qualifications.fetch("R:1", timeout=2)


def assert_stars_unavailable(excinfo):
    """The refusal is a 503 EAGLE can recognise."""
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["code"] == "stars_unavailable"


@pytest.mark.asyncio
@pytest.mark.usefixtures("stars_green")
async def test_check_now_reads_stars():
    """A live check returns what STARS says, stamped now."""
    record = await qualifications.check_now("R:1")

    assert record.c005.state == "green"
    assert record.rolling.state == "green"
    assert datetime.now(UTC) - record.checked_at < timedelta(seconds=5)


@pytest.mark.asyncio
@pytest.mark.usefixtures("stars_green")
async def test_check_now_with_stars_down(mocker):
    """STARS failing is a 503, never an empty record."""
    mocker.patch.object(
        stars_client,
        "get_eng_auths_for_user",
        side_effect=stars_client.StarsAPIError("down"),
    )

    with pytest.raises(HTTPException) as excinfo:
        await qualifications.check_now("R:1")
    assert_stars_unavailable(excinfo)


@pytest.mark.asyncio
@pytest.mark.usefixtures("stars_green")
async def test_check_now_gives_up_at_the_budget(mocker, monkeypatch):
    """STARS hanging is a 503 at the budget."""
    monkeypatch.setattr(qualifications, "STARS_BUDGET", 0.1)
    mocker.patch.object(
        stars_client,
        "get_eng_auths_for_user",
        side_effect=lambda *_a, **_k: time.sleep(1) or [],
    )

    started = time.monotonic()
    with pytest.raises(HTTPException) as excinfo:
        await qualifications.check_now("R:1")
    assert time.monotonic() - started < 0.8
    assert_stars_unavailable(excinfo)


@pytest.mark.asyncio
@pytest.mark.usefixtures("stars_green")
async def test_check_now_does_not_wait_on_the_shared_thread_pool(monkeypatch):
    """Busy shared threads (Clerk key checks use them) don't hold up STARS."""
    monkeypatch.setattr(qualifications, "STARS_BUDGET", 0.5)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    pending = asyncio.ensure_future(asyncio.to_thread(time.sleep, 1))
    await asyncio.sleep(0.05)

    record = await qualifications.check_now("R:1")

    assert record.c005.state == "green"
    await pending


def stars_error(failure: int | Exception) -> stars_client.StarsAPIError:
    """What stars_client raises for an HTTP status or a failed connection."""
    if isinstance(failure, Exception):
        cause = failure
    else:
        response = requests.Response()
        response.status_code = failure
        cause = requests.HTTPError(response=response)
    error = stars_client.StarsAPIError("failed")
    error.__cause__ = cause
    return error


@pytest.fixture
def no_waiting(monkeypatch):
    """Retry at once."""
    monkeypatch.setattr(qualifications, "RETRY_WAITS", (0, 0))


@pytest.mark.usefixtures("stars_green", "no_waiting")
@pytest.mark.parametrize(
    "failure",
    [
        requests.ConnectionError("refused"),
        requests.exceptions.ChunkedEncodingError("dropped mid-reply"),
        429,
        500,
        503,
    ],
)
def test_fetch_retries_a_temporary_failure(mocker, failure):
    """A blip is tried again, and the answer is used."""
    auths = mocker.patch.object(
        stars_client,
        "get_eng_auths_for_user",
        side_effect=[
            stars_error(failure),
            stars_error(failure),
            [auth("C005 Winch Operator", "green", date(2027, 6, 1))],
        ],
    )

    assert qualifications.fetch("R:1", timeout=2).c005.state == "green"
    assert auths.call_count == 3


@pytest.mark.usefixtures("stars_green", "no_waiting")
@pytest.mark.parametrize("status, calls", [(503, 3), (400, 1), (401, 1), (404, 1)])
def test_fetch_gives_up(mocker, status, calls):
    """Two retries at most, and none when asking again can't help."""
    auths = mocker.patch.object(
        stars_client, "get_eng_auths_for_user", side_effect=stars_error(status)
    )

    with pytest.raises(stars_client.StarsAPIError):
        qualifications.fetch("R:1", timeout=2)
    assert auths.call_count == calls


@pytest.mark.usefixtures("stars_green")
def test_fetch_retries_only_in_the_time_left(mocker, monkeypatch):
    """A retry gets what is left of the budget; none starts without any."""
    monkeypatch.setattr(qualifications, "RETRY_WAITS", (0.1, 5))
    auths = mocker.patch.object(
        stars_client, "get_eng_auths_for_user", side_effect=stars_error(503)
    )

    started = time.monotonic()
    with pytest.raises(stars_client.StarsAPIError):
        qualifications.fetch("R:1", timeout=1)

    assert time.monotonic() - started < 1
    assert auths.call_count == 2
    assert auths.call_args_list[1].kwargs["timeout"] < 1


def failing_response(status: int) -> requests.Response:
    """A STARS answer with an error status."""
    response = requests.Response()
    response.status_code = status
    return response


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_waiting")
@pytest.mark.parametrize("failures, errors", [(1, 0), (3, 1)])
async def test_only_the_final_failure_is_an_error(mocker, caplog, failures, errors):
    """Error lines send the alert email, so a blip a retry fixes only warns."""
    good = mocker.Mock(**{"json.return_value": {"data": []}})
    mocker.patch.object(stars_client, "get_currencies", return_value={})
    mocker.patch.object(
        stars_client.requests,
        "get",
        side_effect=[failing_response(503)] * failures + [good],
    )

    if errors:
        with pytest.raises(HTTPException):
            await qualifications.check_now("R:1")
    else:
        await qualifications.check_now("R:1")

    levels = [record.levelname for record in caplog.records]
    assert levels.count("WARNING") == failures
    assert levels.count("ERROR") == errors


@pytest.mark.parametrize(
    "extra, level", [({}, "ERROR"), ({"failure_level": logging.WARNING}, "WARNING")]
)
def test_currency_failure_level(mocker, caplog, extra, level):
    """The roster's STARS failures are still errors; the winch's only warn."""
    mocker.patch.object(
        stars_client.requests, "get", return_value=failing_response(503)
    )

    with pytest.raises(stars_client.StarsAPIError):
        stars_client.get_currencies([23271], ["R:1"], **extra)
    assert [record.levelname for record in caplog.records] == [level]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auths, currencies",
    [
        ({"data": None}, None),
        ([1], None),
        ({"data": []}, [1]),
        (
            {"data": []},
            {"data": [{"id": "R:1", "currencies": [{"id": 23271, "state": "green"}]}]},
        ),
    ],
    ids=["null auths", "auths not an object", "currencies not an object", "no name"],
)
async def test_check_now_refuses_an_odd_answer(mocker, auths, currencies):
    """An answer that can't be read is an outage, never "you hold nothing"."""
    stars_http(mocker, auths, currencies)

    with pytest.raises(HTTPException) as excinfo:
        await qualifications.check_now("R:1")
    assert_stars_unavailable(excinfo)
