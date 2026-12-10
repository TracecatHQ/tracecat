"""Case duration metric models and services."""

from .schemas import (
    CaseDurationAnchorSelection,
    CaseDurationComputation,
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionRead,
    CaseDurationDefinitionUpdate,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
    CaseDurationRead,
)

__all__ = [
    "CaseDurationAnchorSelection",
    "CaseDurationComputation",
    "CaseDurationDefinitionCreate",
    "CaseDurationDefinitionRead",
    "CaseDurationDefinitionService",
    "CaseDurationDefinitionUpdate",
    "CaseDurationEventAnchor",
    "CaseDurationEventFilters",
    "CaseDurationRead",
    "CaseDurationService",
]


def __getattr__(name: str):
    if name == "CaseDurationService":
        from .service import CaseDurationService

        return CaseDurationService
    if name == "CaseDurationDefinitionService":
        from .service import CaseDurationDefinitionService

        return CaseDurationDefinitionService
    raise AttributeError(name)
