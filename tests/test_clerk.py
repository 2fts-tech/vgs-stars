"""Tests for EAGLE sign-in: Clerk tokens and linking them to STARS people."""

# Fixtures shadow their own names by design in pytest.
# pylint: disable=redefined-outer-name

import io
import json
import time
import urllib.error

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from app import security
from app.config import (
    CLERK_AUDIENCE,
    CLERK_ISSUER,
    IDENTITY_LINKS_COLLECTION,
    ROSTER_PEOPLE_COLLECTION,
)
from app.main import app
from app.models.identity import Principal
from app.services import identity
from tests.conftest import needs_emulator

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = "test-kid"


def _jwks() -> bytes:
    """The key set Clerk would publish, holding only the test key."""
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
    return json.dumps({"keys": [{**public, "kid": KID, "use": "sig"}]}).encode()


def clerk_token(key=KEY, algorithm="RS256", drop=(), **claims) -> str:
    """Sign a token shaped like the EAGLE Clerk JWT template.

    Args:
        key: Signing key; the published one unless given.
        algorithm: JWT algorithm.
        drop: Standard claims to leave out.
        **claims: Claims to add or override.

    Returns:
        The encoded token.
    """
    now = int(time.time())
    body = {
        "iss": CLERK_ISSUER,
        "aud": CLERK_AUDIENCE,
        "sub": "user_abc",
        "iat": now,
        "exp": now + 60,
        "email": "jdoe@example.com",
        "email_verified": True,
        **claims,
    }
    for name in drop:
        body.pop(name)
    return jwt.encode(body, key, algorithm=algorithm, headers={"kid": KID})


@pytest.fixture
def jwks(mocker):
    """Serve the test key set at Clerk's JWKS address, counting fetches.

    Returns:
        The patched HTTP open, so a test can count or break fetches.
    """
    mocker.patch.object(security, "_clerk_keys", security.new_clerk_key_client())
    return mocker.patch(
        "urllib.request.OpenerDirector.open",
        side_effect=lambda *_a, **_k: io.BytesIO(_jwks()),
    )


async def _verify(token: str | None) -> dict:
    """Run the dependency as FastAPI would for this Authorization header."""
    credentials = (
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        if token
        else None
    )
    return await security.verify_clerk_token(credentials)


@pytest.mark.asyncio
@pytest.mark.usefixtures("jwks")
async def test_good_token_gives_claims():
    """A token signed by Clerk for EAGLE is accepted and its claims returned."""
    claims = await _verify(clerk_token())

    assert claims["sub"] == "user_abc"
    assert claims["email"] == "jdoe@example.com"


@pytest.mark.asyncio
async def test_keys_are_fetched_once(jwks):
    """The signing keys are cached, so later requests make no network call."""
    await _verify(clerk_token())
    await _verify(clerk_token(sub="user_other"))

    assert jwks.call_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("jwks")
@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: clerk_token(iss="https://evil.example.com"), id="iss"),
        pytest.param(lambda: clerk_token(aud="some-other-app"), id="aud"),
        pytest.param(lambda: clerk_token(exp=int(time.time()) - 60), id="expired"),
        pytest.param(lambda: clerk_token(key=OTHER_KEY), id="bad-signature"),
        pytest.param(lambda: clerk_token(drop=("sub",)), id="no-sub"),
        pytest.param(lambda: clerk_token(drop=("exp",)), id="no-exp"),
        pytest.param(
            lambda: clerk_token(
                key="a-shared-secret-at-least-32-bytes-long", algorithm="HS256"
            ),
            id="hs256",
        ),
        pytest.param(lambda: "not-a-jwt", id="garbage"),
    ],
)
async def test_bad_token_is_401(token):
    """Wrong issuer, audience, expiry or signature is refused as unauthorised."""
    with pytest.raises(HTTPException) as refused:
        await _verify(token())

    assert refused.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.usefixtures("jwks")
