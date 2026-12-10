"""Discover installed trigger extensions: extra trigger kinds and target types.

A package registers a factory under the ``tracecat.trigger_handlers`` entry
point group. The factory returns a ``TriggerExtension``, which can add:

- trigger kinds (``OutboxHandler``): the outbox dispatcher matches and starts
  ``event_outbox`` rows of the kind through the handler. The kind's settings
  live in ``trigger_extension_config``; its API and validation are the
  extension's own. Built-in services keep to the built-in kinds
  (``KNOWN_TRIGGER_KINDS``), so they never list or change such triggers.
- target types (``TargetDispatcher``): a binding of the type feeds another
  trigger (``trigger_binding.target_trigger_id``), and the dispatcher hands
  each matched event to the extension's dispatcher.

With no extension installed nothing here changes what Tracecat does.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import entry_points
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.dsl.schemas import TriggerInputs
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.dispatch_types import (
    ClaimedRow,
    ExtensionTarget,
    PublishedWorkflow,
    StartOutcome,
    Target,
)
from tracecat.triggers.enums import TriggerKind, TriggerTargetType
from tracecat.triggers.types import EXECUTE_SCOPE_BY_TARGET
from tracecat.workflow.executions.enums import TriggerType

TRIGGER_EXTENSION_ENTRY_POINT_GROUP = "tracecat.trigger_handlers"

_EXTENSION_NAME = re.compile(r"[a-z][a-z0-9_]{0,49}")
# ``trigger.kind`` is VARCHAR(32); ``trigger_binding.target_type`` VARCHAR(16).
_KIND = re.compile(r"[a-z][a-z0-9_]{0,31}")
_TARGET_TYPE = re.compile(r"[a-z][a-z0-9_]{0,15}")


@runtime_checkable
class OutboxHandler(Protocol):
    """What the outbox dispatcher needs of a trigger kind.

    Every ``TriggerHandler`` is one. A trigger extension registers one for
    each kind it adds; see ``tracecat.triggers.handlers.base.TriggerHandler``
    for what each member means.
    """

    @property
    def kind(self) -> str: ...

    @property
    def entitlement(self) -> Entitlement | None: ...

    @property
    def trigger_type(self) -> TriggerType: ...

    @property
    def agent_event_notice(self) -> str | None: ...

    async def match_outbox_rows(
        self, session: AsyncSession, row_ids: Sequence[int]
    ) -> dict[int, list[Target]]: ...

    def workflow_payload(
        self, payload: dict[str, Any], published: PublishedWorkflow
    ) -> TriggerInputs | None: ...

    def agent_event(self, payload: dict[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class TargetDispatcher(Protocol):
    """Starts what a binding of one extension target type feeds.

    The dispatcher calls ``prepare_batch`` once per batch, while it still holds
    its database session (bypassing RLS), with every live target of the type,
    and passes the result to each ``dispatch``. ``dispatch`` runs with no
    session open. It must be idempotent per (``target.binding_id``,
    ``row.occurrence_key``): a row is retried until every target of it
    returns. Raise a ``RETRYABLE_START_ERRORS`` error (or any other) to retry
    the row, a ``PERMANENT_START_ERRORS`` error to drop the target.
    """

    @property
    def target_type(self) -> str: ...

    @property
    def execute_scope(self) -> str | None:
        """The scope a user needs to turn on a trigger that feeds this type."""
        ...

    async def prepare_batch(
        self, session: AsyncSession, targets: Sequence[ExtensionTarget]
    ) -> object: ...

    async def dispatch(
        self,
        *,
        row: ClaimedRow,
        target: ExtensionTarget,
        role: Role,
        trigger_chain: Sequence[uuid.UUID],
        prepared: object,
    ) -> StartOutcome: ...


@runtime_checkable
class TriggerExtension(Protocol):
    """An installed package's trigger kinds and target types.

    Factories run on first use, in API and worker processes alike, so they
    must not do I/O.
    """

    def handlers(self) -> Sequence[OutboxHandler]: ...

    def target_dispatchers(self) -> Sequence[TargetDispatcher]: ...


@dataclass(frozen=True, slots=True)
class TriggerExtensions:
    """Every installed extension's kinds and target types, by name."""

    handlers: Mapping[str, OutboxHandler]
    dispatchers: Mapping[str, TargetDispatcher]


@lru_cache(maxsize=1)
def load_trigger_extensions() -> TriggerExtensions:
    """Load installed factories once; a broken or clashing one fails loudly."""
    handlers: dict[str, OutboxHandler] = {}
    dispatchers: dict[str, TargetDispatcher] = {}
    names: set[str] = set()
    installed = sorted(
        entry_points(group=TRIGGER_EXTENSION_ENTRY_POINT_GROUP),
        key=lambda ep: ep.name,
    )
    for entry in installed:
        if not _EXTENSION_NAME.fullmatch(entry.name):
            raise ValueError(f"Invalid trigger extension identifier: {entry.name}")
        if entry.name in names:
            raise ValueError(f"Duplicate trigger extension: {entry.name}")
        names.add(entry.name)
        factory = entry.load()
        if not callable(factory):
            raise TypeError(f"Trigger extension {entry.name} must expose a factory")
        extension = factory()
        if not isinstance(extension, TriggerExtension):
            raise TypeError(f"Invalid trigger extension contract: {entry.name}")
        for handler in extension.handlers():
            if not isinstance(handler, OutboxHandler):
                raise TypeError(f"Trigger extension {entry.name}: invalid handler")
            _check_name(entry.name, "kind", handler.kind, _KIND, TriggerKind, handlers)
            handlers[handler.kind] = handler
        for dispatcher in extension.target_dispatchers():
            if not isinstance(dispatcher, TargetDispatcher):
                raise TypeError(
                    f"Trigger extension {entry.name}: invalid target dispatcher"
                )
            _check_name(
                entry.name,
                "target type",
                dispatcher.target_type,
                _TARGET_TYPE,
                TriggerTargetType,
                dispatchers,
            )
            dispatchers[dispatcher.target_type] = dispatcher
    return TriggerExtensions(
        handlers=MappingProxyType(handlers),
        dispatchers=MappingProxyType(dispatchers),
    )


def _check_name(
    extension: str,
    what: str,
    value: object,
    pattern: re.Pattern[str],
    builtins: type[TriggerKind] | type[TriggerTargetType],
    taken: Mapping[str, object],
) -> None:
    """Refuse a malformed name, a built-in one, or one another extension has."""
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"Trigger extension {extension}: invalid {what} {value!r}")
    if value in {member.value for member in builtins} or value in taken:
        raise ValueError(f"Trigger extension {extension}: {what} {value} is taken")


def execute_scope_for(target_type: str) -> str | None:
    """The scope a binding of ``target_type`` needs, if any.

    None for a target type no installed extension provides: such bindings
    start nothing.
    """
    if target_type in EXECUTE_SCOPE_BY_TARGET:
        return EXECUTE_SCOPE_BY_TARGET[TriggerTargetType(target_type)]
    dispatcher = load_trigger_extensions().dispatchers.get(target_type)
    return None if dispatcher is None else dispatcher.execute_scope
