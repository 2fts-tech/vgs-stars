"""Tests for reading the squadron from STARS and caching it in Firestore."""

# Fixtures shadow their own names by design in pytest.
# pylint: disable=redefined-outer-name

import os
from datetime import UTC, datetime, timedelta

import pytest
import requests

from app.config import ROSTER_PEOPLE_COLLECTION, STARS_ORG_UNIT_ID, UNITS_COLLECTION
from app.models.roster import Role, RosterPerson
from app.models.stars import Person, User
from app.services import roster_auth, stars_client, units
from tests.conftest import ADMIN_EMAIL, JOBS_KEY, deactivate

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

    client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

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

    client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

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

    client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    member = seed.collection(ROSTER_PEOPLE_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:p-2210"
    )
    assert member.get().to_dict()["isActive"] is True


@needs_emulator
def test_sync_refuses_to_wipe_on_an_empty_stars_answer(client, seed, mocker):
    """A bad STARS response must not delete the squadron and its admins."""
    mocker.patch.object(stars_client, "get_people_for_unit", return_value=([], set()))

    response = client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    assert response.json() == {"synced": 0, "deactivated": 0, "failedUnits": []}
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

    response = client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    assert response.json() == {"synced": 1, "deactivated": 0, "failedUnits": []}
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

    client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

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

    response = client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    assert response.json() == {"synced": 1, "deactivated": 1, "failedUnits": []}
    record = member.get().to_dict()
    assert record["instructCat"] == "G1"
    assert record["email"] == "p-2210@example.com"


def _unit_lists(
    mocker, listings: dict[str, list[str]], failing: set[str] = frozenset()
):
    """Have STARS list different people per unit, and fail for some units.

    Args:
        mocker: The pytest-mock fixture.
        listings: Person ids STARS lists for each unit id.
        failing: Unit ids whose STARS call raises.

    Returns:
        The mock standing in for get_people_for_unit.
    """

    def _people(unit_id: str):
        if unit_id in failing:
            raise stars_client.StarsAPIError(f"unit {unit_id} timed out")
        # The test config's own unit id isn't numeric, so it stands in as 661.
        home = int(unit_id) if unit_id.isdigit() else 661
        records = [
            Person(**_record(pid, pid, orgUnitId=home, orgUnit=unit_id))
            for pid in listings.get(unit_id, [])
        ]
        return records, set()

    every = [pid for pids in listings.values() for pid in pids]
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
            for pid in every
        ],
    )
    mocker.patch.object(stars_client, "get_currency_states", return_value={})
    return mocker.patch.object(stars_client, "get_people_for_unit", side_effect=_people)


@needs_emulator
@pytest.mark.asyncio
async def test_another_units_people_are_cached_under_that_unit(seed, mocker):
    """The unit is the home unit, and the STARS person id is the identifier."""
    record = _record(
        "p-5", "p-5", serviceNumber="30012345", orgUnitId=999, orgUnit="999 VGS"
    )
    lookup = mocker.patch.object(
        stars_client, "get_people_for_unit", return_value=([Person(**record)], set())
    )
    mocker.patch.object(stars_client, "get_users", return_value=[])
    mocker.patch.object(stars_client, "get_currency_states", return_value={})

    assert await roster_auth.sync_people("999") == (1, 0)

    lookup.assert_called_once_with("999")
    stored = seed.collection(ROSTER_PEOPLE_COLLECTION).document("999:p-5").get()
    document = stored.to_dict()
    assert document["squadronId"] == "999"
    assert document["personId"] == "p-5"
    # Service numbers can change and loans don't matter, so neither is kept.
    assert "serviceNumber" not in document
    assert "orgUnitId" not in document
    assert document["isActive"] is True


@needs_emulator
@pytest.mark.asyncio
async def test_a_leaver_from_another_unit_leaves_661_alone(seed, mocker):
    """Leaving unit 999 only marks the 999 record inactive."""
    people = seed.collection(ROSTER_PEOPLE_COLLECTION)
    people.document("999:p-2210").set(
        {"squadronId": "999", "personId": "p-2210", "name": "A Rae"}
    )
    _unit_lists(mocker, {"999": ["p-9"]})

    assert await roster_auth.sync_people("999") == (1, 1)

    assert people.document("999:p-2210").get().to_dict()["isActive"] is False
    home = people.document(f"{STARS_ORG_UNIT_ID}:p-2210").get().to_dict()
    assert home.get("isActive", True) is True
    assert "email" in home


@needs_emulator
@pytest.mark.asyncio
async def test_another_units_people_are_not_on_the_roster(seed, mocker):
    """The roster still reads only its own squadron."""
    _ = seed
    _unit_lists(mocker, {"999": ["p-9"]})

    await roster_auth.sync_people("999")

    assert await roster_auth.get_person("p-9") is None
    assert "p-9" not in [p.person_id for p in await roster_auth.list_people()]


def _register(store, *unit_ids: str) -> None:
    """Register squadrons in units, each for the winch.

    Args:
        store: The synchronous Firestore client from ``seed``.
        *unit_ids: STARS org unit ids to register.
    """
    for unit_id in unit_ids:
        store.collection(UNITS_COLLECTION).document(unit_id).set(
            {"name": f"{unit_id} VGS", "modules": ["winch"]}
        )


