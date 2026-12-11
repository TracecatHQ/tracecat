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


class ModelMatchSource(StrEnum):
    """How a custom-provider catalog row's canonical models.dev link was set."""

    AUTO = "auto"
    MANUAL = "manual"
    CLEARED = "cleared"
