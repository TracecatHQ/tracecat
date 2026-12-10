from enum import StrEnum
from typing import Annotated, Any

from pydantic import BeforeValidator


class PricingSource(StrEnum):
    """Origin of an ``agent_catalog_pricing`` row."""

    LIST = "list"
    CUSTOMER = "customer"


class ReasoningLevel(StrEnum):
    """Reasoning effort a model accepts; member order (none to most) ranks levels."""

    OFF = "off"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


def read_unset_reasoning_level(value: Any) -> Any:
    """Read a missing level as high; a later release stores null for the model default."""
    return ReasoningLevel.HIGH if value is None else value


StoredReasoningLevel = Annotated[
    ReasoningLevel, BeforeValidator(read_unset_reasoning_level)
]
"""A level a later release may send or store as null, its model default; read as high."""
