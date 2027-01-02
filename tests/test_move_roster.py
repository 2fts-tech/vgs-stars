"""The one-off copy of the roster to sit beside the flight logs."""

import asyncio
import os
from datetime import UTC, datetime

import pytest

from app.config import (
    ROSTER_AVAILABILITY_COLLECTION,
    ROSTER_CHANGES_COLLECTION,
    STARS_ORG_UNIT_ID,
)
from scripts.move_roster import main, move

pytestmark = pytest.mark.skipif(
    "FIRESTORE_EMULATOR_HOST" not in os.environ,
    reason="needs the Firestore emulator: gcloud emulators firestore start",
)


def test_late_answers_follow_without_undoing_newer_ones(seed, monkeypatch):
    """A second go brings late changes and never overwrites anything newer."""
    old = seed.collection("roster_availability")
    new = seed.collection(ROSTER_AVAILABILITY_COLLECTION)
    for person in ("late", "newer", "both"):
        old.document(f"{STARS_ORG_UNIT_ID}:2026-11:{person}").set(
            {"squadronId": STARS_ORG_UNIT_ID, "entries": 1}
        )
    expires = datetime(2028, 11, 1, tzinfo=UTC)
    seed.collection("roster_changes").document("c1").set({"expireAt": expires})

    async def twice():
        assert list(await move(save=False)) == ["copied"]
        # A dry run saves nothing
        assert not list(new.stream())
        assert len((await move(save=True))["copied"]) == 4
        for person in ("late", "both"):
            old.document(f"{STARS_ORG_UNIT_ID}:2026-11:{person}").update({"entries": 2})
        for person in ("newer", "both"):
            new.document(f"2026-11:{person}").update({"entries": 3})
        done = await move(save=True)
        # Anything newer is named so nobody deletes the old one too soon
        monkeypatch.setattr("sys.argv", ["move_roster", "--save"])
        with pytest.raises(SystemExit, match="2026-11:newer"):
            await main()
        return done

    home = ROSTER_AVAILABILITY_COLLECTION
    assert asyncio.run(twice()) == {
        "clash": [f"{home}/2026-11:both"],
        "copied": [f"{home}/2026-11:late"],
        "newer": [f"{home}/2026-11:newer"],
        "same": [f"{ROSTER_CHANGES_COLLECTION}/c1"],
    }
    assert new.document("2026-11:late").get().to_dict() == {"entries": 2}
    assert new.document("2026-11:both").get().to_dict() == {"entries": 3}
    change = seed.collection(ROSTER_CHANGES_COLLECTION).document("c1").get()
    # Still a real date or the two-year clean-up would skip it
    assert change.to_dict() == {"expireAt": expires}