async def test_missing_token_is_401():
    """No Authorization header at all is refused."""
    with pytest.raises(HTTPException) as refused:
        await _verify(None)

    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_unreachable_keys_is_503(jwks):
    """If Clerk's keys can't be fetched the caller is told to retry, not refused."""
    jwks.side_effect = urllib.error.URLError("down")

    with pytest.raises(HTTPException) as refused:
        await _verify(clerk_token())

    assert refused.value.status_code == 503


# -- Linking to STARS people -------------------------------------------------


def add_person(store, unit_id: str, person_id: str, **fields) -> None:
    """Seed a synced person, active and a member unless told otherwise."""
    store.collection(ROSTER_PEOPLE_COLLECTION).document(f"{unit_id}:{person_id}").set(
        {
            "squadronId": unit_id,
            "personId": person_id,
            "name": f"Person {person_id}",
            "email": f"{person_id}@example.com",
            "role": "member",
            **fields,
        }
    )


def link_doc(store, sub: str = "user_abc") -> dict | None:
    """Read a stored link, if there is one."""
    return (
        store.collection(IDENTITY_LINKS_COLLECTION)
        .document(f"clerk:{sub}")
        .get()
        .to_dict()
    )


async def _principal(token: str):
    """Resolve a token all the way to a Principal, as a winch route would."""
    return await security.require_principal(await _verify(token))


async def _refusal(token: str) -> HTTPException:
    """The HTTPException a token is refused with."""
    with pytest.raises(HTTPException) as refused:
        await _principal(token)
    return refused.value


@needs_emulator
@pytest.mark.asyncio
@pytest.mark.usefixtures("jwks")
async def test_first_sign_in_links_by_email(store):
    """A verified email matching one person links the account to them."""
    add_person(
        store, "661", "p-1", email="jdoe@example.com", name="J Doe", role="admin"
    )
    add_person(store, "661", "p-2")

    principal = await _principal(clerk_token(email=" JDoe@Example.COM"))

    assert principal == Principal(
        person_id="p-1", name="J Doe", home_unit_id="661", is_admin=True
    )
    link = link_doc(store)
    assert link["personId"] == "p-1"
    assert link["unitId"] == "661"
    assert link["linkedBy"] == "email"
    assert link["linkedAt"] is not None


@needs_emulator
@pytest.mark.asyncio
@pytest.mark.usefixtures("jwks")
async def test_later_sign_in_uses_the_link(store):
    """Once linked, the email no longer matters: the saved link decides."""
    add_person(store, "661", "p-1", email="jdoe@example.com")
    await _principal(clerk_token())

    principal = await _principal(
        clerk_token(email="someone-else@example.com", email_verified=False)
    )

    assert principal.person_id == "p-1"


@needs_emulator
@pytest.mark.asyncio
@pytest.mark.usefixtures("jwks")
async def test_principal_reflects_the_person_now(store):
    """A demotion or rename bites at once, since the person is read every time."""
    add_person(store, "661", "p-1", email="jdoe@example.com", role="admin")
    await _principal(clerk_token())
    add_person(store, "661", "p-1", email="jdoe@example.com", name="J Smith")

    principal = await _principal(clerk_token())

    assert principal.name == "J Smith"
    assert not principal.is_admin


