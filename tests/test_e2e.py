"""End-to-end tests against a deployed service, skipped unless it is configured.

Run with:
    E2E_BASE_URL=https://... E2E_ROSTER_KEY=... \
        poetry run pytest tests/test_e2e.py

Everything goes through the API, so a run needs no database access.
"""

import os
import time

import pytest
import requests

BASE_URL = os.environ.get("E2E_BASE_URL", "").rstrip("/")
ROSTER_KEY = os.environ.get("E2E_ROSTER_KEY", "")
HEADERS = {"X-API-Key": ROSTER_KEY}
# Cloud Run scales to zero, so the first call of a run pays a cold start.
TIMEOUT = 30

# Nobody has these ids and a new one each minute dodges the hourly limit
PERSON_ID = f"test-roster-{time.strftime('%M')}"
MONTH = "2099-01"

pytestmark = pytest.mark.skipif(
    not (BASE_URL and ROSTER_KEY),
    reason="needs E2E_BASE_URL and E2E_ROSTER_KEY for a deployed service",
)


def _url(path: str) -> str:
    """Build a full URL for a path on the deployed service.

    Args:
        path: Path below the service root, starting with a slash.

    Returns:
        The absolute URL.
    """
    return f"{BASE_URL}{path}"


def _get(path: str, **kwargs) -> requests.Response:
    """GET a path on the deployed service.

    Args:
        path: Path below the service root, starting with a slash.
        **kwargs: Passed through to requests, such as headers.

    Returns:
        The HTTP response.
    """
    return requests.get(_url(path), timeout=TIMEOUT, **kwargs)


def test_ready():
    """The revision boots and reaches real Firestore with real credentials."""
    response = _get("/health/ready")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready"


def test_people_needs_a_key():
    """The roster is not readable without a key."""
    assert _get("/roster/people").status_code == 401


def test_people():
    """The real key resolves and the squadron comes back without any emails."""
    response = _get("/roster/people", headers=HEADERS)
    assert response.status_code == 200, response.text
    people = response.json()["people"]
    assert people
    assert not [person for person in people if "email" in person]


def test_newest_month_opens():
    """The newest month and its grid are readable with the same key."""
    response = _get("/roster/months", headers=HEADERS)
    assert response.status_code == 200, response.text

    newest = response.json()["months"][0]
    grid = _get(f"/roster/months/{newest}/grid", headers=HEADERS)
    assert grid.status_code == 200, grid.text
    assert grid.json()["rows"]


def test_session_required():
    """A signed-in-only route refuses an anonymous caller."""
    assert _get("/roster/auth/me").status_code == 401


def test_a_made_up_code_is_refused():
    """A code request is counted in real Firestore, and a made-up code is refused."""
    response = requests.post(
        _url("/roster/auth/request-code"),
        json={"personId": PERSON_ID},
        headers=HEADERS,
        timeout=TIMEOUT,
    )
    assert response.status_code == 202, response.text

    nonce = response.json()["nonce"]
    assert nonce

    wrong = requests.post(
        _url("/roster/auth/verify-code"),
        json={"nonce": nonce, "code": "000000", "rememberDevice": False},
        headers=HEADERS,
        timeout=TIMEOUT,
    )
    assert wrong.status_code == 401, wrong.text


def test_create_month_needs_a_session():
    """A read key alone cannot open a month."""
    response = requests.post(
        _url("/roster/months"),
        json={"month": MONTH},
        headers=HEADERS,
        timeout=TIMEOUT,
    )
    assert response.status_code == 401, response.text
