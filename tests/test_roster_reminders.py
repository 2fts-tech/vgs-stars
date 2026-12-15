"""Behavioural tests for the reminder job Cloud Scheduler calls each day."""

# pylint: disable=redefined-outer-name  # pytest fixtures shadow their own names

import os
from datetime import date, timedelta
from urllib.parse import urlparse

import pytest
import resend

from app.config import (
    ROSTER_AVAILABILITY_COLLECTION,
    ROSTER_COURSES_COLLECTION,
    ROSTER_MONTHS_COLLECTION,
    ROSTER_PEOPLE_COLLECTION,
    STARS_ORG_UNIT_ID,
)
from app.models.stars import Auth, Currency
from app.services import roster_months, stars_client
from tests.conftest import (
    ADMIN_EMAIL,
    ADMIN_ID,
    ADMIN_NAME,
    HEADERS,
    JOBS_KEY,
    MEMBER_ID,
    MEMBER_NAME,
)

pytestmark = pytest.mark.skipif(
    "FIRESTORE_EMULATOR_HOST" not in os.environ,
    reason="needs the Firestore emulator: gcloud emulators firestore start",
)

MONTH = "2027-03"
DATES = ["2027-03-06", "2027-03-07"]
TODAY = date(2027, 2, 1)
JOBS = {"X-API-Key": JOBS_KEY}


@pytest.fixture
def freeze_in(seed, mocker):
    """Open a month freezing some days after TODAY, the admin answered, the member not.

    Returns:
        A function taking the days left until the freeze.
    """
    mocker.patch.object(roster_months, "uk_today", return_value=TODAY)
    # TBC is an answer, so the admin must never be reminded.
    entry = {
        "status": "TBC",
        "updatedBy": ADMIN_ID,
        "updatedByName": ADMIN_NAME,
        "updatedAt": "2027-01-01T00:00:00+00:00",
    }
    seed.collection(ROSTER_AVAILABILITY_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{MONTH}:{ADMIN_ID}"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": MONTH,
            "personId": ADMIN_ID,
            "entries": {day: entry for day in DATES},
            "pending": {},
        }
    )

    def _open(days_left: int) -> None:
        seed.collection(ROSTER_MONTHS_COLLECTION).document(
            f"{STARS_ORG_UNIT_ID}:{MONTH}"
        ).set(
            {
                "squadronId": STARS_ORG_UNIT_ID,
                "month": MONTH,
                "dates": DATES,
                "freezeAt": (TODAY + timedelta(days=days_left)).isoformat(),
            }
        )

    return _open


@pytest.fixture
def batch(mocker):
    """Record the Resend batch call instead of sending it."""
    return mocker.patch.object(resend.Batch, "send", return_value={"data": []})


def _run(client) -> dict:
    """Call the job as Cloud Scheduler does.

    Args:
        client: The test client.

    Returns:
        The job's answer.
    """
    response = client.post("/roster/tasks/reminders", headers=JOBS)
    assert response.status_code == 200, response.text
    return response.json()


def test_a_reminder_day_emails_only_people_with_blanks(client, freeze_in, batch):
    """TODAY is a reminder day, and only the member left dates blank."""
    freeze_in(6)

    body = _run(client)

    assert body == {"reminders": [MEMBER_ID], "adminSummaries": []}
    emails, options = batch.call_args.args
    assert [email["to"] for email in emails] == [["arae@example.com"]]
    assert "You have 2 dates" in emails[0]["text"]
    assert "March: Sat 6, Sun 7 Mar. Freezes Sun 7 Feb, in 6 days." in emails[0]["text"]
    assert options == {
        "idempotency_key": f"batch-roster-reminders/{TODAY}/0",
        "batch_validation": "permissive",
    }


def test_no_one_is_reminded_between_reminder_days(client, freeze_in, batch, mocker):
    """The day after a reminder day sends nothing, whatever the freeze date."""
    freeze_in(5)
    mocker.patch.object(roster_months, "uk_today", return_value=TODAY + timedelta(1))

    assert _run(client)["reminders"] == []
    batch.assert_not_called()


def test_freeze_day_emails_the_admins_and_nobody_else(client, freeze_in, batch):
    """On the freeze date the job stops nagging and tells the admins who is missing."""
    freeze_in(0)

    body = _run(client)

    assert body["reminders"] == []
    assert body["adminSummaries"] == [{"title": "March", "personIds": [MEMBER_ID]}]
    emails, _ = batch.call_args.args
    assert [email["to"] for email in emails] == [[ADMIN_EMAIL]]
    assert MEMBER_NAME in emails[0]["text"]


