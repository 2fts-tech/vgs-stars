"""Behavioural tests for the availability grid and setting a date."""

# Fixtures shadow their own names by design in pytest.
# pylint: disable=redefined-outer-name

import asyncio
import os
from datetime import date, datetime, timedelta

import pytest
import resend

from app.config import (
    ROSTER_AVAILABILITY_COLLECTION,
    ROSTER_CHANGES_COLLECTION,
    ROSTER_MONTHS_COLLECTION,
    ROSTER_PEOPLE_COLLECTION,
    STARS_ORG_UNIT_ID,
)
from app.services import database, roster_availability, roster_months
from tests.conftest import (
    ADMIN_EMAIL,
    ADMIN_ID,
    ADMIN_NAME,
    HEADERS,
    JOBS_KEY,
    MEMBER_ID,
    MEMBER_NAME,
    deactivate,
)

pytestmark = pytest.mark.skipif(
    "FIRESTORE_EMULATOR_HOST" not in os.environ,
    reason="needs the Firestore emulator: gcloud emulators firestore start",
)

MONTH = "2027-03"
SATURDAY = "2027-03-06"
SUNDAY = "2027-03-07"
WEEKDAY = "2027-03-10"
# Pretend today is this day so these tests still pass next year
PINNED = date(2027, 2, 27)


def _open_month(store, freeze_at: date) -> None:
    """Put a month straight into Firestore, so no admin flow is needed first.

    Args:
        store: The synchronous Firestore client from ``seed``.
        freeze_at: The date the month freezes on.
    """
    store.collection(ROSTER_MONTHS_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{MONTH}"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": MONTH,
            "dates": [SATURDAY, SUNDAY],
            "freezeAt": freeze_at.isoformat(),
        }
    )


@pytest.fixture
def open_month(seed):
    """A month well clear of its freeze date, with two weekend dates on it."""
    _open_month(seed, date.today() + timedelta(days=30))
    return seed


@pytest.fixture
def frozen_month(seed):
    """The same month, already frozen."""
    _open_month(seed, date.today() - timedelta(days=1))
    return seed


@pytest.fixture
def pinned_month(seed, mocker):
    """The same month still open, with today pinned a week before it."""
    mocker.patch.object(roster_months, "uk_today", return_value=PINNED)
    _open_month(seed, date(2027, 3, 6))
    return seed


def _put(client, auth, **body) -> int:
    """Save the member's Saturday and say how it went.

    Args:
        client: The test client.
        auth: The caller's Authorization header.
        **body: The fields to send, leaving out any not given.

    Returns:
        The HTTP status code.
    """
    url = f"/roster/people/{MEMBER_ID}/days/{SATURDAY}"
    return client.put(url, json=body, headers={**HEADERS, **auth}).status_code


def _set(
    client, auth, person_id: str, day: str, status: str, *, comment=None, part=None
):
    """Set one person's answer for one date, as the dashboard does.

    Args:
        client: The test client.
        auth: The caller's Authorization header.
        person_id: Whose row to write.
        day: The flying date.
        status: Y, N, TBC or C.
        comment: Optional note shown on the grid.
        part: AM or PM for a half day.

    Returns:
        The HTTP response.
    """
    body = {"status": status, "part": part}
    if comment is not None:
        body["comment"] = comment
    return client.put(
        f"/roster/people/{person_id}/days/{day}",
        json=body,
        headers={**HEADERS, **auth},
    )


def _row(client, person_id: str) -> dict:
    """Read one person's line off the grid.

    Args:
        client: The test client.
        person_id: Whose row to find.

    Returns:
        The row as the grid reports it.
    """
    response = client.get(f"/roster/months/{MONTH}/grid", headers=HEADERS)
    assert response.status_code == 200, response.text
    rows = response.json()["rows"]
    return next(row for row in rows if row["personId"] == person_id)


@pytest.mark.usefixtures("open_month")
def test_grid_lists_everyone_even_before_anyone_answers(client):
    """The grid is the whole squadron, not just the people who replied."""
    response = client.get(f"/roster/months/{MONTH}/grid", headers=HEADERS)
    assert response.status_code == 200, response.text

    body = response.json()
    assert body["dates"] == [SATURDAY, SUNDAY]
    assert body["frozen"] is False
    assert [row["name"] for row in body["rows"]] == [MEMBER_NAME, ADMIN_NAME]
    assert all(row["entries"] == {} for row in body["rows"])
    assert all(row["pending"] == {} for row in body["rows"])


