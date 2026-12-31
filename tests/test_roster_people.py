"""Tests for reading the squadron from STARS and caching it in Firestore."""

# Fixtures shadow their own names by design in pytest.
# pylint: disable=redefined-outer-name

import os
from datetime import UTC, datetime, timedelta

import pytest
import requests

from app.config import ROSTER_PEOPLE_COLLECTION, STARS_ORG_UNIT_ID
from app.models.roster import Role
from app.models.stars import Person, User
from app.services import stars_client
from tests.conftest import ADMIN_EMAIL, JOBS, deactivate

needs_emulator = pytest.mark.skipif(
    "FIRESTORE_EMULATOR_HOST" not in os.environ,
    reason="needs the Firestore emulator: gcloud emulators firestore start",
)


def _record(person_id: str, name: str, **extra) -> dict:
    """Build a STARS person payload with every field STARS usually sends.

    Args:
        person_id: STARS person identifier.
        name: Their name.
        **extra: Fields to add or override, such as endDate.

    Returns:
        The payload as STARS would return it.
    """
    return {
        "id": person_id,
        "name": name,
        "userId": f"u-{person_id}",
        "resourceTypeId": "rt-1",
        "resourceType": "Person",
        "orgUnitId": 661,
        "orgUnit": "661 VGS",
        **extra,
    }


@pytest.fixture
def stars(mocker):
    """Answer both STARS calls in get_people_for_unit from a canned payload."""

    def _install(records: list[dict]):
        """Return the ids listing first, then the detail for those ids."""
        listing = mocker.Mock()
        listing.json.return_value = {"data": [{"id": r["id"]} for r in records]}
        detail = mocker.Mock()
        detail.json.return_value = {"data": records}
        return mocker.patch.object(requests, "get", side_effect=[listing, detail])

    return _install


def test_unusable_record_is_skipped_not_fatal(stars):
    """One person with no STARS account must not cost the whole squadron."""
    stars([_record("p-1", "J Doe"), {"id": "p-2", "name": "No Account"}])

    people, unreadable = stars_client.get_people_for_unit(STARS_ORG_UNIT_ID)

    assert [person.id for person in people] == ["p-1"]
    assert unreadable == {"p-2"}


def test_ended_posting_is_not_on_the_unit(stars):
    """Someone STARS still lists but who has left is filtered out."""
    gone = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    still_here = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    stars(
        [
            _record("p-1", "J Doe"),
            _record("p-2", "A Leaver", endDate=gone),
            _record("p-3", "F Uture", endDate=still_here),
        ]
    )

    people, _ = stars_client.get_people_for_unit(STARS_ORG_UNIT_ID)

    assert [person.id for person in people] == ["p-1", "p-3"]


def test_malformed_response_is_a_stars_error(mocker):
    """A 200 carrying junk must surface like every other STARS failure."""
    response = mocker.Mock()
    response.json.side_effect = ValueError("not json")
    mocker.patch.object(requests, "get", return_value=response)

    with pytest.raises(stars_client.StarsAPIError):
        stars_client.get_people_for_unit(STARS_ORG_UNIT_ID)


def _stars_lists(mocker, *person_ids: str) -> None:
    """Have STARS list exactly these people, each with an account and email.

    Args:
        mocker: The pytest-mock fixture.
        *person_ids: Who STARS says is on the unit.
    """
    mocker.patch.object(
        stars_client,
        "get_people_for_unit",
        return_value=([Person(**_record(pid, pid)) for pid in person_ids], set()),
    )
    mocker.patch.object(
        stars_client,
        "get_users",
        return_value=[
            User(
                id=f"u-{pid}",
                name=pid,
                email=f"{pid}@example.com",
                status="active",
                baseStatus="active",
            )
            for pid in person_ids
        ],
    )
    mocker.patch.object(stars_client, "get_currency_states", return_value={})


@needs_emulator
def test_sync_marks_leavers_inactive_and_keeps_roles(client, seed, mocker):
    """A rerun keeps whoever left as inactive, without disturbing the admins."""
    _stars_lists(mocker, "p-1043")

    client.post("/roster/tasks/sync-people", headers=JOBS)

    people = seed.collection(ROSTER_PEOPLE_COLLECTION)
    # p-2210 was seeded by the fixture and STARS no longer lists them.
    leaver = people.document(f"{STARS_ORG_UNIT_ID}:p-2210").get().to_dict()
    assert leaver["isActive"] is False
    kept = people.document(f"{STARS_ORG_UNIT_ID}:p-1043").get().to_dict()
    assert kept["isActive"] is True
    assert kept["role"] == Role.ADMIN.value


@needs_emulator
def test_a_leaver_loses_their_email_but_keeps_their_role(client, seed, mocker):
    """Inactive stops sign-in; the role stays so a STARS blip never demotes."""
    _stars_lists(mocker, "p-2210")

    client.post("/roster/tasks/sync-people", headers=JOBS)

    leaver = seed.collection(ROSTER_PEOPLE_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:p-1043"
    )
    record = leaver.get().to_dict()
    assert record["isActive"] is False
    assert record["role"] == Role.ADMIN.value
    assert "email" not in record