def test_a_month_already_frozen_is_left_alone(client, freeze_in, batch):
    """The first run after deploy must not fire for old months."""
    freeze_in(-3)

    body = _run(client)

    assert body["reminders"] == []
    assert body["adminSummaries"] == []
    batch.assert_not_called()


def test_two_open_months_send_one_email_each(client, seed, freeze_in, batch):
    """Several open months must never multiply the emails a person gets."""
    freeze_in(6)
    seed.collection(ROSTER_MONTHS_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:2027-04"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": "2027-04",
            "dates": ["2027-04-03"],
            "freezeAt": (TODAY + timedelta(days=30)).isoformat(),
        }
    )

    body = _run(client)

    assert sorted(body["reminders"]) == sorted([ADMIN_ID, MEMBER_ID])
    emails, _ = batch.call_args.args
    assert sorted(email["to"][0] for email in emails) == sorted(
        [ADMIN_EMAIL, "arae@example.com"]
    )
    member = next(e for e in emails if e["to"] == ["arae@example.com"])
    assert "March: Sat 6, Sun 7 Mar." in member["text"]
    assert "April: Sat 3 Apr." in member["text"]


def test_a_course_freeze_day_emails_the_admins(client, seed, freeze_in, batch):
    """A course gets the same freeze-day summary as a month."""
    freeze_in(-3)
    seed.collection(ROSTER_COURSES_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:spring"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "courseId": "spring",
            "title": "Spring course",
            "dates": ["2027-03-20"],
            "freezeAt": TODAY.isoformat(),
        }
    )

    body = _run(client)

    summary = body["adminSummaries"][0]
    assert summary["title"] == "Spring course"
    assert sorted(summary["personIds"]) == sorted([ADMIN_ID, MEMBER_ID])
    emails, _ = batch.call_args.args
    assert [email["to"] for email in emails] == [[ADMIN_EMAIL]]
    assert "Spring course" in emails[0]["text"]


def test_a_course_skips_dates_its_month_has_frozen(client, seed, freeze_in, batch):
    """A date the month froze needs an admin, so the course must not chase it."""
    freeze_in(-3)
    seed.collection(ROSTER_COURSES_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:spring"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "courseId": "spring",
            "title": "Spring course",
            "dates": [DATES[0], "2027-04-17"],
            "freezeAt": (TODAY + timedelta(days=6)).isoformat(),
        }
    )

    _run(client)

    emails, _ = batch.call_args.args
    member = next(e for e in emails if e["to"] == ["arae@example.com"])
    assert "Spring course: Sat 17 Apr." in member["text"]


def test_a_change_awaiting_an_admin_counts_as_answered(client, seed, freeze_in, batch):
    """Someone who answered after the freeze is waiting on an admin, not blank."""
    freeze_in(0)
    pending = {"changeId": "c1", "toStatus": "TBC"}
    seed.collection(ROSTER_AVAILABILITY_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{MONTH}:{MEMBER_ID}"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": MONTH,
            "personId": MEMBER_ID,
            "entries": {},
            "pending": {day: pending for day in DATES},
        }
    )

    assert _run(client)["adminSummaries"] == []
    batch.assert_not_called()


def _replay(client, task: tuple[str, dict]) -> None:
    """Run a queued task as Cloud Tasks would once its wait is over.

    Args:
        client: The test client.
        task: The queued ``(url, body)``.
    """
    url, body = task
    response = client.post(urlparse(url).path, json=body, headers=JOBS)
    assert response.status_code == 204, response.text


def test_opening_a_month_emails_everyone_with_blanks(
    client, admin_auth, queued, batch, mocker
):
    """A new month must not wait for the next reminder day to reach users."""
    mocker.patch.object(roster_months, "uk_today", return_value=TODAY)
    client.post("/roster/months", json={"month": MONTH}, headers=admin_auth)

    _replay(client, queued[-1])

    emails, options = batch.call_args.args
    assert "arae@example.com" in [email["to"][0] for email in emails]
    assert options["idempotency_key"].startswith(f"batch-roster-opened/{MONTH}/")


def test_only_the_newest_opening_sends(client, admin_auth, queued, batch, mocker):
    """A month and a course opened together must reach users as one email."""
    mocker.patch.object(roster_months, "uk_today", return_value=TODAY)
    client.post("/roster/months", json={"month": MONTH}, headers=admin_auth)
    client.post(
        "/roster/courses",
        json={"title": "Spring course", "dates": ["2027-04-17"]},
        headers=admin_auth,
    )
    month_task, course_task = queued[-2:]

    _replay(client, month_task)
    batch.assert_not_called()
    _replay(client, course_task)

    emails, _ = batch.call_args.args
    member = next(e for e in emails if e["to"] == ["arae@example.com"])
    assert "March:" in member["text"]
    assert "Spring course: Sat 17 Apr." in member["text"]