def test_a_leaver_who_answered_stays_on_the_grid_marked_inactive(
    client, admin_auth, open_month
):
    """Their answers still matter to the month, but they are off the people list."""
    _set(client, admin_auth, MEMBER_ID, SATURDAY, "Y")
    deactivate(open_month, MEMBER_ID)

    row = _row(client, MEMBER_ID)
    assert row["isActive"] is False
    assert row["entries"][SATURDAY]["status"] == "Y"
    people = client.get("/roster/people", headers=HEADERS).json()["people"]
    assert [person["personId"] for person in people] == [ADMIN_ID]


def test_a_leaver_who_never_answered_is_off_the_grid(client, admin_auth, open_month):
    """Nothing of theirs is on the month, so they are not shown, nor written for."""
    deactivate(open_month, MEMBER_ID)

    response = client.get(f"/roster/months/{MONTH}/grid", headers=HEADERS)
    assert [row["personId"] for row in response.json()["rows"]] == [ADMIN_ID]
    assert _set(client, admin_auth, MEMBER_ID, SATURDAY, "Y").status_code == 404


def test_a_leaver_who_answered_only_other_dates_is_off_the_grid(client, open_month):
    """A leaver's answer elsewhere in the month does not put them on this grid."""
    open_month.collection(ROSTER_AVAILABILITY_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{MONTH}:{MEMBER_ID}"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": MONTH,
            "personId": MEMBER_ID,
            "entries": {
                WEEKDAY: {
                    "status": "Y",
                    "updatedBy": MEMBER_ID,
                    "updatedByName": MEMBER_NAME,
                    "updatedAt": "2026-10-01T19:00:00+00:00",
                }
            },
            "pending": {},
        }
    )
    deactivate(open_month, MEMBER_ID)

    response = client.get(f"/roster/months/{MONTH}/grid", headers=HEADERS)
    assert [row["personId"] for row in response.json()["rows"]] == [ADMIN_ID]


def test_grid_needs_a_key(client):
    """The squadron's whereabouts are not readable without the dashboard key."""
    assert client.get(f"/roster/months/{MONTH}/grid").status_code == 401


@pytest.mark.usefixtures("seed")
def test_grid_for_a_month_that_was_never_opened_is_404(client):
    """Browsing past the earliest month must say so, not answer emptily."""
    assert client.get("/roster/months/2019-04/grid", headers=HEADERS).status_code == 404


@pytest.mark.usefixtures("open_month")
def test_setting_your_own_date_shows_up_on_the_grid(client, member_auth):
    """The whole point: you answer, and everybody can see it."""
    assert _set(
        client, member_auth, MEMBER_ID, SATURDAY, "N", comment="Work"
    ).json() == {"applied": True}

    row = _row(client, MEMBER_ID)
    assert row["entries"][SATURDAY]["status"] == "N"
    assert row["entries"][SATURDAY]["comment"] == "Work"
    assert row["entries"][SATURDAY]["updatedByName"] == MEMBER_NAME
    assert SUNDAY not in row["entries"]


@pytest.mark.usefixtures("pinned_month")
def test_a_check_by_date_needs_tbc_and_lands_before_the_date(client, member_auth):
    """Only a TBC takes a check-by date and only from tomorrow to the eve of the day."""
    assert _put(client, member_auth, status="Y", checkBy="2027-03-01") == 422
    assert _put(client, member_auth, status="TBC", checkBy=SATURDAY) == 422
    assert _put(client, member_auth, status="TBC", checkBy=PINNED.isoformat()) == 422
    assert _put(client, member_auth, status="TBC", checkBy="2027-03-01") == 200
    # A new date on the same TBC still counts as a change worth saving
    assert _put(client, member_auth, status="TBC", checkBy="2027-03-05") == 200
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["checkBy"] == "2027-03-05"


