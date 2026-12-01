"""Registry of per-kind trigger handlers."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import TriggerKind
from tracecat.triggers.handlers.base import (
    HandlerContext,
    RunsQueryFilter,
    TriggerHandler,
)
from tracecat.triggers.handlers.case_trigger import CaseTriggerHandler
from tracecat.triggers.handlers.object_storage import ObjectStorageTriggerHandler
from tracecat.triggers.handlers.schedule import ScheduleTriggerHandler
from tracecat.triggers.handlers.table import TableTriggerHandler
from tracecat.triggers.handlers.webhook import WebhookTriggerHandler

_HANDLERS: tuple[TriggerHandler, ...] = (
    ObjectStorageTriggerHandler(),
    ScheduleTriggerHandler(),
    WebhookTriggerHandler(),
    CaseTriggerHandler(),
    TableTriggerHandler(),
)

TRIGGER_HANDLERS: Mapping[TriggerKind, TriggerHandler] = MappingProxyType(
    {handler.kind: handler for handler in _HANDLERS}
)

if set(TRIGGER_HANDLERS) != set(TriggerKind):
    missing = sorted(kind.value for kind in set(TriggerKind) - set(TRIGGER_HANDLERS))
    raise RuntimeError(f"Missing trigger handlers for kinds: {missing}")

# Derived view of each trigger kind's plan feature, or None for kinds on every
# plan. Each handler owns its ``entitlement`` attribute; this mapping exists
# for callers and tests inspecting the full table.
ENTITLEMENT_BY_TRIGGER_KIND: Mapping[TriggerKind, Entitlement | None] = (
    MappingProxyType(
        {kind: handler.entitlement for kind, handler in TRIGGER_HANDLERS.items()}
    )
)


def get_handler(kind: TriggerKind) -> TriggerHandler:
    """Return the registered ``TriggerHandler`` for ``kind``."""
    return TRIGGER_HANDLERS[kind]


__all__ = [
    "ENTITLEMENT_BY_TRIGGER_KIND",
    "TRIGGER_HANDLERS",
    "HandlerContext",
    "RunsQueryFilter",
    "TriggerHandler",
    "get_handler",
]