def test_bringing_a_month_back_sends_one_email(
    client, admin_auth, queued, batch, mocker
):
    """Removing and restoring a month inside the wait must not email twice."""
    mocker.patch.object(roster_months, "uk_today", return_value=TODAY)
    client.post("/roster/months", json={"month": MONTH}, headers=admin_auth)
    client.delete(f"/roster/months/{MONTH}", headers=admin_auth)
    client.post("/roster/months", json={"month": MONTH}, headers=admin_auth)
    first, second = queued[-2:]

    # The first opening stands down for the second
    _replay(client, first)
    batch.assert_not_called()
    _replay(client, second)

    batch.assert_called_once()


@pytest.mark.parametrize(
    ("days_later", "reminded"), [(0, False), (2, False), (3, True)]
)
def test_reminders_count_from_the_newest_opening(
    client, seed, freeze_in, batch, mocker, days_later, reminded
):
    """The 3 days restart when something opens, not on a day shared by everyone."""
    freeze_in(10)
    # Open a day late so the old reminder days would get this wrong
    opened = TODAY + timedelta(days=1)
    seed.collection(ROSTER_MONTHS_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{MONTH}"
    ).update({"openedAt": f"{opened}T10:00:00+00:00"})
    mocker.patch.object(
        roster_months, "uk_today", return_value=opened + timedelta(days=days_later)
    )

    assert (MEMBER_ID in _run(client)["reminders"]) is reminded


def test_a_tbc_check_in_emails_once_on_its_day(client, seed, freeze_in, batch, mocker):
    """A TBC with a check-by date sends one nudge that morning and never again."""
    freeze_in(30)
    check_day = TODAY + timedelta(days=1)
    entry = {
        "status": "TBC",
        "comment": "<b>Shift</b>",
        "checkBy": check_day.isoformat(),
        "updatedBy": MEMBER_ID,
        "updatedByName": MEMBER_NAME,
        "updatedAt": "2027-01-01T00:00:00+00:00",
    }
    seed.collection(ROSTER_AVAILABILITY_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{MONTH}:{MEMBER_ID}"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": MONTH,
            "personId": MEMBER_ID,
            "entries": {day: entry for day in DATES},
            # Sunday waits on an admin so only Saturday needs chasing
            "pending": {DATES[1]: {"changeId": "c1", "toStatus": "Y"}},
        }
    )
    mocker.patch.object(roster_months, "uk_today", return_value=check_day)

    _run(client)

    # The admin's TBC has no reminder date so only the user hears about it
    emails, _ = batch.call_args.args
    assert [email["to"] for email in emails] == [["arae@example.com"]]
    assert emails[0]["subject"] == "VGS Roster: Don't forget your TBC dates"
    assert "Don't forget your TBC dates: Sat 6 Mar." in emails[0]["text"]
    assert "&lt;b&gt;Shift&lt;/b&gt;" in emails[0]["html"]

    batch.reset_mock()
    mocker.patch.object(
        roster_months, "uk_today", return_value=check_day + timedelta(1)
    )
    _run(client)
    batch.assert_not_called()


def _say(seed, person_id: str, answers: dict[str, str]) -> None:
    """Seed one person's answers for dates in one month.

    Args:
        seed: The emulator client.
        person_id: Whose answers they are.
        answers: Each ISO date and its answer.
    """
    month = next(iter(answers))[:7]
    seed.collection(ROSTER_AVAILABILITY_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{month}:{person_id}"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": month,
            "personId": person_id,
            "entries": {
                day: {
                    "status": status,
                    "updatedBy": person_id,
                    "updatedByName": person_id,
                    "updatedAt": "2027-01-01T00:00:00+00:00",
                }
                for day, status in answers.items()
            },
            "pending": {},
        }
    )


def _auth(person_id: str, name: str, expiry: str) -> Auth:
    """Build a 2 FTS auth as STARS returns it.

    Args:
        person_id: Who holds it.
        name: Its STARS name, code first.
        expiry: When it runs out, as an ISO date.

    Returns:
        The auth.
    """
    return Auth.model_validate(
        {
            "id": 1,
            "mapId": 1,
            "mapName": name,
            "state": "Current",
            "currencyState": "Current",
            "mapLevel": "Aircrew",
            "resourceId": person_id,
            "resourceName": person_id,
            "orgUnitId": 1,
            "orgUnit": "2 FTS",
            "expiry": expiry,
        }
    )