@pytest.mark.usefixtures("pinned_month")
def test_a_quick_edit_keeps_the_check_by_date(client, member_auth, admin_auth, mocker):
    """Leaving the date out keeps it and only null or a new answer clears it."""
    assert _put(client, member_auth, status="TBC", checkBy="2027-02-28") == 200
    # An admin tidying the comment must not wipe their nudge
    assert _put(client, admin_auth, status="TBC", comment="Shift") == 200
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["checkBy"] == "2027-02-28"

    # On the nudge day the old date can come back with a new comment
    mocker.patch.object(roster_months, "uk_today", return_value=date(2027, 2, 28))
    body = {"status": "TBC", "comment": "Late", "checkBy": "2027-02-28"}
    assert _put(client, member_auth, **body) == 200
    entry = _row(client, MEMBER_ID)["entries"][SATURDAY]
    assert (entry["comment"], entry["checkBy"]) == ("Late", "2027-02-28")

    assert _put(client, member_auth, status="TBC", checkBy=None) == 200
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["checkBy"] is None
    assert _put(client, member_auth, status="TBC", checkBy="2027-03-01") == 200
    assert _put(client, member_auth, status="Y") == 200
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["checkBy"] is None


@pytest.mark.usefixtures("open_month")
def test_answering_a_second_date_leaves_the_first_alone(client, member_auth):
    """Saving as you tap must not wipe what you already said."""
    _set(client, member_auth, MEMBER_ID, SATURDAY, "Y")
    _set(client, member_auth, MEMBER_ID, SUNDAY, "TBC")

    entries = _row(client, MEMBER_ID)["entries"]
    assert entries[SATURDAY]["status"] == "Y"
    assert entries[SUNDAY]["status"] == "TBC"


@pytest.mark.usefixtures("open_month")
def test_a_member_cannot_answer_for_someone_else(client, member_auth):
    """Nobody gets to volunteer a colleague for a Saturday."""
    assert _set(client, member_auth, ADMIN_ID, SATURDAY, "Y").status_code == 403


@pytest.mark.usefixtures("open_month")
def test_an_admin_answers_on_someones_behalf(client, admin_auth):
    """How the whole month gets filled in during phase one."""
    assert _set(client, admin_auth, MEMBER_ID, SATURDAY, "Y").status_code == 200

    entry = _row(client, MEMBER_ID)["entries"][SATURDAY]
    assert entry["status"] == "Y"
    assert entry["updatedBy"] == ADMIN_ID


@pytest.mark.usefixtures("open_month")
def test_a_date_that_is_not_flying_is_refused(client, member_auth):
    """A typed URL must not create a column nobody is flying on."""
    assert _set(client, member_auth, MEMBER_ID, WEEKDAY, "Y").status_code == 400


@pytest.mark.usefixtures("open_month")
def test_answering_for_someone_who_has_left_is_refused(client, admin_auth):
    """A stale name on the dashboard must not write a row nobody can see."""
    assert _set(client, admin_auth, "p-9999", SATURDAY, "Y").status_code == 404


@pytest.mark.usefixtures("open_month")
def test_setting_a_date_needs_a_session(client):
    """Reading is behind the squadron password, writing is behind a code."""
    response = client.put(
        f"/roster/people/{MEMBER_ID}/days/{SATURDAY}",
        json={"status": "Y"},
        headers=HEADERS,
    )
    assert response.status_code == 401


@pytest.mark.usefixtures("open_month")
def test_setting_a_date_needs_the_dashboard_key(client, member_auth):
    """A sign-in token on its own does not work from outside the dashboard."""
    response = client.put(
        f"/roster/people/{MEMBER_ID}/days/{SATURDAY}",
        json={"status": "Y"},
        headers={"Authorization": member_auth["Authorization"]},
    )
    assert response.status_code == 401


@pytest.mark.usefixtures("open_month")
def test_half_days_and_external_course_answers_show_on_the_grid(client, member_auth):
    """Y PM and C naming an external course both read back as they were saved."""
    assert _set(client, member_auth, MEMBER_ID, SATURDAY, "Y", part="PM").json() == {
        "applied": True
    }
    assert _set(
        client, member_auth, MEMBER_ID, SUNDAY, "C", comment="ACCP at Syerston"
    ).json() == {"applied": True}

    entries = _row(client, MEMBER_ID)["entries"]
    assert (entries[SATURDAY]["status"], entries[SATURDAY]["part"]) == ("Y", "PM")
    assert entries[SUNDAY]["status"] == "C"
    assert entries[SUNDAY]["comment"] == "ACCP at Syerston"


