"""Handler for ``object_storage`` triggers."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import ColumnElement, and_, exists, func, literal, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import (
    EventOutbox,
    EventSource,
    ObjectStorageTrigger,
    Trigger,
    TriggerBinding,
)
from tracecat.pagination import CursorPaginationParams
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.dispatch_types import Target
from tracecat.triggers.enums import (
    EventSourceKind,
    ProvisioningStatus,
    TriggerKind,
    TriggerStatus,
)
from tracecat.triggers.handlers.base import (
    OUTBOX_TARGET_COLUMNS,
    BaseTriggerHandler,
    HandlerContext,
    build_outbox_targets,
    check_source,
    create_standalone_trigger,
    decode_stopped_cursor,
    encode_stopped_cursor,
    stopped_error,
    update_standalone_trigger,
)
from tracecat.triggers.runs.schemas import (
    TriggerStoppedEventRead,
    TriggerStoppedEventsPage,
)
from tracecat.triggers.schemas import (
    ObjectStorageTriggerConfig,
    ObjectStorageTriggerConfigRead,
    TriggerConfig,
    TriggerConfigRead,
    TriggerCreate,
    TriggerRead,
    TriggerUpdate,
)
from tracecat.triggers.start import AGENT_EVENT_NOTICE
from tracecat.workflow.executions.enums import TriggerType


class ObjectStorageTriggerHandler(BaseTriggerHandler):
    """Trigger handler for ``object_storage`` triggers."""

    kind: TriggerKind = TriggerKind.OBJECT_STORAGE
    entitlement: Entitlement | None = Entitlement.OBJECT_TRIGGERS
    read_scope: str | None = None
    source_kinds: frozenset[EventSourceKind] = frozenset(
        {EventSourceKind.AWS_SNS, EventSourceKind.AWS_SNS_MANAGED}
    )
    fixed_target_message: str | None = None
    trigger_type: TriggerType = TriggerType.OBJECT_STORAGE
    agent_event_notice: str | None = AGENT_EVENT_NOTICE

    async def read_configs(
        self, ctx: HandlerContext, trigger_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, TriggerConfigRead]:
        """Hydrate ``object_storage`` trigger configs with their event source names."""
        rows = await ctx.session.execute(
            select(
                ObjectStorageTrigger.trigger_id,
                ObjectStorageTrigger.source_id,
                ObjectStorageTrigger.key_prefix,
                EventSource.name,
            )
            .join(
                EventSource,
                (EventSource.id == ObjectStorageTrigger.source_id)
                & (EventSource.workspace_id == ObjectStorageTrigger.workspace_id),
            )
            .where(
                ObjectStorageTrigger.workspace_id == ctx.workspace_id,
                ObjectStorageTrigger.trigger_id.in_(trigger_ids),
            )
        )
        return {
            trigger_id: ObjectStorageTriggerConfigRead(
                kind=TriggerKind.OBJECT_STORAGE,
                source_id=source_id,
                key_prefix=key_prefix,
                source_name=source_name,
            )
            for trigger_id, source_id, key_prefix, source_name in rows.tuples()
        }

    async def create(self, ctx: HandlerContext, params: TriggerCreate) -> Trigger:
        """Create an ``object_storage`` trigger and its settings row."""
        return await create_standalone_trigger(ctx, params, self._write_config)

    async def update(
        self, ctx: HandlerContext, trigger: Trigger, params: TriggerUpdate
    ) -> Trigger:
        """Update an ``object_storage`` trigger and optionally its settings row."""
        return await update_standalone_trigger(ctx, trigger, params, self._write_config)

    def source_filter(self, source_id: uuid.UUID) -> ColumnElement[bool] | None:
        """Match triggers reading from ``source_id``."""
        return exists().where(
            ObjectStorageTrigger.workspace_id == Trigger.workspace_id,
            ObjectStorageTrigger.trigger_id == Trigger.id,
            ObjectStorageTrigger.source_id == source_id,
        )

    async def list_stopped_events(
        self,
        ctx: HandlerContext,
        trigger: TriggerRead,
        params: CursorPaginationParams,
    ) -> TriggerStoppedEventsPage:
        """List stopped ``object_storage`` outbox rows matching this trigger."""
        config = trigger.config
        if not isinstance(config, ObjectStorageTriggerConfigRead):
            return TriggerStoppedEventsPage(items=[])
        filters = [
            EventOutbox.workspace_id == ctx.workspace_id,
            EventOutbox.source_id == config.source_id,
            EventOutbox.kind == TriggerKind.OBJECT_STORAGE.value,
            EventOutbox.next_attempt_at.is_(None),
            func.starts_with(EventOutbox.payload["key"].astext, config.key_prefix),
        ]
        # Paged on (received, occurrence key): the row ID comes from one
        # sequence across every workspace, so it is never shown or used.
        if params.cursor is not None:
            received, occurrence_key = decode_stopped_cursor(params.cursor, trigger.id)
            filters.append(
                tuple_(EventOutbox.created_at, EventOutbox.occurrence_key)
                < tuple_(literal(received), literal(occurrence_key))
            )
        rows = (
            (
                await ctx.session.execute(
                    select(
                        EventOutbox.occurrence_key,
                        EventOutbox.attempts,
                        EventOutbox.last_error,
                        EventOutbox.created_at,
                        # Read only to blank its values out of the error.
                        EventOutbox.payload,
                    )
                    .where(and_(*filters))
                    .order_by(
                        EventOutbox.created_at.desc(), EventOutbox.occurrence_key.desc()
                    )
                    .limit(params.limit + 1)
                )
            )
            .tuples()
            .all()
        )
        has_more = len(rows) > params.limit
        rows = rows[: params.limit]
        events = [
            TriggerStoppedEventRead(
                attempts=attempts,
                error=stopped_error(last_error, payload),
                created_at=created_at,
            )
            for _, attempts, last_error, created_at, payload in rows
        ]
        next_cursor = (
            encode_stopped_cursor(trigger.id, rows[-1][3], rows[-1][0])
            if has_more
            else None
        )
        return TriggerStoppedEventsPage(
            items=events,
            next_cursor=next_cursor,
            has_more=has_more,
            # Forward only: no previous cursor is issued.
            has_previous=False,
        )

    async def match_outbox_rows(
        self, session: AsyncSession, row_ids: Sequence[int]
    ) -> dict[int, list[Target]]:
        """Match ``object_storage`` outbox rows by source, status and key prefix.

        A binding matches when its trigger, the trigger's source and the
        binding are all online, and the object key starts with the trigger's
        prefix. A row whose payload has no key matches nothing.
        """
        if not row_ids:
            return {}
        stmt = (
            select(*OUTBOX_TARGET_COLUMNS)
            .join(
                ObjectStorageTrigger,
                and_(
                    ObjectStorageTrigger.source_id == EventOutbox.source_id,
                    ObjectStorageTrigger.workspace_id == EventOutbox.workspace_id,
                ),
            )
            .join(
                EventSource,
                and_(
                    EventSource.id == EventOutbox.source_id,
                    EventSource.workspace_id == EventOutbox.workspace_id,
                ),
            )
            .join(
                Trigger,
                and_(
                    Trigger.id == ObjectStorageTrigger.trigger_id,
                    Trigger.workspace_id == EventOutbox.workspace_id,
                ),
            )
            .join(
                TriggerBinding,
                and_(
                    TriggerBinding.trigger_id == Trigger.id,
                    TriggerBinding.workspace_id == EventOutbox.workspace_id,
                ),
            )
            .where(
                EventOutbox.id.in_(row_ids),
                EventOutbox.kind == TriggerKind.OBJECT_STORAGE.value,
                Trigger.kind == TriggerKind.OBJECT_STORAGE.value,
                EventSource.status == TriggerStatus.ONLINE.value,
                EventSource.deleted_at.is_(None),
                EventSource.provisioning_status == ProvisioningStatus.READY.value,
                Trigger.status == TriggerStatus.ONLINE.value,
                TriggerBinding.status == TriggerStatus.ONLINE.value,
                func.starts_with(
                    EventOutbox.payload["key"].astext, ObjectStorageTrigger.key_prefix
                ),
            )
            .order_by(EventOutbox.id, TriggerBinding.id)
        )
        return build_outbox_targets((await session.execute(stmt)).tuples())

    async def _write_config(
        self, ctx: HandlerContext, trigger: Trigger, config: TriggerConfig
    ) -> None:
        if not isinstance(config, ObjectStorageTriggerConfig):
            raise TypeError(f"Expected ObjectStorageTriggerConfig, got {type(config)}")
        await check_source(ctx, self.kind, self.source_kinds, config.source_id)
        values = {"source_id": config.source_id, "key_prefix": config.key_prefix}
        await ctx.session.execute(
            insert(ObjectStorageTrigger)
            .values(
                trigger_id=trigger.id,
                workspace_id=trigger.workspace_id,
                **values,
            )
            .on_conflict_do_update(
                index_elements=[ObjectStorageTrigger.trigger_id], set_=values
            )
        )
