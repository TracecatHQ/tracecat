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


class CatalogMatchSource(StrEnum):
    """Stored provenance of an org-scoped catalog row's bundled model match."""

    AUTO = "auto"
    USER = "user"


class CatalogMatchState(StrEnum):
    """Derived API/display state of an org-scoped catalog row's bundled match."""

    AUTO = "auto"
    USER = "user"
    CLEARED = "cleared"
    UNAVAILABLE = "unavailable"
    UNMATCHED = "unmatched"