@pytest.mark.usefixtures("open_month")
def test_c_needs_a_comment_and_half_days_need_a_y(client, member_auth):
    """Rule 11: C must name the external course, and only a Y can be a half day."""
    assert _set(client, member_auth, MEMBER_ID, SATURDAY, "C").status_code == 422
    assert (
        _set(client, member_auth, MEMBER_ID, SATURDAY, "C", comment="  ").status_code
        == 422
    )
    assert (
        _set(client, member_auth, MEMBER_ID, SATURDAY, "N", part="AM").status_code
        == 422
    )
    assert _row(client, MEMBER_ID)["entries"] == {}


@pytest.mark.usefixtures("frozen_month")
def test_a_frozen_morning_moved_to_the_afternoon_waits_for_an_admin(
    client, admin_auth, member_auth
):
    """Rule 2: AM to PM is a change, and approval writes the PM."""
    assert (
        _set(client, admin_auth, MEMBER_ID, SATURDAY, "Y", part="AM").status_code == 200
    )
    response = _set(
        client, member_auth, MEMBER_ID, SATURDAY, "Y", part="PM", comment="Late shift"
    )
    assert response.json()["applied"] is False

    row = _row(client, MEMBER_ID)
    assert row["entries"][SATURDAY]["part"] == "AM"
    assert row["pending"][SATURDAY]["toPart"] == "PM"
    [pending] = _changes(client, "pending")
    assert (pending["fromPart"], pending["toPart"]) == ("AM", "PM")

    url = f"/roster/changes/{response.json()['changeId']}/approve"
    assert client.post(url, headers=admin_auth).status_code == 200
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["part"] == "PM"


@pytest.mark.usefixtures("frozen_month")
def test_filling_a_blank_after_the_freeze_still_lands(client, member_auth):
    """New information, not a reversal, so the exec wants it straight away."""
    assert _set(client, member_auth, MEMBER_ID, SATURDAY, "Y").status_code == 200
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["status"] == "Y"


@pytest.mark.usefixtures("frozen_month")
def test_an_admin_still_writes_after_the_freeze(client, admin_auth):
    """Somebody has to be able to fix the grid on the Friday night."""
    assert _set(client, admin_auth, MEMBER_ID, SATURDAY, "Y").status_code == 200

    assert _set(client, admin_auth, MEMBER_ID, SATURDAY, "N").status_code == 200
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["status"] == "N"
    assert not _row(client, MEMBER_ID)["entries"][SATURDAY]["afterFreeze"]


@pytest.mark.usefixtures("frozen_month")
def test_a_blank_filled_after_the_freeze_waits_for_an_admin_to_see_it(
    client, admin_auth, member_auth
):
    """Admins acknowledge it once; users, old answers and repeats are refused."""
    _set(client, member_auth, MEMBER_ID, SATURDAY, "Y")
    entry = _row(client, MEMBER_ID)["entries"][SATURDAY]
    assert entry["afterFreeze"] and entry["acknowledgedAt"] is None

    url = f"/roster/people/{MEMBER_ID}/days/{SATURDAY}/acknowledge"
    seen = {"updatedAt": entry["updatedAt"]}
    stale = {"updatedAt": "2026-01-01T00:00:00Z"}
    assert client.post(url, json=seen, headers=member_auth).status_code == 403
    assert client.post(url, json=stale, headers=admin_auth).status_code == 409
    assert client.post(url, json=seen, headers=admin_auth).status_code == 200
    # Acknowledging the same answer twice is refused.
    assert client.post(url, json=seen, headers=admin_auth).status_code == 409
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["acknowledgedByName"]
    # An unchanged save keeps the acknowledgement; a new comment needs one again.
    _set(client, member_auth, MEMBER_ID, SATURDAY, "Y")
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["acknowledgedAt"]
    _set(client, member_auth, MEMBER_ID, SATURDAY, "Y", comment="Late")
    entry = _row(client, MEMBER_ID)["entries"][SATURDAY]
    assert entry["afterFreeze"] and entry["acknowledgedAt"] is None


@pytest.mark.usefixtures("open_month")
def test_a_made_up_status_is_refused(client, member_auth):
    """Blank is the absence of an entry, never a fourth value."""
    assert _set(client, member_auth, MEMBER_ID, SATURDAY, "maybe").status_code == 422


