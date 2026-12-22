"""STARS API client for retrieving personnel and authorisation data.

This module provides functions to interact with the STARS API,
extracted and enhanced from the exploration notebook.
"""

import itertools
import logging
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote

import requests
from pydantic import ValidationError

from app.config import STARS_API_KEY, STARS_URI
from app.models.stars import Auth, Currency, Person, User

logger = logging.getLogger(__name__)


class StarsAPIError(Exception):
    """Exception raised for STARS API errors."""


# Green and amber mean a currency is still in date; red means it has run out.
CURRENT_STATES = frozenset({"green", "amber"})


def auth_header() -> dict:
    """Construct authorisation headers for STARS API requests.

    Returns:
        Dictionary with Authorization header.
    """
    return {
        "Authorization": STARS_API_KEY,
    }


def get_person(person_id: str) -> Person:
    """Retrieve person information from STARS API.

    Args:
        person_id: STARS resource ID (e.g., "R:125129").

    Returns:
        Person object with personnel details.

    Raises:
        StarsAPIError: If API request fails or person not found.
    """
    url = f"{STARS_URI}/person/personnel"

    logger.debug("Fetching person data for %s", person_id)

    try:
        response = requests.get(
            url, params={"ids": person_id}, headers=auth_header(), timeout=30
        )
        response.raise_for_status()
    except requests.RequestException as e:
        logger.error("Failed to fetch person %s: %s", person_id, e)
        raise StarsAPIError(f"Failed to fetch person data: {e}") from e

    data = response.json()
    if not data.get("data"):
        raise StarsAPIError(f"Person with ID {person_id} not found")

    person_data = data["data"][0]
    logger.debug("Retrieved person: %s", person_data.get("name"))
    return Person(**person_data)


def get_user(user_id: str) -> User:
    """Retrieve user information from STARS API.

    Args:
        user_id: STARS user ID (UUID format).

    Returns:
        User object with account details.

    Raises:
        StarsAPIError: If API request fails or user not found.
    """
    url = f"{STARS_URI}/user/users/"

    logger.debug("Fetching user data for %s", user_id)

    try:
        response = requests.get(
            url, params={"ids": user_id}, headers=auth_header(), timeout=30
        )
        response.raise_for_status()
    except requests.RequestException as e:
        logger.error("Failed to fetch user %s: %s", user_id, e)
        raise StarsAPIError(f"Failed to fetch user data: {e}") from e

    data = response.json()
    if not data.get("data"):
        raise StarsAPIError(f"User with ID {user_id} not found")

    user_data = data["data"][0]
    logger.debug("Retrieved user: %s", user_data.get("email"))
    return User(**user_data)


def get_eng_auths_for_user(
    person_id: str,
    timeout: float = 30,
    skip_unreadable: bool = False,
    failure_level: int = logging.ERROR,
) -> list[Auth]:
    """Retrieve engineering authorisations for a person from STARS API.

    Args:
        person_id: STARS resource ID (e.g., "R:125129").
        timeout: Seconds to wait for STARS.
        skip_unreadable: Leave out, and log, any auth that doesn't fit the
            model, instead of failing the whole read.
        failure_level: Log level for a failed request.

    Returns:
        List of Auth objects for this person.

    Raises:
        StarsAPIError: If API request fails.
    """
    resource_id = quote(person_id, safe="")
    url = f"{STARS_URI}/eng/personnel/{resource_id}/auths"

    # Get current authorisations
    params = {
        "view": "Current",
        "baseDate": date.today().isoformat(),
    }

    logger.debug("Fetching engineering auths for %s", person_id)

    try:
        response = requests.get(
            url, params=params, headers=auth_header(), timeout=timeout
        )
        response.raise_for_status()
    except requests.RequestException as e:
        logger.log(failure_level, "Failed to fetch auths for %s: %s", person_id, e)
        raise StarsAPIError(f"Failed to fetch engineering authorisations: {e}") from e

    data = response.json()
    auths_data = data.get("data", [])
    if not skip_unreadable:
        auths = [Auth(**auth) for auth in auths_data]
    else:
        auths = []
        for auth in auths_data:
            try:
                auths.append(Auth(**auth))
            except ValidationError:
                # One odd auth should never cost the person their others
                logger.error("Unusable STARS auth %s for %s", auth.get("id"), person_id)

    logger.debug("Retrieved %d auths for %s", len(auths), person_id)
    return auths


