"""Tests for registered squadrons and their STARS keys."""

# Fixtures shadow their own names by design in pytest.
# pylint: disable=redefined-outer-name

import os

import pytest
from click.testing import CliRunner
from google.cloud import firestore

from app.config import UNITS_COLLECTION
from app.models.unit import Unit
from app.services import units
from scripts.units import register_unit
from tests.conftest import _wipe  # pylint: disable=protected-access

needs_emulator = pytest.mark.skipif(
    "FIRESTORE_EMULATOR_HOST" not in os.environ,
    reason="needs the Firestore emulator: gcloud emulators firestore start",
)

UNIT_661 = Unit(unitId="661", name="661 VGS", modules=["winch"])


@pytest.fixture
def store():
    """Reset the emulator and hand back a synchronous client."""
    _wipe()
    return firestore.Client()


def test_unit_reads_firestore_shape():
    """A unit document round-trips through the model with its Firestore names."""
    unit = Unit(unitId="661", name="661 VGS", modules=["winch"])

    assert unit.has_module("winch")
    assert not unit.has_module("roster")
    assert unit.model_dump(by_alias=True, exclude={"unit_id"}) == {
        "name": "661 VGS",
        "modules": ["winch"],
    }


@needs_emulator
@pytest.mark.asyncio
async def test_registered_unit_is_read(store):
    """A saved unit comes back whole when its module is on."""
    await units.save_unit(UNIT_661)

    assert (await units.get_unit("661")) == UNIT_661
    assert store.collection(UNITS_COLLECTION).document("661").get().to_dict() == {
        "name": "661 VGS",
        "modules": ["winch"],
    }


@needs_emulator
@pytest.mark.asyncio
async def test_missing_unit_is_none(store):
    """An unregistered squadron is refused."""
    _ = store
    assert (await units.get_unit("999")) is None


@needs_emulator
@pytest.mark.asyncio
async def test_unit_without_module_is_none(store):
    """A squadron registered for other modules is refused the winch."""
    _ = store
    await units.save_unit(UNIT_661.model_copy(update={"modules": ["roster"]}))

    assert (await units.get_unit("661")) is None
    assert (await units.get_unit("661", module="roster")) is not None


@needs_emulator
@pytest.mark.asyncio
async def test_unit_with_no_modules_field_is_none(store):
    """A hand-made document with no modules list has nothing switched on."""
    store.collection(UNITS_COLLECTION).document("661").set({"name": "661 VGS"})

    assert (await units.get_unit("661")) is None


@needs_emulator
@pytest.mark.asyncio
async def test_cli_registers_unit(store):
    """One command registers 661 for the winch."""
    _ = store
    result = CliRunner().invoke(
        register_unit,
        [
            "--unit-id",
            "661",
            "--name",
            "661 VGS",
        ],
    )

    assert result.exit_code == 0, result.output
    assert (await units.get_unit("661")) == UNIT_661


@needs_emulator
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "doc",
    [
        {"modules": ["winch"]},
        {"name": "661 VGS", "modules": None},
    ],
)
async def test_malformed_unit_is_refused(store, doc):
    """A hand-edited unit that can't be read is refused, not a crash."""
    store.collection(UNITS_COLLECTION).document("661").set(doc)

    assert (await units.get_unit("661")) is None


@needs_emulator
@pytest.mark.asyncio
async def test_document_id_wins_over_stored_unit_id(store):
    """A stray unitId field in the document never overrides the document's id."""
    store.collection(UNITS_COLLECTION).document("661").set(
        {
            "unitId": "999",
            "name": "661 VGS",
            "modules": ["winch"],
        }
    )

    assert (await units.get_unit("661")).unit_id == "661"


@needs_emulator
@pytest.mark.asyncio
async def test_list_units_returns_every_registered_unit(store):
    """Every squadron in units is listed, whatever modules it has on."""
    _ = store
    await units.save_unit(UNIT_661)
    await units.save_unit(Unit(unitId="999", name="999 VGS", modules=[]))

    assert [unit.unit_id for unit in await units.list_units()] == ["661", "999"]


@needs_emulator
@pytest.mark.asyncio
async def test_list_units_skips_an_unusable_document(store, caplog):
    """A hand-edited unit that can't be read is left out, not a crash."""
    await units.save_unit(UNIT_661)
    store.collection(UNITS_COLLECTION).document("bad").set({"modules": ["winch"]})

    listed = await units.list_units()

    assert [unit.unit_id for unit in listed] == ["661"]
    assert any(
        record.levelname == "ERROR" and "bad" in record.getMessage()
        for record in caplog.records
    )


@needs_emulator
@pytest.mark.asyncio
async def test_list_units_is_empty_without_registrations(store):
    """No squadrons registered means none listed."""
    _ = store
    assert await units.list_units() == []
