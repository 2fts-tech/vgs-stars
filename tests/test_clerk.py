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
from app.config import CLERK_AUDIENCE, CLERK_ISSUER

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