def test_an_overwritten_answer_stays_on_the_record(client, open_month, member_auth):
    """The grid keeps the latest answer; the change log keeps both."""
    _set(client, member_auth, MEMBER_ID, SATURDAY, "Y")
    _set(client, member_auth, MEMBER_ID, SATURDAY, "N", comment="Work")

    rows = sorted(
        (
            doc.to_dict()
            for doc in open_month.collection(ROSTER_CHANGES_COLLECTION).stream()
        ),
        key=lambda row: row["updatedAt"],
    )
    assert [row["toStatus"] for row in rows] == ["Y", "N"]
    assert [row["updatedBy"] for row in rows] == [MEMBER_ID, MEMBER_ID]
    # TTL only reads native timestamps, so a string here would never expire.
    assert all(isinstance(row["expireAt"], datetime) for row in rows)
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["status"] == "N"


@pytest.mark.usefixtures("open_month")
def test_a_comment_longer_than_the_limit_is_refused(client, member_auth):
    """The reason is shown to the whole squadron, so it stays a sentence."""
    response = _set(client, member_auth, MEMBER_ID, SATURDAY, "N", comment="x" * 201)
    assert response.status_code == 422


@pytest.mark.usefixtures("frozen_month")
def test_a_frozen_month_says_so_on_the_grid(client):
    """The lock and the date it froze on both come from this one call."""
    response = client.get(f"/roster/months/{MONTH}/grid", headers=HEADERS)
    assert response.status_code == 200, response.text

    body = response.json()
    assert body["frozen"] is True
    assert body["freezeAt"] == (date.today() - timedelta(days=1)).isoformat()


def _request_change(client, admin_auth, member_auth) -> str:
    """Have the member ask to move a frozen Y to N.

    Args:
        client: The test client.
        admin_auth: An admin's Authorization header, to set the first answer.
        member_auth: The member's Authorization header.

    Returns:
        The pending change's id.
    """
    assert _set(client, admin_auth, MEMBER_ID, SATURDAY, "Y").status_code == 200
    response = _set(client, member_auth, MEMBER_ID, SATURDAY, "N", comment="Work")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["applied"] is False
    return body["changeId"]


def _changes(client, state: str | None = None) -> list[dict]:
    """Read the change log.

    Args:
        client: The test client.
        state: Only changes in this state.

    Returns:
        The changes, newest first.
    """
    params = {"state": state} if state else {}
    response = client.get("/roster/changes", headers=HEADERS, params=params)
    assert response.status_code == 200, response.text
    return response.json()["changes"]


@pytest.mark.usefixtures("frozen_month")
def test_changing_a_frozen_answer_waits_for_an_admin(client, admin_auth, member_auth):
    """The month is published, so an answer only moves with an admin's say-so."""
    change_id = _request_change(client, admin_auth, member_auth)

    row = _row(client, MEMBER_ID)
    assert row["entries"][SATURDAY]["status"] == "Y"
    assert row["pending"][SATURDAY] == {
        "changeId": change_id,
        "toStatus": "N",
        "toPart": None,
        "reason": "Work",
    }

    [pending] = _changes(client, "pending")
    assert pending["changeId"] == change_id
    assert (pending["fromStatus"], pending["toStatus"]) == ("Y", "N")
    assert pending["name"] == MEMBER_NAME


@pytest.mark.usefixtures("frozen_month")
def test_a_waiting_change_can_be_swapped(
    client, admin_auth, member_auth, queued, mocker
):
    """A slip is fixed without an admin, who is only emailed the newest request."""
    batch = mocker.patch.object(resend.Batch, "send", return_value={"data": []})
    old = _request_change(client, admin_auth, member_auth)
    again = _set(client, member_auth, MEMBER_ID, SATURDAY, "TBC", comment="Maybe")
    assert again.json()["applied"] is False

    row = _row(client, MEMBER_ID)
    assert row["entries"][SATURDAY]["status"] == "Y"
    assert row["pending"][SATURDAY]["toStatus"] == "TBC"
    assert [c["changeId"] for c in _changes(client, "superseded")] == [old]
    [pending] = _changes(client, "pending")
    assert pending["changeId"] == again.json()["changeId"]
    # Too late to say yes to the old one
    url = f"/roster/changes/{old}/approve"
    assert client.post(url, headers=admin_auth).status_code == 409

    url, jobs = "/roster/tasks/send-changes", {"X-API-Key": JOBS_KEY}
    for body in [body for to, body in queued if to.endswith(url)]:
        assert client.post(url, json=body, headers=jobs).status_code == 204
    [(emails, _)] = [call.args for call in batch.call_args_list]
    assert "Y to TBC" in emails[0]["text"] and "Y to N" not in emails[0]["text"]