@needs_emulator
def test_sync_brings_back_someone_who_rejoins(client, seed, mocker):
    """Back on the unit in STARS means back on the roster."""
    deactivate(seed, "p-2210")
    _stars_lists(mocker, "p-1043", "p-2210")

    client.post("/roster/tasks/sync-people", headers=JOBS)

    member = seed.collection(ROSTER_PEOPLE_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:p-2210"
    )
    assert member.get().to_dict()["isActive"] is True


@needs_emulator
def test_sync_refuses_to_wipe_on_an_empty_stars_answer(client, seed, mocker):
    """A bad STARS response must not delete the squadron and its admins."""
    mocker.patch.object(stars_client, "get_people_for_unit", return_value=([], set()))

    response = client.post("/roster/tasks/sync-people", headers=JOBS)

    assert response.json() == {"synced": 0, "deactivated": 0}
    people = seed.collection(ROSTER_PEOPLE_COLLECTION)
    admin = people.document(f"{STARS_ORG_UNIT_ID}:p-1043").get().to_dict()
    assert admin["role"] == Role.ADMIN.value
    assert admin["email"] == ADMIN_EMAIL
    assert admin.get("isActive", True) is True


@needs_emulator
def test_a_bad_stars_record_never_costs_anyone_access(client, seed, mocker):
    """An unreadable person stays active, and a missing email keeps the stored one."""
    mocker.patch.object(
        stars_client,
        "get_people_for_unit",
        return_value=([Person(**_record("p-1043", "p-1043"))], {"p-2210"}),
    )
    mocker.patch.object(stars_client, "get_users", return_value=[])
    mocker.patch.object(stars_client, "get_currency_states", return_value={})

    response = client.post("/roster/tasks/sync-people", headers=JOBS)

    assert response.json() == {"synced": 1, "deactivated": 0}
    people = seed.collection(ROSTER_PEOPLE_COLLECTION)
    admin = people.document(f"{STARS_ORG_UNIT_ID}:p-1043").get().to_dict()
    assert admin["email"] == ADMIN_EMAIL
    member = people.document(f"{STARS_ORG_UNIT_ID}:p-2210").get().to_dict()
    assert member.get("isActive", True) is True


@needs_emulator
def test_sync_grades_pilots_from_their_currencies(client, seed, mocker):
    """G2 and G1 come from STARS currencies; the post and instructors are untouched."""
    records = [
        _record("p-2210", "p-2210"),
        _record("p-3000", "p-3000"),
        _record("p-3001", "p-3001", post="G1"),
        _record("p-1043", "p-1043", post="OC", instructCat="A2"),
    ]
    mocker.patch.object(
        stars_client,
        "get_people_for_unit",
        return_value=([Person(**record) for record in records], set()),
    )
    mocker.patch.object(stars_client, "get_users", return_value=[])
    lookup = mocker.patch.object(
        stars_client,
        "get_currency_states",
        return_value={
            "p-2210": {22420: "none", 19950: "red", 23255: "green"},
            "p-3000": {22420: "green", 19950: "green", 23255: "none"},
            "p-3001": {22420: "none", 19950: "green", 23255: "none"},
        },
    )

    client.post("/roster/tasks/sync-people", headers=JOBS)

    assert lookup.call_args.args[1] == ["p-2210", "p-3000", "p-3001"]
    people = seed.collection(ROSTER_PEOPLE_COLLECTION)
    grades = {
        pid: people.document(f"{STARS_ORG_UNIT_ID}:{pid}").get().to_dict()
        for pid in ("p-2210", "p-3000", "p-3001", "p-1043")
    }
    assert grades["p-2210"]["instructCat"] == "G1"
    assert grades["p-3000"]["instructCat"] == "G2"
    assert grades["p-3001"].get("instructCat") is None
    assert grades["p-1043"]["instructCat"] == "A2"


@needs_emulator
@pytest.mark.parametrize(
    "answer",
    [{"side_effect": stars_client.StarsAPIError("timed out")}, {"return_value": {}}],
)
def test_missing_currencies_keep_grades_and_still_sync(client, seed, mocker, answer):
    """A failed or empty grade check keeps the stored G1 and the sync goes on."""
    member = seed.collection(ROSTER_PEOPLE_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:p-2210"
    )
    member.update({"instructCat": "G1"})
    _stars_lists(mocker, "p-2210")
    mocker.patch.object(stars_client, "get_currency_states", **answer)

    response = client.post("/roster/tasks/sync-people", headers=JOBS)

    assert response.json() == {"synced": 1, "deactivated": 1}
    record = member.get().to_dict()
    assert record["instructCat"] == "G1"
    assert record["email"] == "p-2210@example.com"
