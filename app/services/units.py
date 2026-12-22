"""Squadrons registered to use vgs-stars modules.

Each squadron is a ``units/{unitId}`` document keyed by its STARS org unit id.
The roster does not use this: it keeps ``STARS_ORG_UNIT_ID``. Every STARS call,
for any unit, uses ``STARS_API_KEY``.
"""

import logging

from pydantic import ValidationError

from app.config import UNITS_COLLECTION
from app.models.unit import Unit
from app.services import database

logger = logging.getLogger(__name__)


async def get_unit(unit_id: str, module: str | None = "winch") -> Unit | None:
    """Read a registered squadron, if it uses a module.

    Args:
        unit_id: STARS org unit id.
        module: The module the caller needs switched on, or None for any.

    Returns:
        The unit, or None when it is not registered or the module is off.
    """
    snapshot = await database.get_collection(UNITS_COLLECTION).document(unit_id).get()
    if not snapshot.exists:
        return None
    try:
        unit = Unit.model_validate({**snapshot.to_dict(), "unitId": unit_id})
    except ValidationError as e:
        # An error so the alert fires; a hand-edited unit is refused, not a crash
        logger.error("Unusable unit document %s: %s", unit_id, e)
        return None
    if module is not None and not unit.has_module(module):
        logger.info("Unit %s does not use the %s module", unit_id, module)
        return None
    return unit


async def save_unit(unit: Unit) -> None:
    """Register a squadron, or replace its registration.

    Args:
        unit: The squadron to store at ``units/{unitId}``.
    """
    await database.get_collection(UNITS_COLLECTION).document(unit.unit_id).set(
        unit.model_dump(by_alias=True, exclude={"unit_id"})
    )


async def list_units() -> list[Unit]:
    """Read every registered squadron, whatever modules it has on.

    Returns:
        The usable units, in unit id order. A document that can't be read is
        left out and logged.
    """
    found = []
    async for snapshot in database.get_collection(UNITS_COLLECTION).stream():
        try:
            found.append(
                Unit.model_validate({**snapshot.to_dict(), "unitId": snapshot.id})
            )
        except ValidationError as e:
            # An error so the alert fires; the other squadrons are still listed
            logger.error("Unusable unit document %s: %s", snapshot.id, e)
    return sorted(found, key=lambda unit: unit.unit_id)