@pytest.mark.usefixtures("frozen_month")
@pytest.mark.parametrize("comment", [None, "Sorry"])
def test_saving_the_original_answer_cancels_a_waiting_change(
    client, admin_auth, member_auth, queued, mocker, comment
):
    """Going back to what was published needs no admin and sends no email."""
    batch = mocker.patch.object(resend.Batch, "send", return_value={"data": []})
    change_id = _request_change(client, admin_auth, member_auth)
    before = _row(client, MEMBER_ID)["entries"][SATURDAY]
    response = _set(client, member_auth, MEMBER_ID, SATURDAY, "Y", comment=comment)
    assert response.json() == {"applied": True}

    row = _row(client, MEMBER_ID)
    assert row["pending"] == {}
    # A plain cancel leaves no trace for an admin to chase
    assert (row["entries"][SATURDAY] == before) is (comment is None)
    assert [c["changeId"] for c in _changes(client, "superseded")] == [change_id]

    url, jobs = "/roster/tasks/send-changes", {"X-API-Key": JOBS_KEY}
    [body] = [body for to, body in queued if to.endswith(url)]
    assert client.post(url, json=body, headers=jobs).status_code == 204
    batch.assert_not_called()


@pytest.mark.usefixtures("frozen_month")
def test_a_frozen_change_needs_a_reason(client, admin_auth, member_auth):
    """The admin deciding it has to know why."""
    _set(client, admin_auth, MEMBER_ID, SATURDAY, "Y")
    response = _set(client, member_auth, MEMBER_ID, SATURDAY, "N", comment="   ")
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "comment"]


@pytest.mark.usefixtures("frozen_month")
def test_editing_only_the_comment_lands_after_the_freeze(
    client, admin_auth, member_auth
):
    """Same answer, so there is nothing for an admin to approve."""
    _set(client, admin_auth, MEMBER_ID, SATURDAY, "Y")
    response = _set(client, member_auth, MEMBER_ID, SATURDAY, "Y", comment="Late")
    assert response.json() == {"applied": True}
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["comment"] == "Late"


@pytest.mark.usefixtures("frozen_month")
def test_approving_writes_the_answer_once(client, admin_auth, member_auth):
    """Approval moves the answer, and a second click cannot decide it again."""
    change_id = _request_change(client, admin_auth, member_auth)
    url = f"/roster/changes/{change_id}/approve"

    assert client.post(url, headers=member_auth).status_code == 403
    assert client.post(url, headers=admin_auth).status_code == 200
    assert client.post(url, headers=admin_auth).status_code == 409

    row = _row(client, MEMBER_ID)
    assert row["entries"][SATURDAY]["status"] == "N"
    assert row["entries"][SATURDAY]["comment"] == "Work"
    assert row["entries"][SATURDAY]["updatedBy"] == MEMBER_ID
    assert row["pending"] == {}
    assert _changes(client, "pending") == []


def test_an_approved_tbc_keeps_its_check_by_date(
    client, seed, admin_auth, member_auth, mocker
):
    """A TBC that waited on an admin still carries its nudge day once approved."""
    mocker.patch.object(roster_months, "uk_today", return_value=PINNED)
    _open_month(seed, date(2027, 2, 1))
    assert _set(client, admin_auth, MEMBER_ID, SATURDAY, "Y").status_code == 200
    body = {"status": "TBC", "comment": "Shift", "checkBy": "2027-03-01"}
    url = f"/roster/people/{MEMBER_ID}/days/{SATURDAY}"
    response = client.put(url, json=body, headers={**HEADERS, **member_auth})
    assert response.json()["applied"] is False, response.text

    url = f"/roster/changes/{response.json()['changeId']}/approve"
    assert client.post(url, headers=admin_auth).status_code == 200
    assert _row(client, MEMBER_ID)["entries"][SATURDAY]["checkBy"] == "2027-03-01"


@pytest.mark.usefixtures("frozen_month")
def test_rejecting_leaves_the_answer_and_needs_a_reason(
    client, admin_auth, member_auth
):
    """The person gets told why, so the reason cannot be blank."""
    change_id = _request_change(client, admin_auth, member_auth)
    url = f"/roster/changes/{change_id}/reject"

    assert (
        client.post(url, json={"comment": "   "}, headers=admin_auth).status_code == 422
    )
    response = client.post(url, json={"comment": "Need you"}, headers=admin_auth)
    assert response.status_code == 200, response.text

    row = _row(client, MEMBER_ID)
    assert row["entries"][SATURDAY]["status"] == "Y"
    assert row["pending"] == {}
    [rejected] = _changes(client, "rejected")
    assert rejected["decisionComment"] == "Need you"
    assert rejected["decidedByName"] == ADMIN_NAME


