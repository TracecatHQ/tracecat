"""TriggerHandler protocol, shared context, and common handler helpers."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes
from tracecat.db.models import (
    EventOutbox,
    EventSource,
    Trigger,
    TriggerBinding,
)
from tracecat.dsl.schemas import TriggerInputs
from tracecat.identifiers.schedules import ScheduleUUID
from tracecat.pagination import (
    CursorPaginationParams,
    PaginationError,
    PaginationErrorCode,
)
from tracecat.sanitization import redact_sensitive_text
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.dispatch_types import (
    AgentTarget,
    ExtensionTarget,
    PublishedWorkflow,
    Target,
    WorkflowTarget,
)
from tracecat.triggers.enums import (
    EventSourceKind,
    ProvisioningStatus,
    TriggerErrorCode,
    TriggerKind,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.runs.schemas import TriggerStoppedEventsPage
from tracecat.triggers.schemas import (
    TriggerConfig,
    TriggerConfigRead,
    TriggerCreate,
    TriggerRead,
    TriggerUpdate,
)
from tracecat.triggers.types import EXECUTE_SCOPE_BY_TARGET
from tracecat.workflow.executions.enums import TriggerType

# A newer version may have written rows of a kind this one does not know
# (during a rolling deploy, or after an app-only rollback). Every read of the
# ``trigger`` table keeps to these kinds, so such rows are left out of lists
# and answer not found, instead of failing in ``TriggerKind(...)``.
KNOWN_TRIGGER_KINDS = tuple(kind.value for kind in TriggerKind)
# Likewise for bindings: a binding of a trigger extension's target type feeds
# another trigger, and readers of built-in targets keep to these.
KNOWN_TARGET_TYPES = tuple(target.value for target in TriggerTargetType)

STOPPED_ERROR_MAX_LENGTH = 1_000

OUTBOX_TARGET_COLUMNS = (
    EventOutbox.id,
    TriggerBinding.id,
    TriggerBinding.target_type,
    TriggerBinding.workflow_id,
    TriggerBinding.agent_preset_id,
    TriggerBinding.instruction,
    Trigger.name,
    Trigger.id,
    TriggerBinding.target_trigger_id,
)


@dataclass(frozen=True, slots=True)
class HandlerContext:
    """Shared session and caller state passed from services to trigger handlers.

    Used by caller-scoped handler methods (``read_configs``, ``create``,
    ``update``, ``delete``, ``own_workflow_id``, ``list_stopped_events``). All
    three fields (``session``, ``role``, ``workspace_id``) must come from the
    same authorized service (``TriggersService`` or ``TriggerRunsService``)
    after it has checked trigger scopes and kind entitlements.
    """

    session: AsyncSession
    role: Role
    workspace_id: uuid.UUID
    commit: bool = True
    """Whether writes commit. Workspace sync passes ``False`` to write inside
    its own transaction; then the helpers below flush instead and leave
    rollback to the caller. Only the standalone kinds (``object_storage``,
    ``table``) honour it."""


@dataclass(frozen=True, slots=True)
class RunsQueryFilter:
    """How Temporal lists the runs a trigger started.

    Most kinds match on the custom ``TracecatTriggerId`` search attribute
    (which may not exist on older namespaces yet). Schedules match on
    Temporal's built-in ``TemporalScheduledById``, and also on
    ``TracecatTriggerId`` when the namespace has it: a schedule with targets
    other than its own workflow starts its runs through the starter workflow,
    which links them to the trigger instead.
    """

    scheduled_by: ScheduleUUID | None = None
    workflows_only: bool = False
    """The kind's runs need ``workflow:read`` (a schedule's own runs are
    workflow runs); agent runs are added for a caller with ``agent:read``."""
    allow_missing_search_attr: bool = True


class TriggerHandler(Protocol):
    """Per-kind contract for trigger metadata, CRUD, runs and outbox matching.

    Authorization contract:

    - Context-taking methods (``read_configs``, ``create``, ``update``,
      ``delete``, ``own_workflow_id``, ``list_stopped_events``) rely on the
      caller (``TriggersService._check_kind_readable`` /
      ``_check_kind_entitled`` or ``TriggerRunsService``) to enforce
      ``trigger:*`` scopes, ``read_scope`` and ``entitlement`` first, and to
      pass a ``HandlerContext`` whose ``session``, ``role`` and
      ``workspace_id`` come from that same authorized service. ``read_configs``
      returns secret-bearing settings (such as a webhook's URL and API key
      preview), so any new caller that skips those checks would leak them.
    - Operation-specific checks done by handlers themselves: ``create`` on
      ``schedule``, ``webhook`` and ``case_trigger`` enforces
      ``workflow:execute`` (via ``check_can_run``), and ``create`` / ``update``
      / ``delete`` on those three kinds delegate to their underlying services
      (``WorkflowSchedulesService``, ``tracecat.webhooks.service``,
      ``CaseTriggersService``), which enforce their own resource scopes and
      entitlements against ``ctx.role``.
    - System dispatcher path: ``match_outbox_rows`` takes a raw bypass-RLS
      ``AsyncSession`` (no ``HandlerContext`` or ``Role``) because it runs as
      the system dispatcher. It filters on workspace match and ``online``
      status in SQL, and relies on ``TriggerOutboxDispatcher`` to enforce
      per-organization kind entitlements before starting any target.
    """

    @property
    def kind(self) -> TriggerKind: ...

    @property
    def entitlement(self) -> Entitlement | None: ...

    @property
    def read_scope(self) -> str | None: ...

    @property
    def receive_scope(self) -> str | None: ...

    @property
    def source_kinds(self) -> frozenset[EventSourceKind]: ...

    @property
    def fixed_target_message(self) -> str | None: ...

    @property
    def targets_locked_message(self) -> str | None: ...

    @property
    def trigger_type(self) -> TriggerType: ...

    @property
    def agent_event_notice(self) -> str | None: ...

    async def read_configs(
        self, ctx: HandlerContext, trigger_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, TriggerConfigRead]: ...

    async def create(self, ctx: HandlerContext, params: TriggerCreate) -> Trigger: ...

    async def update(
        self, ctx: HandlerContext, trigger: Trigger, params: TriggerUpdate
    ) -> Trigger: ...

    async def delete(self, ctx: HandlerContext, trigger: Trigger) -> None: ...

    def source_filter(self, source_id: uuid.UUID) -> ColumnElement[bool] | None: ...

    async def own_workflow_id(
        self, ctx: HandlerContext, trigger: Trigger
    ) -> uuid.UUID | None: ...

    def runs_query_filter(self, config: TriggerConfigRead) -> RunsQueryFilter: ...

    async def list_stopped_events(
        self,
        ctx: HandlerContext,
        trigger: TriggerRead,
        params: CursorPaginationParams,
    ) -> TriggerStoppedEventsPage: ...

    async def match_outbox_rows(
        self, session: AsyncSession, row_ids: Sequence[int]
    ) -> dict[int, list[Target]]: ...

    def workflow_payload(
        self, payload: dict[str, Any], published: PublishedWorkflow
    ) -> TriggerInputs | None: ...

    def agent_event(self, payload: dict[str, Any]) -> dict[str, Any]: ...


class BaseTriggerHandler:
    """Default no-op implementations for optional ``TriggerHandler`` hooks."""

    entitlement: Entitlement | None = None
    read_scope: str | None = None
    # A scope a live binding also needs, on top of ``read_scope``, when the
    # kind's events carry data its settings do not (case content).
    receive_scope: str | None = None
    source_kinds: frozenset[EventSourceKind] = frozenset()
    fixed_target_message: str | None = None
    targets_locked_message: str | None = None
    """Set when the kind's targets are fixed without ``trigger_targets``: the
    refusal an organization without it gets for a binding change, as before
    the kind could start other targets."""
    agent_event_notice: str | None = None

    async def delete(self, ctx: HandlerContext, trigger: Trigger) -> None:
        """Delete a standalone trigger row (cascades its settings and bindings)."""
        await delete_trigger_row(ctx, trigger)

    def source_filter(self, source_id: uuid.UUID) -> ColumnElement[bool] | None:
        """Return a predicate matching triggers reading ``source_id``, if any."""
        del source_id
        return None

    async def own_workflow_id(
        self, ctx: HandlerContext, trigger: Trigger
    ) -> uuid.UUID | None:
        """Return the trigger's own workflow ID, or None for kinds without one."""
        del ctx, trigger
        return None

    def runs_query_filter(self, config: TriggerConfigRead) -> RunsQueryFilter:
        """Return how Temporal queries runs started by a trigger of this kind."""
        del config
        return RunsQueryFilter()

    async def list_stopped_events(
        self,
        ctx: HandlerContext,
        trigger: TriggerRead,
        params: CursorPaginationParams,
    ) -> TriggerStoppedEventsPage:
        """List stopped outbox events for this trigger (empty for non-outbox kinds)."""
        del ctx, trigger, params
        return TriggerStoppedEventsPage(items=[])

    async def match_outbox_rows(
        self, session: AsyncSession, row_ids: Sequence[int]
    ) -> dict[int, list[Target]]:
        """Match outbox rows to online target bindings (empty for non-outbox kinds)."""
        del session, row_ids
        return {}

    def workflow_payload(
        self, payload: dict[str, Any], published: PublishedWorkflow
    ) -> TriggerInputs | None:
        """A workflow target's run input for an outbox row: the payload as stored."""
        del published
        return payload

    def agent_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        """What an agent target's message shows of an outbox row: the payload."""
        return payload