def get_expiring_auths_by_date(unit_id: str, expiry_date: date) -> list[Auth]:
    """Get expiring authorisations before a given date for a unit.

    Args:
        unit_id: Organisation unit ID.
        expiry_date: Date to check expiring auths up to.

    Returns:
        List of Auth objects expiring before the specified date.

    Raises:
        StarsAPIError: If API request fails.
    """
    url = f"{STARS_URI}/eng/personnel/auths"

    params = {
        "view": "Expiring",
        "trade": "",
        "baseDate": expiry_date.isoformat(),
        "orgUnitID": unit_id,
    }

    logger.info("Fetching expiring auths for unit %s before %s", unit_id, expiry_date)

    try:
        response = requests.get(url, params=params, headers=auth_header(), timeout=30)
        response.raise_for_status()
    except requests.RequestException as e:
        logger.error("Failed to fetch expiring auths: %s", e)
        raise StarsAPIError(f"Failed to fetch expiring auths: {e}") from e

    data = response.json()
    auths_data = data.get("data", [])

    if not auths_data:
        logger.warning("No expiring auths found for unit %s", unit_id)
        return []

    # Unpack auths into the pydantic data format
    auths = []
    for auth in auths_data:
        try:
            auths.append(Auth(**auth))
        except ValidationError:
            # One odd record should never cost everyone else their auths
            logger.error("Unusable STARS auth for %s", auth.get("resourceId"))
    logger.info("Retrieved %d expiring auths", len(auths))
    return auths


def get_user_from_resource(person_id: str) -> User:
    """Get user information from resource (person) ID.

    Combines person and user lookups into a single convenience function.

    Args:
        person_id: STARS resource ID (e.g., "R:125129").

    Returns:
        User object with account details.

    Raises:
        StarsAPIError: If API request fails.
    """
    logger.debug("Fetching user from resource %s", person_id)

    person = get_person(person_id)
    user = get_user(person.user_id)

    logger.debug("Retrieved user %s from resource %s", user.email, person_id)
    return user


def get_people_for_unit(unit_id: str) -> tuple[list[Person], set[str]]:
    """Retrieve every person on a unit, with the fields the roster needs.

    Args:
        unit_id: Organisation unit ID.

    Returns:
        The unit's current people, and the ids of records that could not be read.

    Raises:
        StarsAPIError: If either API request fails.
    """
    url = f"{STARS_URI}/person/personnel"

    logger.info("Fetching people for unit %s", unit_id)

    try:
        # The parameter is orgUnitID; STARS answers orgUnitId with a 405.
        listing = requests.get(
            url, params={"orgUnitID": unit_id}, headers=auth_header(), timeout=30
        )
        listing.raise_for_status()
        ids = [person["id"] for person in listing.json().get("data", [])]
        if not ids:
            logger.warning("No people found for unit %s", unit_id)
            return [], set()

        # One big ask is fine for a squadron but split it if we pass about 500
        detail = requests.get(
            url, params={"ids": ",".join(ids)}, headers=auth_header(), timeout=60
        )
        detail.raise_for_status()
        records = detail.json().get("data", [])
    except (requests.RequestException, ValueError, KeyError) as e:
        logger.error("Failed to fetch people for unit %s: %s", unit_id, e)
        raise StarsAPIError(f"Failed to fetch unit personnel: {e}") from e

    # One unusable record must not cost the whole squadron, so skip it instead.
    people, unreadable = [], set()
    for record in records:
        try:
            people.append(Person(**record))
        except ValidationError:
            # An error so the alert fires; the sync treats them as still on the unit.
            logger.error("Unusable STARS person %s", record.get("id"))
            unreadable.add(str(record.get("id")))

    # A posting that has ended is not on the unit; astimezone copes with no offset.
    now = datetime.now(UTC)
    current = [
        person
        for person in people
        if person.end_date is None or person.end_date.astimezone(UTC) > now
    ]

    logger.info(
        "Retrieved %d of %d people for unit %s", len(current), len(records), unit_id
    )
    return current, unreadable


def get_users(user_ids: list[str]) -> list[User]:
    """Retrieve several user accounts at once, for their email addresses.

    Args:
        user_ids: STARS user IDs (UUID format).

    Returns:
        List of User objects, which may be shorter than the ids asked for.

    Raises:
        StarsAPIError: If the API request fails.
    """
    if not user_ids:
        return []

    url = f"{STARS_URI}/user/users/"

    try:
        # One big ask is fine for a squadron but split it if we pass about 500
        response = requests.get(
            url, params={"ids": ",".join(user_ids)}, headers=auth_header(), timeout=60
        )
        response.raise_for_status()
    except requests.RequestException as e:
        logger.error("Failed to fetch %d users: %s", len(user_ids), e)
        raise StarsAPIError(f"Failed to fetch user data: {e}") from e

    users = []
    for record in response.json().get("data", []):
        try:
            users.append(User(**record))
        except ValidationError:
            # Fail loud for this one user, so everyone else still syncs.
            logger.error("Unusable STARS user %s", record.get("id"))
    logger.debug("Retrieved %d of %d users", len(users), len(user_ids))
    return users


