from enum import StrEnum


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
