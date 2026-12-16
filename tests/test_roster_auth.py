"""Behavioural tests for roster sign-in, against the Firestore emulator."""

# Fixtures shadow their own names by design in pytest.
# pylint: disable=redefined-outer-name

import os
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import pytest
from google.auth import exceptions as google_exceptions

from app.config import (
    API_KEY_HEADER_NAME,
    DATABASE_USERS_COLLECTION,
    JOBS_AUDIENCE,
    JOBS_SERVICE_ACCOUNT,
    ROSTER_CODES_COLLECTION,
    ROSTER_REMEMBER_DEVICE_DAYS,
    ROSTER_SESSION_HOURS,
    SCOPE_STARS,
)
from app.services import api_keys, cloud_tasks
from tests.conftest import ADMIN_EMAIL
from tests.conftest import ADMIN_ID as PERSON_ID
from tests.conftest import HEADERS, JOBS_KEY, MEMBER_ID, deactivate

pytestmark = [
    pytest.mark.skipif(
        "FIRESTORE_EMULATOR_HOST" not in os.environ,
        reason="needs the Firestore emulator: gcloud emulators firestore start",
    ),
    # Every test here wants the seeded key and people, as the old autouse did.
    pytest.mark.usefixtures("seed"),
]


def _request_code(client, person_id: str = PERSON_ID):
    """Ask for a sign-in code.

    Args:
        client: The test client.
        person_id: Who to request a code for.

    Returns:
        The HTTP response.
    """
    return client.post(
        "/roster/auth/request-code",
        json={"personId": person_id},
        headers=HEADERS,
    )


def _code_from(queued) -> str:
    """Pull the six-digit code out of the sign-in task that was queued.

    Args:
        queued: The recorded Cloud Tasks.

    Returns:
        The code as the task would email it.
    """
    _url, body = queued[-1]
    return body["code"]


def test_sign_in_flow(client, queued):
    """Request a code, spend it, read the session back, then close it."""
    response = _request_code(client)
    assert response.status_code == 202
    nonce = response.json()["nonce"]
    assert len(queued) == 1

    verified = client.post(
        "/roster/auth/verify-code",
        headers=HEADERS,
        json={"nonce": nonce, "code": _code_from(queued)},
    )
    assert verified.status_code == 200
    body = verified.json()
    assert body["personId"] == PERSON_ID
    assert body["name"] == "J Doe"
    assert body["role"] == "admin"
    assert body["token"]

    auth = {**HEADERS, "Authorization": f"Bearer {body['token']}"}
    me = client.get("/roster/auth/me", headers=auth)
    assert me.status_code == 200
    assert me.json() == {
        "personId": body["personId"],
        "name": body["name"],
        "role": body["role"],
        "expiresAt": body["expiresAt"],
    }

    assert client.post("/roster/auth/logout", headers=auth).status_code == 202
    assert client.get("/roster/auth/me", headers=auth).status_code == 401


def test_a_leaver_is_signed_out_and_sent_no_code(client, queued, seed, member_auth):
    """Leaving the squadron ends a live session and stops new codes."""
    assert client.get("/roster/auth/me", headers=member_auth).status_code == 200

    deactivate(seed, MEMBER_ID)

    assert client.get("/roster/auth/me", headers=member_auth).status_code == 401
    assert _request_code(client, MEMBER_ID).status_code == 202
    assert not queued


def test_a_code_sent_before_leaving_no_longer_signs_in(client, queued, seed):
    """A code already in someone's inbox must not outlive their posting."""
    nonce = _request_code(client).json()["nonce"]
    deactivate(seed, PERSON_ID)

    response = client.post(
        "/roster/auth/verify-code",
        headers=HEADERS,
        json={"nonce": nonce, "code": _code_from(queued)},
    )

    assert response.status_code == 401


def test_wrong_code_and_wrong_nonce_are_indistinguishable(client, queued):
    """Neither response may hint at which half of the pair was wrong."""
    nonce = _request_code(client).json()["nonce"]
    real_code = _code_from(queued)

    wrong_code = client.post(
        "/roster/auth/verify-code",
        headers=HEADERS,
        json={"nonce": nonce, "code": "000000"},
    )
    wrong_nonce = client.post(
        "/roster/auth/verify-code",
        headers=HEADERS,
        json={"nonce": "deadbeef", "code": real_code},
    )

    assert wrong_code.status_code == wrong_nonce.status_code == 401
    assert wrong_code.json() == wrong_nonce.json()