def not_found(what: str) -> TriggerError:
    """Build a ``NOT_FOUND`` ``TriggerError`` for ``what``."""
    return TriggerError(TriggerErrorCode.NOT_FOUND, f"{what} not found")


def check_can_run(role: Role, target_type: TriggerTargetType) -> None:
    """Require the execute scope for ``target_type``."""
    check_scopes(role, EXECUTE_SCOPE_BY_TARGET[target_type])


async def get_trigger_row(ctx: HandlerContext, trigger_id: uuid.UUID) -> Trigger:
    """Get a trigger row of a kind this version knows (``KNOWN_TRIGGER_KINDS``)."""
    trigger = await ctx.session.scalar(
        select(Trigger).where(
            Trigger.workspace_id == ctx.workspace_id,
            Trigger.id == trigger_id,
            Trigger.kind.in_(KNOWN_TRIGGER_KINDS),
        )
    )
    if trigger is None:
        raise not_found("Trigger")
    return trigger


async def check_source(
    ctx: HandlerContext,
    kind: TriggerKind,
    allowed: frozenset[EventSourceKind],
    source_id: uuid.UUID | None,
) -> None:
    """Check that ``source_id`` is in the workspace and can feed ``kind``."""
    if source_id is None:
        if allowed:
            raise TriggerError(
                TriggerErrorCode.INVALID, f"A {kind.value} trigger needs a source"
            )
        return
    source = await ctx.session.scalar(
        select(EventSource)
        .where(
            EventSource.workspace_id == ctx.workspace_id,
            EventSource.id == source_id,
            EventSource.deleted_at.is_(None),
            EventSource.provisioning_status != ProvisioningStatus.DELETING.value,
        )
        # Share-lock the source until this transaction commits, so a concurrent
        # delete_event_source (which locks FOR UPDATE) cannot slip past the
        # bound-trigger check.
        .with_for_update(read=True)
    )
    if source is None:
        raise not_found("Event source")
    if source.kind not in allowed:
        raise TriggerError(
            TriggerErrorCode.INVALID,
            f"A {source.kind} source cannot feed a {kind.value} trigger",
        )


