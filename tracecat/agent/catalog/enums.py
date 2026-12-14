from enum import StrEnum


class ReasoningLevel(StrEnum):
    """Reasoning effort a model accepts; member order (none to most) ranks levels."""

    OFF = "off"
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"