def test_expired_code_is_refused(client, queued, seed):
    """A code past its expiry is no longer acceptable."""
    nonce = _request_code(client).json()["nonce"]
    code = _code_from(queued)

    # Age the code rather than waiting out its lifetime.
    stale = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    for doc in seed.collection(ROSTER_CODES_COLLECTION).stream():
        doc.reference.update({"expiresAt": stale})

    response = client.post(
        "/roster/auth/verify-code", headers=HEADERS, json={"nonce": nonce, "code": code}
    )
    assert response.status_code == 401


def test_code_is_single_use(client, queued):
    """The second use of a good code is refused."""
    nonce = _request_code(client).json()["nonce"]
    code = _code_from(queued)
    body = {"nonce": nonce, "code": code}

    assert (
        client.post("/roster/auth/verify-code", headers=HEADERS, json=body).status_code
        == 200
    )
    assert (
        client.post("/roster/auth/verify-code", headers=HEADERS, json=body).status_code
        == 401
    )


def test_code_locks_after_five_attempts(client, queued):
    """Five wrong guesses burn the code, even if the sixth guess is right."""
    nonce = _request_code(client).json()["nonce"]
    code = _code_from(queued)

    for _ in range(5):
        wrong = client.post(
            "/roster/auth/verify-code",
            headers=HEADERS,
            json={"nonce": nonce, "code": "000000"},
        )
        assert wrong.status_code == 401

    response = client.post(
        "/roster/auth/verify-code", headers=HEADERS, json={"nonce": nonce, "code": code}
    )
    assert response.status_code == 401


def test_unknown_person_still_gets_a_nonce(client, queued):
    """202 either way, or this endpoint enumerates the squadron."""
    response = _request_code(client, person_id="p-does-not-exist")
    assert response.status_code == 202
    assert response.json()["nonce"]
    assert not queued


def test_a_path_like_person_id_still_gets_a_nonce(client, queued):
    """A slash must not reach Firestore as a document id and 500."""
    response = _request_code(client, person_id="a/b")
    assert response.status_code == 202
    assert response.json()["nonce"]
    assert not queued


def test_a_failed_queue_still_gets_a_nonce(client, mocker):
    """Cloud Tasks falling over must not turn 202 into 500."""
    mocker.patch(
        "app.services.cloud_tasks._enqueue", side_effect=RuntimeError("queue is down")
    )
    response = _request_code(client)
    assert response.status_code == 202
    assert response.json()["nonce"]


@pytest.mark.usefixtures("sent")
def test_fourth_code_request_in_an_hour_is_refused(client):
    """Three an hour per person, then 429."""
    for _ in range(3):
        assert _request_code(client).status_code == 202

    assert _request_code(client).status_code == 429


def test_request_code_rejects_a_stars_key(client, seed, queued):
    """A key scoped for STARS must not reach the roster."""
    seed.collection(DATABASE_USERS_COLLECTION).document("stars-key").set(
        {
            "name": "stars",
            "api_key": api_keys.hash_api_key("test-stars-key"),
            "scopes": ["stars"],
        }
    )

    response = client.post(
        "/roster/auth/request-code",
        json={"personId": PERSON_ID},
        headers={"X-API-Key": "test-stars-key"},
    )
    assert response.status_code == 403
    assert not queued


@pytest.mark.parametrize(
    "remember_device,expected_days", [(False, 0), (True, ROSTER_REMEMBER_DEVICE_DAYS)]
)
def test_remember_device_sets_the_session_lifetime(
    client, queued, remember_device, expected_days
):
    """Twelve hours by default, thirty days when the device is remembered."""
    nonce = _request_code(client).json()["nonce"]
    body = client.post(
        "/roster/auth/verify-code",
        headers=HEADERS,
        json={
            "nonce": nonce,
            "code": _code_from(queued),
            "rememberDevice": remember_device,
        },
    ).json()

    lifetime = datetime.fromisoformat(body["expiresAt"]) - datetime.now(UTC)
    expected = (
        timedelta(days=expected_days)
        if expected_days
        else timedelta(hours=ROSTER_SESSION_HOURS)
    )
    assert expected - timedelta(minutes=1) < lifetime <= expected


def test_stars_key_still_reaches_the_stars_routes(client, seed):
    """The scope check must not lock the existing notification service out."""
    seed.collection(DATABASE_USERS_COLLECTION).document("stars-key").set(
        {
            "name": "661VGS",
            "api_key": api_keys.hash_api_key("test-stars-key"),
            "scopes": [SCOPE_STARS],
        }
    )

    allowed = client.get("/", headers={"X-API-Key": "test-stars-key"})
    assert allowed.status_code == 200

    refused = client.get("/", headers=HEADERS)
    assert refused.status_code == 403


