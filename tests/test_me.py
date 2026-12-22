"""Tests for GET /me and GET /winch/me."""

# Fixtures shadow their own names by design in pytest.
# pylint: disable=redefined-outer-name

import os
from datetime import date, timedelta

import pytest
from google.cloud import firestore

from app.config import UNITS_COLLECTION
from app.main import app
from app.models.identity import Principal
from app.models.stars import Auth, Currency
from app.security import require_principal
from app.services import stars_client
from tests.conftest import _wipe  # pylint: disable=protected-access

needs_emulator = pytest.mark.skipif(
    "FIRESTORE_EMULATOR_HOST" not in os.environ,
    reason="needs the Firestore emulator: gcloud emulators firestore start",
)

PRINCIPAL = Principal(person_id="R:1", name="J Doe", home_unit_id="999")


@pytest.fixture
def signed_in():
    """Sign in as R:1."""
    app.dependency_overrides[require_principal] = lambda: PRINCIPAL
    yield
    app.dependency_overrides.pop(require_principal, None)


@pytest.fixture
def store(signed_in):  # pylint: disable=unused-argument
    """Reset the emulator and register 999 for the winch."""
    _wipe()
    client = firestore.Client()
    client.collection(UNITS_COLLECTION).document("999").set(
        {"name": "999 VGS", "modules": ["winch"]}
    )
    return client


def stars_auth(state: str, days_left: int = 90) -> Auth:
    """R:1's C005 as STARS returns it."""
    return Auth.model_validate(
        {
            "id": 1,
            "mapId": 100,
            "mapName": "C005 Winch Operator",
            "state": "Authorised",
            "currencyState": state,
            "mapLevel": "1",
            "resourceId": "R:1",
            "resourceName": "J Doe",
            "orgUnitId": 999,
            "orgUnit": "999 VGS",
            "expiry": date.today() + timedelta(days=days_left),
        }
    )


@pytest.fixture
def stars(mocker):
    """STARS answering C005 and rolling green, unless a test changes it."""
    auths = mocker.patch.object(
        stars_client, "get_eng_auths_for_user", return_value=[stars_auth("green")]
    )
    mocker.patch.object(
        stars_client,
        "get_currencies",
        return_value={
            "R:1": [
                Currency(
                    id=23271,
                    name="Skylaunch Winching",
                    state="green",
                    expiry=date.today() + timedelta(days=90),
                )
            ]
        },
    )
    return auths


def stars_down(stars):
    """Make STARS fail."""
    stars.side_effect = stars_client.StarsAPIError("down")


@needs_emulator
@pytest.mark.usefixtures("store")
def test_me_is_the_person_and_unit_only(client, stars):
    """GET /me is who you are and your unit; it never reads STARS."""
    response = client.get("/me")

    assert response.status_code == 200
    stars.assert_not_called()
    assert response.json() == {
        "personId": "R:1",
        "name": "J Doe",
        "isAdmin": False,
        "unit": {"unitId": "999", "name": "999 VGS", "modules": ["winch"]},
    }


@needs_emulator
@pytest.mark.usefixtures("stars")
def test_me_unit_is_any_registered_unit(client, store):
    """A unit without the winch is still returned; an unregistered one is null."""
    store.collection(UNITS_COLLECTION).document("999").set(
        {"name": "999 VGS", "modules": []}
    )
    assert client.get("/me").json()["unit"] == {
        "unitId": "999",
        "name": "999 VGS",
        "modules": [],
    }

    store.collection(UNITS_COLLECTION).document("999").delete()
    assert client.get("/me").json()["unit"] is None


def test_me_needs_sign_in(client):
    """Without a Clerk token, every /me route is refused."""
    for response in (
        client.get("/me"),
        client.get("/winch/me"),
    ):
        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "invalid_token"


@needs_emulator
@pytest.mark.usefixtures("store")
def test_me_works_with_stars_down(client, stars):
    """The app can always say who you are."""
    stars_down(stars)

    assert client.get("/me").status_code == 200


@pytest.mark.usefixtures("signed_in", "stars")
def test_winch_me_reads_stars(client):
    """Your qualifications and what they allow, read now."""
    response = client.get("/winch/me")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"qualifications", "checkedAt", "allowedActions"}
    assert set(body["qualifications"]) == {"c005", "e004", "c003", "rolling"}
    assert body["qualifications"]["c005"]["state"] == "green"
    assert body["qualifications"]["e004"]["state"] is None
    assert body["allowedActions"] == [
        "cable_check",
        "daily_inspection",
        "finish",
        "launch",
        "repair",
        "sign_on",
    ]


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize(
    "state, days_left, shown, may_inspect",
    [
        ("green", 20, "amber", True),
        ("green", -1, "red", False),
        ("grey", 90, "grey", False),
    ],
)
def test_winch_me_effective_states(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    client, stars, state, days_left, shown, may_inspect
):
    """The state shown allows for expiry, and only green or amber counts."""
    stars.return_value = [stars_auth(state, days_left)]

    body = client.get("/winch/me").json()

    assert body["qualifications"]["c005"]["state"] == shown
    assert ("daily_inspection" in body["allowedActions"]) is may_inspect


@pytest.mark.usefixtures("signed_in")
def test_winch_me_holding_nothing(client, stars):
    """Holding nothing is an answer, not an outage."""
    stars.return_value = []
    stars_client.get_currencies.return_value = {}

    response = client.get("/winch/me")

    assert response.status_code == 200
    body = response.json()
    assert all(q["state"] is None for q in body["qualifications"].values())
    assert body["allowedActions"] == []


@pytest.mark.usefixtures("signed_in")
def test_winch_me_with_stars_down(client, stars):
    """No STARS, no answer: there is nothing to fall back on."""
    stars_down(stars)

    response = client.get("/winch/me")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "stars_unavailable"


@needs_emulator
@pytest.mark.usefixtures("stars")
def test_nothing_is_stored(client, store):
    """Looking yourself up leaves no STARS data behind."""
    assert client.get("/me").status_code == 200
    assert client.get("/winch/me").status_code == 200

    assert {c.id for c in store.collections()} == {UNITS_COLLECTION}