@needs_emulator
@pytest.mark.asyncio
@pytest.mark.usefixtures("jwks")
@pytest.mark.parametrize(
    "people, claims",
    [
        pytest.param([("661", "p-1", {"email": "x@example.com"})], {}, id="no-match"),
        pytest.param(
            [("661", "p-1", {"email": "jdoe@example.com"})],
            {"email_verified": False},
            id="unverified",
        ),
        pytest.param(
            [("661", "p-1", {"email": "jdoe@example.com"})],
            {"email_verified": "true"},
            id="verified-not-boolean",
        ),
        pytest.param(
            [("661", "p-1", {"email": "jdoe@example.com"})],
            {"email": None},
            id="no-email",
        ),
        pytest.param(
            [
                ("661", "p-1", {"email": "jdoe@example.com"}),
                ("662", "p-2", {"email": "jdoe@example.com"}),
            ],
            {},
            id="two-people",
        ),
        pytest.param(
            [
                ("661", "p-1", {"email": "jdoe@example.com"}),
                ("662", "p-1", {"email": "jdoe@example.com"}),
            ],
            {},
            id="same-person-two-units",
        ),
        pytest.param(
            [("661", "p-1", {"email": "jdoe@example.com", "isActive": False})],
            {},
            id="inactive",
        ),
    ],
)
async def test_unlinkable_account_is_refused(store, people, claims):
    """No match, several, or an unverified email gives identity_unlinked."""
    for unit_id, person_id, fields in people:
        add_person(store, unit_id, person_id, **fields)

    refused = await _refusal(clerk_token(**claims))

    assert refused.status_code == 403
    assert refused.detail["code"] == "identity_unlinked"
    assert link_doc(store) is None


@needs_emulator
@pytest.mark.asyncio
@pytest.mark.usefixtures("jwks")
async def test_leaver_is_relinked_by_email(store):
    """A linked person who has moved squadron is matched again by email."""
    add_person(store, "661", "p-1", email="jdoe@example.com")
    await _principal(clerk_token())
    add_person(store, "661", "p-1", isActive=False)
    add_person(store, "662", "p-1", email="jdoe@example.com")

    principal = await _principal(clerk_token())

    assert principal.home_unit_id == "662"
    assert link_doc(store)["unitId"] == "662"


@needs_emulator
@pytest.mark.asyncio
@pytest.mark.usefixtures("jwks")
async def test_leaver_with_no_match_is_refused(store):
    """A linked person who has left, with no new match, is refused."""
    add_person(store, "661", "p-1", email="jdoe@example.com")
    await _principal(clerk_token())
    add_person(store, "661", "p-1", isActive=False)

    refused = await _refusal(clerk_token())

    assert refused.detail["code"] == "identity_unlinked"


# -- Admins linking by hand ----------------------------------------------------


def _link_by_hand(client, token: str | None, unit_id: str = "661", **body):
    """POST a hand link as EAGLE would."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post(
        f"/units/{unit_id}/links",
        json={"clerkSub": "user_new", "personId": "p-2", **body},
        headers=headers,
    )


@pytest.fixture
def admin_token(store):
    """A Clerk token for an admin of 661, with a member p-2 to link."""
    add_person(store, "661", "p-1", email="jdoe@example.com", role="admin")
    add_person(store, "661", "p-2", email="nomatch@example.com")
    return clerk_token()


@needs_emulator
@pytest.mark.usefixtures("jwks")
def test_admin_links_own_person(client, store, admin_token):
    """An admin links a Clerk account to someone in their unit, and it sticks."""
    response = _link_by_hand(client, admin_token)

    assert response.status_code == 201
    body = response.json()
    assert body["personId"] == "p-2"
    assert body["unitId"] == "661"
    assert body["linkedBy"] == "p-1"
    link = link_doc(store, "user_new")
    assert link["personId"] == "p-2"
    assert link["linkedBy"] == "p-1"

    # Their sign-in now resolves (as a member, so refused here) though no email matches
    me = client.post(
        "/units/661/links",
        json={"clerkSub": "user_x", "personId": "p-1"},
        headers={
            "Authorization": f"Bearer {clerk_token(sub='user_new', email='a@b.c')}"
        },
    )
    assert me.json()["detail"]["code"] == "not_unit_admin"


@needs_emulator
@pytest.mark.usefixtures("jwks")
def test_admin_can_replace_a_link(client, store, admin_token):
    """A wrong link is put right by linking again."""
    _link_by_hand(client, admin_token)
    add_person(store, "661", "p-3")

    response = _link_by_hand(client, admin_token, personId="p-3")

    assert response.status_code == 201
    assert link_doc(store, "user_new")["personId"] == "p-3"


@needs_emulator
@pytest.mark.usefixtures("jwks")
def test_member_cannot_link(client, store):
    """Someone without the admin role is refused."""
    add_person(store, "661", "p-1", email="jdoe@example.com")
    add_person(store, "661", "p-2")

    response = _link_by_hand(client, clerk_token())

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "not_unit_admin"
    assert link_doc(store, "user_new") is None


@needs_emulator
@pytest.mark.usefixtures("jwks")
def test_admin_cannot_link_in_another_unit(client, store, admin_token):
    """An admin of 661 can't act on 662, even for a real 662 person."""
    add_person(store, "662", "p-9")

    response = _link_by_hand(client, admin_token, unit_id="662", personId="p-9")

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "not_unit_admin"
    assert link_doc(store, "user_new") is None