def get_currency_states(
    currency_ids: list[int], person_ids: list[str]
) -> dict[str, dict[int, str]]:
    """Look up where each person stands on some currencies, such as FSC / FLAC.

    Args:
        currency_ids: STARS currency ids.
        person_ids: STARS resource IDs.

    Returns:
        Each person's status for each currency, such as "green".

    Raises:
        StarsAPIError: If a request fails.
    """
    return {
        record.get("id", ""): {
            item.get("id"): item.get("state") for item in record.get("currencies") or []
        }
        for record in _currency_records(person_ids, currency_ids)
    }


def get_currencies(
    currency_ids: list[int],
    person_ids: list[str],
    timeout: float = 60,
    skip_unreadable: bool = True,
    failure_level: int = logging.ERROR,
) -> dict[str, list[Currency]]:
    """Read each person's standing and expiry on some currencies.

    Args:
        currency_ids: STARS currency ids.
        person_ids: STARS resource IDs.
        timeout: Seconds to wait for each STARS request.
        skip_unreadable: Leave out, and log, any currency that doesn't fit the
            model, instead of failing the whole read.
        failure_level: Log level for a failed request.

    Returns:
        Each person's currencies, leaving out any they do not hold.

    Raises:
        StarsAPIError: If a request fails.
    """
    held: dict[str, list[Currency]] = {}
    for record in _currency_records(person_ids, currency_ids, timeout, failure_level):
        for item in record.get("currencies") or []:
            # A state of none means it was never given to them
            if item.get("state") in (None, "none"):
                continue
            try:
                held.setdefault(record.get("id", ""), []).append(
                    Currency.model_validate(item)
                )
            except ValidationError:
                if not skip_unreadable:
                    raise
                # One odd record should never cost everyone else their check
                logger.error("Unusable STARS currency for %s", record.get("id"))
    return held


def get_expiring_currencies(person_ids: list[str]) -> dict[str, list[Currency]]:
    """Find each person's currencies that STARS has turned amber.

    Args:
        person_ids: STARS resource IDs.

    Returns:
        Each person's amber currencies that have an expiry date.

    Raises:
        StarsAPIError: If a request fails.
    """
    expiring: dict[str, list[Currency]] = {}
    for record in _currency_records(person_ids):
        # No id means we cannot tell whose it is
        if not (person_id := record.get("id")):
            continue
        for item in record.get("currencies") or []:
            # Amber is STARS tapping you on the shoulder so that is our cue
            if item.get("state") != "amber" or not item.get("expiry"):
                continue
            try:
                currency = Currency.model_validate(item)
            except ValidationError:
                # One odd record should never cost everyone else their warning
                logger.error("Unusable STARS currency for %s", person_id)
                continue
            expiring.setdefault(person_id, []).append(currency)
    return expiring


def _currency_records(
    person_ids: list[str],
    currency_ids: list[int] | None = None,
    timeout: float = 60,
    failure_level: int = logging.ERROR,
) -> list[dict[str, Any]]:
    """Read people's currencies from STARS, every currency unless some are named.

    Args:
        person_ids: STARS resource IDs.
        currency_ids: STARS currency ids, or None for all of them.
        timeout: Seconds to wait for each request.
        failure_level: Log level for a failed request.

    Returns:
        One record per person, with their currencies.

    Raises:
        StarsAPIError: If a request fails.
    """
    records: list[dict[str, Any]] = []
    # Ask for 100 people at a time so the web address never gets too long.
    for batch in itertools.batched(person_ids, 100):
        params = {
            "resourceIDs": ",".join(batch),
            "baseDate": date.today().isoformat(),
            "includeDetails": "false",
        }
        # Leave the list off and STARS hands over the lot
        if currency_ids is not None:
            params["currencyIDs"] = ",".join(str(cid) for cid in currency_ids)
        try:
            response = requests.get(
                f"{STARS_URI}/qcc/personnel/currencies",
                params=params,
                headers=auth_header(),
                timeout=timeout,
            )
            response.raise_for_status()
            records.extend(response.json().get("data") or [])
        except (requests.RequestException, ValueError) as e:
            logger.log(failure_level, "Failed to read currencies from STARS: %s", e)
            raise StarsAPIError(f"Failed to read currencies: {e}") from e
    return records
