"""Pydantic model for a squadron registered to use vgs-stars modules."""

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class Unit(BaseModel):
    """A squadron, keyed by its STARS org unit id, stored at ``units/{unitId}``."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    unit_id: str = Field(
        ..., pattern=r"^[A-Za-z0-9_-]{1,64}$", description="STARS org unit id"
    )
    name: str = Field(..., description="Squadron name, e.g. 661 VGS")
    modules: list[str] = Field(
        default_factory=list, description="vgs-stars modules it uses, e.g. winch"
    )

    def has_module(self, module: str) -> bool:
        """Say whether this unit has a module switched on.

        Args:
            module: Module name, e.g. ``winch``.

        Returns:
            True when the module is on for this unit.
        """
        return module in self.modules

    def to_document(self) -> dict:
        """The ``units/{unitId}`` document body; the id is the document's key."""
        return self.model_dump(by_alias=True, exclude={"unit_id"})