async def create_standalone_trigger(
    ctx: HandlerContext,
    params: TriggerCreate,
    write_config: Callable[[HandlerContext, Trigger, TriggerConfig], Awaitable[None]],
) -> Trigger:
    """Create a trigger header and its settings row in one transaction."""
    trigger = Trigger(
        id=uuid.uuid4(),
        workspace_id=ctx.workspace_id,
        kind=params.config.kind.value,
        name=params.name,
        status=params.status.value,
    )
    try:
        ctx.session.add(trigger)
        # The settings row's foreign key needs the header first.
        await ctx.session.flush()
        await write_config(ctx, trigger, params.config)
        await _commit_or_flush(ctx)
    except BaseException:
        if ctx.commit:
            await ctx.session.rollback()
        raise
    await ctx.session.refresh(trigger)
    return trigger


async def update_standalone_trigger(
    ctx: HandlerContext,
    trigger: Trigger,
    params: TriggerUpdate,
    write_config: Callable[[HandlerContext, Trigger, TriggerConfig], Awaitable[None]],
) -> Trigger:
    """Update a standalone trigger header and optionally replace its settings row."""
    try:
        if params.name is not None:
            trigger.name = params.name
        if params.status is not None:
            trigger.status = params.status.value
        if params.config is not None:
            await write_config(ctx, trigger, params.config)
            # The header's timestamp covers its settings too.
            trigger.updated_at = func.now()
        await _commit_or_flush(ctx)
    except BaseException:
        if ctx.commit:
            await ctx.session.rollback()
        raise
    await ctx.session.refresh(trigger)
    return trigger


