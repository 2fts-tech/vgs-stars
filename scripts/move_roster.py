"""Copy the roster in beside 661's flight logs, then check it.

Saves nothing unless you add --save. Only copies what is missing or has changed since
the last go, so it is safe to run again::

    poetry run dotenv run -- python -m scripts.move_roster
"""

import argparse
import asyncio
from itertools import batched

from google.cloud import firestore

from app.config import (
    ROSTER_AVAILABILITY_COLLECTION,
    ROSTER_CHANGES_COLLECTION,
    ROSTER_COURSES_COLLECTION,
    ROSTER_DAY_EDITS_COLLECTION,
    ROSTER_DAYS_COLLECTION,
    ROSTER_MONTHS_COLLECTION,
    STARS_ORG_UNIT_ID,
)
from app.services import database

# Everything that moves
HOMES = (
    ROSTER_MONTHS_COLLECTION,
    ROSTER_COURSES_COLLECTION,
    ROSTER_DAYS_COLLECTION,
    ROSTER_AVAILABILITY_COLLECTION,
    ROSTER_CHANGES_COLLECTION,
    ROSTER_DAY_EDITS_COLLECTION,
)


@firestore.async_transactional
async def _copy(transaction, old, ref, save: bool) -> str:
    """Copy one record unless the new one is already up to date.

    Args:
        transaction: The transaction to read and write in.
        old: The record in the old place.
        ref: Where it lives now.
        save: False for a dry run.

    Returns:
        "copied", "same", "newer" if the new one was saved last, or "clash" if
        both changed.
    """
    # Someone may have saved since we made the list so read it again
    old = await old.reference.get(transaction=transaction)
    # The squadron is in the address now so the record can drop it
    data = {key: value for key, value in old.to_dict().items() if key != "squadronId"}
    new = await ref.get(transaction=transaction)
    if new.exists and new.to_dict() == data:
        return "same"
    # Never put an old answer over a newer one
    if new.exists and new.update_time > old.update_time:
        return "clash" if old.update_time > new.create_time else "newer"
    if save:
        transaction.set(ref, data)
    return "copied"


async def move(save: bool) -> dict[str, list[str]]:
    """Copy every roster record to its new home.

    Args:
        save: False for a dry run.

    Returns:
        The path of each record under what happened to it.
    """
    client = database.get_client()
    done: dict[str, list[str]] = {}
    for home in HOMES:
        # The old place has the same name without the squadron in front
        records = await client.collection(home.rsplit("/", 1)[-1]).get()
        # Fifty at a time so it is quick without swamping Firestore
        for some in batched(records, 50):
            refs = [
                client.collection(home).document(
                    old.id.removeprefix(f"{STARS_ORG_UNIT_ID}:")
                )
                for old in some
            ]
            results = await asyncio.gather(
                *(
                    _copy(client.transaction(), old, ref, save)
                    for old, ref in zip(some, refs)
                )
            )
            for result, ref in zip(results, refs):
                done.setdefault(result, []).append(ref.path)
    return done


async def main() -> None:
    """Check or copy the roster, then look again to prove it matches.

    Raises:
        SystemExit: If anything still differs or changed in both places.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--save", action="store_true", help="save to Firestore")
    save = parser.parse_args().save
    print("Saving to" if save else "Dry run for", database.get_client().project)
    done = await move(save)
    print({result: len(paths) for result, paths in done.items()})
    if save:
        # A dry run straight after should find nothing left to copy
        done = await move(False)
        print("Checked:", {result: len(paths) for result, paths in done.items()})
        # Newer ones may be missing something from the old place
        if left := [path for key in done if key != "same" for path in done[key]]:
            raise SystemExit("Look at these by hand: " + ", ".join(left))


if __name__ == "__main__":
    asyncio.run(main())
