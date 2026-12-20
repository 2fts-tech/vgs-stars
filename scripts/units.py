"""CLI to register a squadron for vgs-stars modules in Firestore."""

import sys
from pathlib import Path

import click
from google.cloud import firestore

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import (  # noqa: E402  # pylint: disable=wrong-import-position
    UNITS_COLLECTION,
)
from app.models.unit import (  # noqa: E402  # pylint: disable=wrong-import-position
    Unit,
)


@click.command()
@click.option("--unit-id", required=True, help="STARS org unit id, e.g. 661")
@click.option("--name", required=True, help="Squadron name, e.g. 661 VGS")
@click.option(
    "--module",
    "modules",
    multiple=True,
    default=("winch",),
    help="Module to switch on. Repeat for several.",
)
def register_unit(unit_id: str, name: str, modules: tuple[str, ...]) -> None:
    """Create or replace units/{unit_id}, so the squadron can use its modules."""
    unit = Unit(
        unitId=unit_id,
        name=name,
        modules=list(modules),
    )
    # Use synchronous client for CLI script
    firestore.Client().collection(UNITS_COLLECTION).document(unit_id).set(
        unit.model_dump(by_alias=True, exclude={"unit_id"})
    )
    click.echo(f"Unit    : {unit_id} ({name})")
    click.echo(f"Modules : {', '.join(modules)}")


if __name__ == "__main__":
    register_unit()  # pylint: disable=no-value-for-parameter