@needs_emulator
@pytest.mark.usefixtures("jwks")
@pytest.mark.parametrize("person_id", ["p-9", "p-left"])
def test_admin_cannot_link_someone_not_in_unit(client, store, admin_token, person_id):
    """A person from another unit, or one who has left, can't be linked."""
    add_person(store, "662", "p-9")
    add_person(store, "661", "p-left", isActive=False)

    response = _link_by_hand(client, admin_token, personId=person_id)

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "person_not_found"
    assert link_doc(store, "user_new") is None


@needs_emulator
@pytest.mark.usefixtures("jwks")
def test_admin_cannot_take_another_units_account(client, store, admin_token):
    """An account linked to someone active in 662 can't be relinked from 661."""
    add_person(store, "662", "p-9", email="other@example.com")
    token = clerk_token(sub="user_new", email="other@example.com")
    client.get("/me", headers={"Authorization": f"Bearer {token}"})
    assert link_doc(store, "user_new")["unitId"] == "662"

    response = _link_by_hand(client, admin_token)

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "linked_elsewhere"
    assert link_doc(store, "user_new")["personId"] == "p-9"


@needs_emulator
@pytest.mark.usefixtures("jwks")
def test_admin_can_take_over_a_leavers_account(client, store, admin_token):
    """An account whose 662 person has left can be linked to a 661 person."""
    add_person(store, "662", "p-9", email="other@example.com")
    token = clerk_token(sub="user_new", email="other@example.com")
    client.get("/me", headers={"Authorization": f"Bearer {token}"})
    add_person(store, "662", "p-9", isActive=False)

    response = _link_by_hand(client, admin_token)

    assert response.status_code == 201
    assert link_doc(store, "user_new")["unitId"] == "661"


@pytest.mark.parametrize(
    "body",
    [
        {"clerkSub": "not-a-clerk-id", "personId": "p-2"},
        {"clerkSub": "user_" + "a" * 65, "personId": "p-2"},
        {"clerkSub": "user_new", "personId": "p" * 129},
    ],
)
@pytest.mark.usefixtures("jwks")
def test_malformed_link_request_is_rejected(client, body):
    """Ids that can't be a Clerk user or a STARS person never reach Firestore."""
    admin = Principal(person_id="p-1", name="J Doe", home_unit_id="661", is_admin=True)
    app.dependency_overrides[security.require_principal] = lambda: admin
    try:
        response = client.post("/units/661/links", json=body)
    finally:
        app.dependency_overrides.pop(security.require_principal, None)

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_identity_store_down_is_503(mocker):
    """If the link or person can't be read, the caller is told to retry."""
    mocker.patch.object(identity, "resolve", side_effect=RuntimeError("down"))

    with pytest.raises(HTTPException) as refused:
        await security.require_principal({"sub": "user_abc"})

    assert refused.value.status_code == 503
    assert refused.value.detail["code"] == "auth_unavailable"


@needs_emulator
@pytest.mark.usefixtures("jwks", "store")
def test_linking_needs_a_clerk_token(client):
    """No token, no link."""
    assert _link_by_hand(client, None).status_code == 401