@needs_emulator
def test_job_syncs_every_registered_unit(client, seed, mocker):
    """One run copies 661 and 999, and 661's roster records are as before."""
    _register(seed, STARS_ORG_UNIT_ID, "999")
    _unit_lists(mocker, {STARS_ORG_UNIT_ID: ["p-1043", "p-2210"], "999": ["p-9"]})

    response = client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    assert response.status_code == 200
    assert response.json() == {"synced": 3, "deactivated": 0, "failedUnits": []}
    people = seed.collection(ROSTER_PEOPLE_COLLECTION)
    assert people.document("999:p-9").get().to_dict()["squadronId"] == "999"
    admin = people.document(f"{STARS_ORG_UNIT_ID}:p-1043").get().to_dict()
    assert admin["role"] == Role.ADMIN.value
    assert admin["isActive"] is True


@needs_emulator
def test_661_syncs_once_when_also_registered(client, seed, mocker):
    """661 from the config and from units is one unit, synced once."""
    _register(seed, STARS_ORG_UNIT_ID)
    lookup = _unit_lists(mocker, {STARS_ORG_UNIT_ID: ["p-1043", "p-2210"]})

    client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    lookup.assert_called_once_with(STARS_ORG_UNIT_ID)


@needs_emulator
def test_one_failing_unit_does_not_stop_the_others(client, seed, mocker, caplog):
    """999 failing is logged and reported; 661 still syncs."""
    _register(seed, "999")
    _unit_lists(mocker, {STARS_ORG_UNIT_ID: ["p-1043"]}, failing={"999"})

    response = client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    assert response.status_code == 200
    assert response.json() == {"synced": 1, "deactivated": 1, "failedUnits": ["999"]}
    assert any(
        record.levelname == "ERROR" and "999" in record.getMessage()
        for record in caplog.records
    )


@needs_emulator
def test_unit_listing_failure_still_syncs_661(client, seed, mocker, caplog):
    """If units can't be read, the roster's own squadron still syncs."""
    _ = seed
    mocker.patch.object(units, "list_units", side_effect=RuntimeError("firestore"))
    lookup = _unit_lists(mocker, {STARS_ORG_UNIT_ID: ["p-1043", "p-2210"]})

    response = client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    assert response.status_code == 200
    assert response.json()["failedUnits"] == []
    lookup.assert_called_once_with(STARS_ORG_UNIT_ID)
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_stored_addresses_are_trimmed_and_lower_case():
    """EAGLE matches a Clerk email exactly, so STARS addresses are normalised."""
    person = RosterPerson(
        squadron_id="999", person_id="p-9", name="J Doe", email=" JDoe@Example.COM "
    )

    assert person.email == "jdoe@example.com"


@needs_emulator
def test_people_of_a_deregistered_unit_are_marked_inactive(client, seed, mocker):
    """A unit taken out of units stops resolving its people as EAGLE callers."""
    _register(seed, "999")
    _unit_lists(mocker, {STARS_ORG_UNIT_ID: ["p-1043", "p-2210"], "999": ["p-9"]})
    client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})
    seed.collection(UNITS_COLLECTION).document("999").delete()

    response = client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    assert response.json()["deactivated"] == 1
    gone = seed.collection(ROSTER_PEOPLE_COLLECTION).document("999:p-9").get()
    assert gone.to_dict()["isActive"] is False
    admin = seed.collection(ROSTER_PEOPLE_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:p-1043"
    )
    assert admin.get().to_dict()["isActive"] is True


@needs_emulator
def test_unreadable_registry_deactivates_no_other_unit(client, seed, mocker):
    """If units can't be read, other units' people are left as they were."""
    _register(seed, "999")
    _unit_lists(mocker, {STARS_ORG_UNIT_ID: ["p-1043", "p-2210"], "999": ["p-9"]})
    client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})
    mocker.patch.object(units, "list_units", side_effect=RuntimeError("firestore"))

    response = client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    assert response.json()["deactivated"] == 0
    kept = seed.collection(ROSTER_PEOPLE_COLLECTION).document("999:p-9").get()
    assert kept.to_dict()["isActive"] is True


@needs_emulator
def test_malformed_unit_keeps_its_people(client, seed, mocker):
    """A unit document that can't be read never deactivates that unit's people."""
    seed.collection(UNITS_COLLECTION).document("999").set({"modules": ["winch"]})
    seed.collection(ROSTER_PEOPLE_COLLECTION).document("999:p-9").set(
        {
            "squadronId": "999",
            "personId": "p-9",
            "name": "X",
            "email": "p-9@example.com",
            "isActive": True,
        }
    )
    _unit_lists(mocker, {STARS_ORG_UNIT_ID: ["p-1043", "p-2210"]})

    response = client.post("/roster/tasks/sync-people", headers={"X-API-Key": JOBS_KEY})

    assert response.json()["deactivated"] == 0
    kept = seed.collection(ROSTER_PEOPLE_COLLECTION).document("999:p-9").get()
    assert kept.to_dict()["isActive"] is True
    assert kept.to_dict()["email"] == "p-9@example.com"