async def _commit_or_flush(ctx: HandlerContext) -> None:
    """Commit, or only flush when the caller owns the transaction."""
    if ctx.commit:
        await ctx.session.commit()
    else:
        await ctx.session.flush()


async def delete_trigger_row(ctx: HandlerContext, trigger: Trigger) -> None:
    """Delete a standalone trigger row and commit."""
    deleted = await ctx.session.scalar(
        delete(Trigger)
        .where(
            Trigger.workspace_id == ctx.workspace_id,
            Trigger.id == trigger.id,
        )
        .returning(Trigger.id)
    )
    if deleted is None:
        raise not_found("Trigger")
    await ctx.session.commit()


def build_outbox_targets(
    rows: Iterable[
        tuple[
            int,
            uuid.UUID,
            str,
            uuid.UUID | None,
            uuid.UUID | None,
            str | None,
            str,
            uuid.UUID,
            uuid.UUID | None,
        ]
    ],
) -> dict[int, list[Target]]:
    """Build per-outbox-row target lists from ``OUTBOX_TARGET_COLUMNS`` tuples."""
    targets: dict[int, list[Target]] = {}
    for (
        row_id,
        binding_id,
        target_type,
        workflow_id,
        preset_id,
        instruction,
        name,
        trigger_id,
        target_trigger_id,
    ) in rows:
        target: Target
        if target_type == TriggerTargetType.WORKFLOW and workflow_id is not None:
            target = WorkflowTarget(
                binding_id=binding_id,
                workflow_id=workflow_id,
                trigger_id=trigger_id,
            )
        elif (
            target_type == TriggerTargetType.AGENT
            and preset_id is not None
            and instruction is not None
        ):
            target = AgentTarget(
                binding_id=binding_id,
                agent_preset_id=preset_id,
                instruction=instruction,
                trigger_name=name,
                trigger_id=trigger_id,
            )
        elif target_trigger_id is not None:
            target = ExtensionTarget(
                binding_id=binding_id,
                target_type=target_type,
                target_trigger_id=target_trigger_id,
                trigger_name=name,
                trigger_id=trigger_id,
            )
        else:
            # The table's check constraint rules this out.
            continue
        targets.setdefault(row_id, []).append(target)
    return targets


def stopped_error(last_error: str | None, event: dict[str, Any]) -> str | None:
    """A stopped row's error without credentials or the event's own values.

    The dispatcher already redacts credentials when it saves the error; the
    event's string values (the object key above all) are blanked here too.
    """
    if not last_error:
        return None
    event_values = [value for value in event.values() if isinstance(value, str)]
    redacted = redact_sensitive_text(last_error, sensitive_values=event_values)
    return redacted[:STOPPED_ERROR_MAX_LENGTH]


def encode_stopped_cursor(
    trigger_id: uuid.UUID, received: datetime, occurrence_key: str
) -> str:
    """Encode a forward-only stopped-events pagination cursor."""
    raw = f"{trigger_id}|{received.isoformat()}|{occurrence_key}".encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_stopped_cursor(cursor: str, trigger_id: uuid.UUID) -> tuple[datetime, str]:
    """The (received, occurrence key) a stopped events cursor points after.

    A cursor names the trigger it was issued for, so one from another
    trigger's list is refused rather than silently moving the boundary.

    Raises:
        PaginationError: If the cursor is not one this trigger's list returned.
    """
    try:
        issued_for, received, occurrence_key = (
            base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        )
        if uuid.UUID(issued_for) != trigger_id:
            raise ValueError("Cursor is for another trigger")
        return datetime.fromisoformat(received), occurrence_key
    except ValueError as e:
        raise PaginationError(
            "Invalid cursor", code=PaginationErrorCode.INVALID_CURSOR
        ) from e
