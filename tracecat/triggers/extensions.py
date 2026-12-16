"""Discover installed trigger extensions: extra trigger kinds and target types.

Packages register factories under the ``tracecat.trigger_handlers`` entry point
group returning a ``TriggerExtension`` with ``OutboxHandler``s and/or
``TargetDispatcher``s. Without installed extensions, behavior is unchanged.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import EntryPoint, entry_points
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.dsl.schemas import TriggerInputs
from tracecat.exceptions import ScopeDeniedError
from tracecat.logger import logger
from tracecat.sanitization import redact_sensitive_text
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
    """Outbox dispatcher contract for a trigger kind.

    ``match_outbox_rows`` runs per workspace inside a savepoint scoped to that
    workspace's RLS context (``app.rls_bypass = off``).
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
        self, payload: Mapping[str, object], published: PublishedWorkflow
    ) -> TriggerInputs | None: ...
    def agent_event(self, payload: Mapping[str, object]) -> Mapping[str, object]: ...


@runtime_checkable
class _ScopedOutboxHandler(Protocol):
    """Optional ``read_scope`` declared by an extension ``OutboxHandler``."""

    @property
    def read_scope(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class ExtensionKindReadAccess:
    """Read access requirements for an installed extension trigger kind."""

    kind: str
    entitlement: Entitlement | None
    read_scope: str | None


@runtime_checkable
class TargetDispatcher(Protocol):
    """Starts bindings of one extension target type.

    ``prepare_batch`` runs once per ``(workspace_id, target_type)`` inside a
    savepoint with workspace RLS active (``app.rls_bypass = off``); errors are
    isolated to that workspace's targets and classified like ``dispatch``.
    ``dispatch`` runs without a session using ``trigger_service_role`` and must
    be idempotent per ``(target.binding_id, row.occurrence_key)``.
    """

    @property
    def target_type(self) -> str: ...
    @property
    def execute_scope(self) -> str | None: ...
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
    """An installed package's trigger kinds and target types (no I/O in factories)."""

    def handlers(self) -> Sequence[OutboxHandler]: ...
    def target_dispatchers(self) -> Sequence[TargetDispatcher]: ...


@dataclass(frozen=True, slots=True)
class TriggerExtensions:
    """Every installed extension's kinds and target types, by name."""

    handlers: Mapping[str, OutboxHandler]
    dispatchers: Mapping[str, TargetDispatcher]


@lru_cache(maxsize=1)
def load_trigger_extensions() -> TriggerExtensions:
    """Load installed factories once; broken or clashing entry points are skipped."""
    handlers: dict[str, OutboxHandler] = {}
    dispatchers: dict[str, TargetDispatcher] = {}
    names: set[str] = set()
    installed = sorted(
        entry_points(group=TRIGGER_EXTENSION_ENTRY_POINT_GROUP),
        key=lambda ep: ep.name,
    )
    for entry in installed:
        try:
            ext_handlers, ext_dispatchers = _load_entry_point(
                entry,
                seen_names=names,
                taken_handlers=handlers,
                taken_dispatchers=dispatchers,
            )
        except Exception as exc:
            logger.warning(
                "Skipping trigger extension that failed to load",
                extension=entry.name,
                error_type=type(exc).__name__,
                error=redact_sensitive_text(str(exc)),
            )
            continue
        names.add(entry.name)
        handlers.update(ext_handlers)
        dispatchers.update(ext_dispatchers)
    return TriggerExtensions(
        handlers=MappingProxyType(handlers),
        dispatchers=MappingProxyType(dispatchers),
    )


def _load_entry_point(
    entry: EntryPoint,
    *,
    seen_names: set[str],
    taken_handlers: Mapping[str, OutboxHandler],
    taken_dispatchers: Mapping[str, TargetDispatcher],
) -> tuple[dict[str, OutboxHandler], dict[str, TargetDispatcher]]:
    """Validate and load one trigger extension entry point atomically."""
    if not _EXTENSION_NAME.fullmatch(entry.name):
        raise ValueError(f"Invalid trigger extension identifier: {entry.name}")
    if entry.name in seen_names:
        raise ValueError(f"Duplicate trigger extension: {entry.name}")
    factory = entry.load()
    if not callable(factory):
        raise TypeError(f"Trigger extension {entry.name} must expose a factory")
    extension = factory()
    if not isinstance(extension, TriggerExtension):
        raise TypeError(f"Invalid trigger extension contract: {entry.name}")
    ext_handlers: dict[str, OutboxHandler] = {}
    for handler in extension.handlers():
        if not isinstance(handler, OutboxHandler):
            raise TypeError(f"Trigger extension {entry.name}: invalid handler")
        if (
            isinstance(handler, _ScopedOutboxHandler)
            and handler.read_scope is not None
            and not isinstance(handler.read_scope, str)
        ):
            raise TypeError(
                f"Trigger extension {entry.name}: invalid handler read_scope"
            )
        _check_name(
            entry.name,
            "kind",
            handler.kind,
            _KIND,
            TriggerKind,
            taken_handlers,
            ext_handlers,
        )
        ext_handlers[handler.kind] = handler
    ext_dispatchers: dict[str, TargetDispatcher] = {}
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
            taken_dispatchers,
            ext_dispatchers,
        )
        ext_dispatchers[dispatcher.target_type] = dispatcher
    return ext_handlers, ext_dispatchers


def _check_name(
    extension: str,
    what: str,
    value: object,
    pattern: re.Pattern[str],
    builtins: type[TriggerKind] | type[TriggerTargetType],
    *taken: Mapping[str, object],
) -> None:
    """Refuse a malformed name, a built-in one, or one already registered."""
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"Trigger extension {extension}: invalid {what} {value!r}")
    if value in {member.value for member in builtins} or any(
        value in existing for existing in taken
    ):
        raise ValueError(f"Trigger extension {extension}: {what} {value} is taken")


def execute_scope_for(target_type: str) -> str | None:
    """Required execute scope for ``target_type``; unknown types fail closed.

    Raises:
        ScopeDeniedError: If ``target_type`` is not a built-in target type and
            no loaded trigger extension registers a dispatcher for it.
    """
    if target_type in EXECUTE_SCOPE_BY_TARGET:
        return EXECUTE_SCOPE_BY_TARGET[TriggerTargetType(target_type)]
    dispatcher = load_trigger_extensions().dispatchers.get(target_type)
    if dispatcher is None:
        raise ScopeDeniedError(
            required_scopes=[],
            missing_scopes=[],
            message=(
                f"Cannot verify execute scope for trigger target type "
                f"{target_type!r}: no dispatcher installed"
            ),
        )
    return dispatcher.execute_scope


def extension_kind_read_access(kind: str) -> ExtensionKindReadAccess | None:
    """Return read access requirements for an installed extension kind, or None."""
    handler = load_trigger_extensions().handlers.get(kind)
    if handler is None:
        return None
    read_scope = (
        handler.read_scope if isinstance(handler, _ScopedOutboxHandler) else None
    )
    return ExtensionKindReadAccess(
        kind=handler.kind,
        entitlement=handler.entitlement,
        read_scope=read_scope,
    )