@pytest.mark.usefixtures("frozen_month")
def test_an_admin_write_supersedes_a_pending_change(client, admin_auth, member_auth):
    """The admin's answer wins, and the request is closed rather than left hanging."""
    change_id = _request_change(client, admin_auth, member_auth)
    assert _set(client, admin_auth, MEMBER_ID, SATURDAY, "TBC").status_code == 200

    row = _row(client, MEMBER_ID)
    assert row["entries"][SATURDAY]["status"] == "TBC"
    assert row["pending"] == {}
    [superseded] = _changes(client, "superseded")
    assert superseded["changeId"] == change_id
    assert (
        client.post(
            f"/roster/changes/{change_id}/approve", headers=admin_auth
        ).status_code
        == 409
    )


def test_a_pending_change_only_expires_once_decided(
    client, frozen_month, admin_auth, member_auth
):
    """TTL must not delete a change the grid still points at."""
    change_id = _request_change(client, admin_auth, member_auth)
    ref = frozen_month.collection(ROSTER_CHANGES_COLLECTION).document(change_id)
    assert "expireAt" not in ref.get().to_dict()
    url = f"/roster/changes/{change_id}/approve"
    assert client.post(url, headers=admin_auth).status_code == 200
    assert isinstance(ref.get().get("expireAt"), datetime)


@pytest.mark.usefixtures("frozen_month")
def test_two_admins_deciding_at_once_only_one_wins(client, admin_auth, member_auth):
    """Approve and reject racing each other must not both land."""
    change_id = _request_change(client, admin_auth, member_auth)
    # The race runs on its own event loop, so it needs its own Firestore client.
    database._client = None  # pylint: disable=protected-access

    async def both() -> tuple:
        """Decide the same change twice, at the same time."""
        return await asyncio.gather(
            roster_availability.decide(
                change_id, approve=True, decided_by=ADMIN_ID, decided_by_name="A"
            ),
            roster_availability.decide(
                change_id,
                approve=False,
                decided_by=ADMIN_ID,
                decided_by_name="B",
                comment="No",
            ),
            return_exceptions=True,
        )

    results = asyncio.run(both())
    assert sorted(type(result).__name__ for result in results) == [
        "NoneType",
        "NotPending",
    ]


def test_unknown_change_is_404(client, admin_auth):
    """A stale link from the dashboard must say so."""
    response = client.post("/roster/changes/nope/approve", headers=admin_auth)
    assert response.status_code == 404


def test_answers_saved_before_half_days_read_as_all_day(
    client, frozen_month, admin_auth
):
    """First run after deploy: old answers and old requests have no part at all."""
    stamp = {"updatedBy": MEMBER_ID, "updatedByName": MEMBER_NAME}
    stamp["updatedAt"] = "2026-10-01T19:00:00+00:00"
    change = frozen_month.collection(ROSTER_CHANGES_COLLECTION).document("old")
    change.set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": MONTH,
            "personId": MEMBER_ID,
            "date": SATURDAY,
            "fromStatus": "N",
            "toStatus": "Y",
            "reason": "Free now",
            "state": "pending",
            **stamp,
        }
    )
    frozen_month.collection(ROSTER_AVAILABILITY_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{MONTH}:{MEMBER_ID}"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": MONTH,
            "personId": MEMBER_ID,
            "entries": {SATURDAY: {"status": "N", **stamp}},
            "pending": {SATURDAY: {"changeId": "old", "toStatus": "Y"}},
        }
    )

    row = _row(client, MEMBER_ID)
    assert row["entries"][SATURDAY]["part"] is None
    assert row["pending"][SATURDAY]["toPart"] is None

    url = "/roster/changes/old/approve"
    assert client.post(url, headers=admin_auth).status_code == 200
    entry = _row(client, MEMBER_ID)["entries"][SATURDAY]
    assert (entry["status"], entry["part"]) == ("Y", None)