def test_wednesday_tells_attending_ds_de_who_needs_checks(
    client, seed, freeze_in, batch, mocker
):
    """Only DS/DE with a Y hear about it, and only attendees are listed."""
    freeze_in(20)
    mocker.patch.object(roster_months, "uk_today", return_value=date(2027, 3, 3))
    people = seed.collection(ROSTER_PEOPLE_COLLECTION)
    for person_id, name in [("p-3", "{Grnd} <b>Fox</b>"), ("p-4", "[U/T] Nope")]:
        people.document(f"{STARS_ORG_UNIT_ID}:{person_id}").set(
            {"squadronId": STARS_ORG_UNIT_ID, "personId": person_id, "name": name}
        )
    _say(seed, ADMIN_ID, {"2027-03-06": "Y"})
    _say(seed, MEMBER_ID, {"2027-03-06": "N", "2027-03-07": "Y"})
    _say(seed, "p-3", {"2027-03-06": "Y"})
    _say(seed, "p-4", {"2027-03-06": "N"})
    red_fly = Currency(id=23225, name="VGS Current to Fly", state="red")
    mocker.patch.object(
        stars_client,
        "get_currencies",
        return_value={
            ADMIN_ID: [
                Currency(id=20417, name="FSC / FLAC", state="green"),
                Currency(id=23225, name="Fly", state="amber", expiry=date(2027, 3, 10)),
                Currency(id=19958, name="90", state="green", expiry=date(2027, 3, 15)),
            ],
            MEMBER_ID: [
                red_fly,
                Currency(id=20417, name="FSC / FLAC", state="red"),
                Currency(id=5916, name="Medical", state="red"),
                Currency(id=19958, name="90", state="red", expiry=date(2027, 2, 1)),
            ],
            "p-3": [red_fly, Currency(id=1081, name="QAB", state="red")],
            "p-4": [red_fly],
        },
    )
    mocker.patch.object(
        stars_client,
        "get_expiring_auths_by_date",
        return_value=[
            _auth(MEMBER_ID, "AFS01 A/crew auth'd", "2027-03-12"),
            _auth(ADMIN_ID, "AFS01 A/crew auth'd", "2027-03-15"),
            _auth(MEMBER_ID, "AM002 SYE Gnd handling", "2027-01-01"),
        ],
    )

    _run(client)

    emails, options = batch.call_args.args
    assert options["idempotency_key"] == "batch-roster-weekend-checks/2027-03-06/0"
    assert [email["to"] for email in emails] == [[ADMIN_EMAIL]]
    email = emails[0]
    assert email["subject"] == "VGS Roster: Auth/Currency Checks for 6/7 Mar"
    assert "3 people are attending this weekend. 3 of them" in email["text"]
    assert f"VGS Current to Fly: expired {MEMBER_NAME}; due J Doe 10 Mar." in (
        email["text"]
    )
    assert f"90 Day Check: expired {MEMBER_NAME} 1 Feb." in email["text"]
    assert (
        "Current to Service Aircraft: expired {Grnd} <b>Fox</b>; "
        f"due {MEMBER_NAME} 12 Mar." in email["text"]
    )
    assert "{Grnd} &lt;b&gt;Fox&lt;/b&gt;" in email["html"]
    for left_out in ("<b>Fox", "Medical", "AM002", "Nope"):
        assert left_out not in email["html"]


@pytest.mark.usefixtures("batch")
def test_weekend_checks_wait_for_wednesday(client, seed, freeze_in, mocker):
    """A Thursday run never looks at anyone's checks."""
    freeze_in(20)
    mocker.patch.object(roster_months, "uk_today", return_value=date(2027, 3, 4))
    _say(seed, ADMIN_ID, {"2027-03-06": "Y"})
    currencies = mocker.patch.object(stars_client, "get_currencies")

    _run(client)

    currencies.assert_not_called()


def test_a_stars_outage_still_sends_reminders_then_retries(
    client, seed, freeze_in, batch, mocker
):
    """The freeze-day email goes out and the run fails so the checks try again."""
    freeze_in(30)
    mocker.patch.object(roster_months, "uk_today", return_value=date(2027, 3, 3))
    _say(seed, MEMBER_ID, {"2027-03-06": "Y"})
    mocker.patch.object(
        stars_client, "get_currencies", side_effect=stars_client.StarsAPIError
    )

    response = client.post("/roster/tasks/reminders", headers=JOBS)

    assert response.status_code == 502
    emails, _ = batch.call_args.args
    assert [email["to"] for email in emails] == [[ADMIN_EMAIL]]
    assert emails[0]["subject"] == "VGS Roster: A roster has frozen with gaps"


@pytest.mark.usefixtures("seed")
def test_only_the_jobs_key_can_run_it(client):
    """The dashboard's read key must not reach a background job."""
    response = client.post("/roster/tasks/reminders", headers=HEADERS)

    assert response.status_code == 403
