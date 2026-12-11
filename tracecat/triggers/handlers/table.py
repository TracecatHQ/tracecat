"""Handler for ``table`` triggers."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import (
    EventOutbox,
    Table,
    TableTrigger,
    Trigger,
    TriggerBinding,
)
from tracecat.exceptions import TracecatValidationError
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.dispatch_types import Target
from tracecat.triggers.enums import (
    EventSourceKind,
    TableTriggerOperation,
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.handlers.base import (
    OUTBOX_TARGET_COLUMNS,
    BaseTriggerHandler,
    HandlerContext,
    build_outbox_targets,
    create_standalone_trigger,
    not_found,
    update_standalone_trigger,
)
from tracecat.triggers.schemas import (
    TableTriggerConfig,
    TableTriggerConfigRead,
    TriggerConfig,
    TriggerConfigRead,
    TriggerCreate,
    TriggerUpdate,
)
from tracecat.triggers.start import AGENT_TABLE_ROW_NOTICE
from tracecat.triggers.table_filter import read_filter, store_filter
from tracecat.workflow.executions.enums import TriggerType


class TableTriggerHandler(BaseTriggerHandler):
    """Trigger handler for ``table`` triggers."""

    kind: TriggerKind = TriggerKind.TABLE
    entitlement: Entitlement | None = Entitlement.TABLE_TRIGGERS
    # The settings name the table, its columns and the values it filters on.
    read_scope: str | None = "table:read"
    source_kinds: frozenset[EventSourceKind] = frozenset()
    fixed_target_message: str | None = None
    trigger_type: TriggerType = TriggerType.TABLE
    agent_event_notice: str | None = AGENT_TABLE_ROW_NOTICE

    async def read_configs(
        self, ctx: HandlerContext, trigger_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, TriggerConfigRead]:
        """Hydrate ``table`` trigger configs with table names and column filters."""
        # The table's columns load with it (one more query).
        # Settings are written with a Core upsert, so objects already in the
        # session are refreshed, not reused.
        rows = await ctx.session.execute(
            select(TableTrigger, Table)
            .join(
                Table,
                (Table.id == TableTrigger.table_id)
                & (Table.workspace_id == TableTrigger.workspace_id),
            )
            .where(
                TableTrigger.workspace_id == ctx.workspace_id,
                TableTrigger.trigger_id.in_(trigger_ids),
            )
            .execution_options(populate_existing=True)
        )
        return {
            table_trigger.trigger_id: _table_trigger_config(table_trigger, table)
            for table_trigger, table in rows.tuples()
        }

    async def create(self, ctx: HandlerContext, params: TriggerCreate) -> Trigger:
        """Create a ``table`` trigger and its settings row."""
        return await create_standalone_trigger(ctx, params, self._write_config)

    async def update(
        self, ctx: HandlerContext, trigger: Trigger, params: TriggerUpdate
    ) -> Trigger:
        """Update a ``table`` trigger and optionally replace its settings row."""
        return await update_standalone_trigger(ctx, trigger, params, self._write_config)

    async def match_outbox_rows(
        self, session: AsyncSession, row_ids: Sequence[int]
    ) -> dict[int, list[Target]]:
        """Match ``table`` outbox rows to the online bindings of their named trigger.

        The write that queued the row checked the trigger's filter and wrote
        one row per matching trigger, in ``trigger_id``; the filter is not
        checked again. The trigger still needs to be a ``table`` trigger with
        its settings, in the row's workspace, and online with an online
        binding. A trigger deleted since takes its rows with it (the key
        cascades).
        """
        if not row_ids:
            return {}
        stmt = (
            select(*OUTBOX_TARGET_COLUMNS)
            .join(
                Trigger,
                and_(
                    Trigger.id == EventOutbox.trigger_id,
                    Trigger.workspace_id == EventOutbox.workspace_id,
                ),
            )
            .join(
                TableTrigger,
                and_(
                    TableTrigger.trigger_id == Trigger.id,
                    TableTrigger.workspace_id == Trigger.workspace_id,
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
                EventOutbox.kind == TriggerKind.TABLE.value,
                Trigger.kind == TriggerKind.TABLE.value,
                Trigger.status == TriggerStatus.ONLINE.value,
                TriggerBinding.status == TriggerStatus.ONLINE.value,
            )
            .order_by(EventOutbox.id, TriggerBinding.id)
        )
        return build_outbox_targets((await session.execute(stmt)).tuples())

    async def _write_config(
        self, ctx: HandlerContext, trigger: Trigger, config: TriggerConfig
    ) -> None:
        """Insert or replace a ``table`` trigger's settings.

        The filter is checked against the table's columns and stored with
        columns named by ID. The table cannot change after create: events
        already queued for the old table would reach the new one's targets.

        Raises:
            TriggerError: ``not_found`` if the table is not in the workspace,
                ``invalid`` if the table changes or the filter does not fit it.
        """
        if not isinstance(config, TableTriggerConfig):
            raise TypeError(f"Expected TableTriggerConfig, got {type(config)}")
        current_table_id = await ctx.session.scalar(
            select(TableTrigger.table_id).where(
                TableTrigger.workspace_id == ctx.workspace_id,
                TableTrigger.trigger_id == trigger.id,
            )
        )
        if current_table_id is not None and current_table_id != config.table_id:
            raise TriggerError(
                TriggerErrorCode.INVALID,
                "A table trigger's table cannot change. Create a trigger on the"
                " other table instead.",
            )
        table = await ctx.session.scalar(
            select(Table).where(
                Table.workspace_id == ctx.workspace_id, Table.id == config.table_id
            )
        )
        if table is None:
            raise not_found("Table")
        try:
            stored_filter = (
                store_filter(config.filter, table.columns)
                if config.filter is not None
                else None
            )
        except TracecatValidationError as e:
            raise TriggerError(TriggerErrorCode.INVALID, str(e)) from e
        values = {
            "table_id": table.id,
            "operations": [operation.value for operation in config.operations],
            "filter": stored_filter,
        }
        await ctx.session.execute(
            insert(TableTrigger)
            .values(trigger_id=trigger.id, workspace_id=trigger.workspace_id, **values)
            .on_conflict_do_update(
                index_elements=[TableTrigger.trigger_id], set_=values
            )
        )


def _table_trigger_config(
    table_trigger: TableTrigger, table: Table
) -> TableTriggerConfigRead:
    """The trigger view of a ``table_trigger`` row, with current column names."""
    read = (
        read_filter(table_trigger.filter, table.columns)
        if table_trigger.filter is not None
        else None
    )
    return TableTriggerConfigRead(
        kind=TriggerKind.TABLE,
        table_id=table.id,
        table_name=table.name,
        operations=[TableTriggerOperation(each) for each in table_trigger.operations],
        filter=read.filter if read is not None else None,
        filter_error=read.error if read is not None else None,
    )