@pytest.mark.usefixtures("frozen_month")
def test_admins_get_one_email_once_changes_go_quiet(
    client, admin_auth, member_auth, queued, mocker
):
    """Only the newest change's task emails, listing every change waiting."""
    batch = mocker.patch.object(resend.Batch, "send", return_value={"data": []})
    _request_change(client, admin_auth, member_auth)
    assert _set(client, admin_auth, MEMBER_ID, SUNDAY, "Y").status_code == 200
    _set(client, member_auth, MEMBER_ID, SUNDAY, "TBC", comment="Maybe")

    def replay(body: dict) -> None:
        """Run a change email task as the queue would."""
        response = client.post(
            "/roster/tasks/send-changes", json=body, headers={"X-API-Key": JOBS_KEY}
        )
        assert response.status_code == 204, response.text

    first, last = [body for url, body in queued if url.endswith("/send-changes")]
    replay(first)
    batch.assert_not_called()
    replay(last)
    # A retried task finds nothing left to send.
    replay(last)
    [(emails, _)] = [call.args for call in batch.call_args_list]
    assert [email["to"] for email in emails] == [[ADMIN_EMAIL]]
    assert "Y to N" in emails[0]["text"] and "Y to TBC" in emails[0]["text"]


@pytest.mark.usefixtures("frozen_month")
def test_a_user_gets_one_email_for_an_edit_and_a_rejection(
    client, admin_auth, member_auth, queued, mocker
):
    """Admin edits and decisions reach the user in one email, with the reason."""
    batch = mocker.patch.object(resend.Batch, "send", return_value={"data": []})
    change_id = _request_change(client, admin_auth, member_auth)
    response = client.post(
        f"/roster/changes/{change_id}/reject",
        json={"comment": "Short of pilots"},
        headers=admin_auth,
    )
    assert response.status_code == 200, response.text

    url, jobs = "/roster/tasks/send-user-changes", {"X-API-Key": JOBS_KEY}
    tasks = [body for to, body in queued if to.endswith(url)]
    # Only the latest change sends the email, and a repeat sends nothing.
    for body in [*tasks, tasks[-1]]:
        assert client.post(url, json=body, headers=jobs).status_code == 204
    [(emails, _)] = [call.args for call in batch.call_args_list]
    assert [email["to"] for email in emails] == [["arae@example.com"]]
    assert "blank to Y" in emails[0]["text"]
    assert "Reply: Short of pilots" in emails[0]["text"]


@pytest.mark.usefixtures("frozen_month")
def test_a_rejection_sends_even_if_a_newer_request_lost_its_email(
    client, admin_auth, member_auth, queued, mocker
):
    """Turning down an older request still emails the user if a newer email failed."""
    batch = mocker.patch.object(resend.Batch, "send", return_value={"data": []})
    older = _request_change(client, admin_auth, member_auth)
    assert _set(client, admin_auth, MEMBER_ID, SUNDAY, "Y").status_code == 200
    newer = _set(client, member_auth, MEMBER_ID, SUNDAY, "N", comment="Work")
    jobs = {"X-API-Key": JOBS_KEY}
    for change_id in (newer.json()["changeId"], older):
        response = client.post(
            f"/roster/changes/{change_id}/reject",
            json={"comment": "Short of pilots"},
            headers=admin_auth,
        )
        assert response.status_code == 200, response.text
    url = "/roster/tasks/send-user-changes"
    # Only the second rejection sends, as if the first one's email had failed.
    body = [body for to, body in queued if to.endswith(url)][-1]
    assert client.post(url, json=body, headers=jobs).status_code == 204
    [(emails, _)] = [call.args for call in batch.call_args_list]
    assert emails[0]["text"].count("Reply: Short of pilots") == 2


@pytest.mark.usefixtures("queued")
def test_changes_wait_while_no_admin_has_an_email(
    client, admin_auth, member_auth, mocker, frozen_month
):
    """With no admin address nothing is sent, and a later task still sends."""
    batch = mocker.patch.object(resend.Batch, "send", return_value={"data": []})
    body = {"change_id": _request_change(client, admin_auth, member_auth)}
    admin = frozen_month.collection(ROSTER_PEOPLE_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{ADMIN_ID}"
    )
    url, jobs = "/roster/tasks/send-changes", {"X-API-Key": JOBS_KEY}
    admin.update({"email": None})
    assert client.post(url, json=body, headers=jobs).status_code == 204
    batch.assert_not_called()
    admin.update({"email": ADMIN_EMAIL})
    assert client.post(url, json=body, headers=jobs).status_code == 204
    batch.assert_called_once()