def test_key_with_no_scopes_is_refused(client, seed):
    """Every key must say what it is allowed to do."""
    seed.collection(DATABASE_USERS_COLLECTION).document("legacy-key").set(
        {"name": "legacy", "api_key": api_keys.hash_api_key("legacy-key")}
    )

    response = client.get("/", headers={"X-API-Key": "legacy-key"})
    assert response.status_code == 401


def test_jobs_sign_in_with_a_google_token_from_our_own_account(client, mocker):
    """Scheduled jobs and queued tasks show a Google token rather than a key."""
    verify = mocker.patch(
        "app.security.id_token.verify_oauth2_token",
        return_value={"email": JOBS_SERVICE_ACCOUNT, "email_verified": True},
    )
    bearer = {"Authorization": "Bearer google-token"}

    assert client.get("/", headers=bearer).status_code == 200
    assert verify.call_args.args[2] == JOBS_AUDIENCE

    verify.return_value = {"email": "someone@example.com", "email_verified": True}
    assert client.get("/", headers=bearer).status_code == 401

    verify.side_effect = ValueError("Token expired")
    assert client.get("/", headers=bearer).status_code == 401

    verify.side_effect = google_exceptions.TransportError("Google is down")
    assert client.get("/", headers=bearer).status_code == 503

    # Roster routes still want their key and never ask Google
    calls = verify.call_count
    assert client.get("/roster/months", headers=bearer).status_code == 401
    assert verify.call_count == calls


def test_queued_tasks_carry_a_google_token_and_no_key(mocker):
    """Queued tasks sign in as the jobs account and never carry an API key."""
    # Build the real task but hand it to a pretend Google
    mocker.stop(cloud_tasks._enqueue)  # pylint: disable=protected-access
    tasks_client = mocker.patch("app.services.cloud_tasks._client").return_value

    cloud_tasks.enqueue_signin_code("123456", "code-key")

    task = tasks_client.create_task.call_args.kwargs["request"]["task"]
    assert task["http_request"]["oidc_token"] == {
        "service_account_email": JOBS_SERVICE_ACCOUNT,
        "audience": JOBS_AUDIENCE,
    }
    assert API_KEY_HEADER_NAME not in task["http_request"]["headers"]


def test_send_code_task_emails_only_a_real_code_to_its_owner(
    client, seed, sent, queued
):
    """Only the real code reaches its owner, and only with the jobs key."""
    seed.collection(DATABASE_USERS_COLLECTION).document("stars-key").set(
        {
            "name": "stars",
            "api_key": api_keys.hash_api_key("test-stars-key"),
            "scopes": [SCOPE_STARS],
        }
    )
    nonce = _request_code(client).json()["nonce"]
    url, body = queued[-1]
    wrong_code = f"{(int(body['code']) + 1) % 1_000_000:06d}"
    record = seed.collection(ROSTER_CODES_COLLECTION).document(body["key"])

    def replay(task_body: dict, headers: dict | None = None) -> int:
        """Send the email task as the queue would, with the jobs key by default."""
        headers = headers or {"X-API-Key": JOBS_KEY}
        return client.post(
            urlparse(url).path, json=task_body, headers=headers
        ).status_code

    assert replay(body, HEADERS) == 403
    assert replay(body, {"X-API-Key": "test-stars-key"}) == 403
    assert replay({**body, "email": "someone@example.com"}) == 422
    assert replay({**body, "key": "0" * 64}) == 204
    # A wrong code is a guess, so it counts towards the five-guess lockout.
    assert replay({**body, "code": wrong_code}) == 204
    assert record.get().to_dict()["attempts"] == 1
    assert sent.call_count == 0

    assert replay(body) == 204
    params, options = sent.call_args[0]
    assert params["to"] == [ADMIN_EMAIL]
    assert body["code"] in params["text"]
    assert options == {"idempotency_key": f"signin-code/{body['key']}"}

    sent.side_effect = RuntimeError("resend is down")
    assert replay(body) == 502
    sent.side_effect = None

    # Once the code is spent, a late retry must not email it again.
    verified = client.post(
        "/roster/auth/verify-code",
        headers=HEADERS,
        json={"nonce": nonce, "code": body["code"]},
    )
    assert verified.status_code == 200
    calls = sent.call_count
    assert replay(body) == 204
    assert sent.call_count == calls
