"""Queue ``table`` trigger events in the statement that writes the rows.

A row write first reads the table's metadata (``load_table_for_write``). That
same statement returns the table's online ``table`` triggers for the write's
operations, so a write to a table without one runs exactly as before: no
other statement and no other round trip.

When the table has such triggers, ``plan_table_triggers`` keeps the ones that
may fire: the organization has the ``table_triggers`` entitlement, the
trigger is not already in the writer's trigger chain, the chain is below its
limit, and the trigger's filter still compiles. ``queue_trigger_events`` then
turns the write into one statement that also inserts one ``event_outbox`` row
per (written row, matching trigger), so the events commit or roll back with
the rows. Filters are evaluated by Postgres in that statement.

A written row is an insert when it did not exist before the statement, and an
update otherwise. An update fires only when one of the columns it sets now
holds a different value. Update and upsert paths lock the target rows first
(``lock_rows``), so the statement's own read of the old rows sees the values
the write replaces.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from pydantic import TypeAdapter
from sqlalchemy.dialects.postgresql import ARRAY, UUID, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from tracecat import config
from tracecat.db.models import EventOutbox, Table, TableTrigger, Trigger, TriggerBinding
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.logger import logger
from tracecat.service import BaseWorkspaceService
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.chain import TRIGGER_CHAIN_MAX_LENGTH
from tracecat.triggers.chain_context import current_trigger_chain
from tracecat.triggers.enums import TableTriggerOperation, TriggerKind, TriggerStatus
from tracecat.triggers.table_filter import compile_stored_filter

SKIPPED_EVENT = "table_trigger.skipped"
"""Log event for a trigger a write did not evaluate, with ``reason``."""

# Columns the statement adds next to the written row's own. User columns
# cannot start with the internal prefix, so these never collide.
_ROW = "__tc_row"
_CHANGE = "__tc_change"
_INSERTED = "__tc_inserted"
_CHANGED = "__tc_changed"


@dataclass(frozen=True, slots=True)
class OnlineTableTrigger:
    """An online ``table`` trigger with an online binding, as the write reads it."""

    id: uuid.UUID
    operations: list[TableTriggerOperation]
    filter: dict[str, Any] | None
    """The stored filter (``tracecat.triggers.table_filter``), or None."""


_ONLINE_TRIGGERS = TypeAdapter(list[OnlineTableTrigger])


@dataclass(frozen=True, slots=True)
class FiringTrigger:
    """A trigger the write evaluates, with its filter compiled."""

    trigger_id: uuid.UUID
    operations: frozenset[TableTriggerOperation]
    predicate: ColumnElement[bool] | None
    """Over the row's physical column names; None matches every row."""


@dataclass(frozen=True, slots=True)
class TableTriggerPlan:
    """The triggers a write queues events for, and the chain the events carry."""

    workspace_id: uuid.UUID
    chain: tuple[uuid.UUID, ...]
    triggers: tuple[FiringTrigger, ...]


async def load_table_for_write(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    table_id: uuid.UUID,
    operations: Collection[TableTriggerOperation],
) -> tuple[Table, list[OnlineTableTrigger]]:
    """Read a table with its columns and its triggers for these operations.

    The triggers come back in the table's own row, so this is the same number
    of statements as reading the table alone.

    Raises:
        TracecatNotFoundError: The table is not in the workspace.
    """
    stmt = (
        sa.select(Table, _online_triggers(operations))
        .where(Table.id == table_id, Table.workspace_id == workspace_id)
        .options(selectinload(Table.columns))
        .execution_options(populate_existing=True)
    )
    row = (await session.execute(stmt)).tuples().one_or_none()
    if row is None:
        raise TracecatNotFoundError("Table not found")
    table, online = row
    return table, _ONLINE_TRIGGERS.validate_python(online)


def _online_triggers(
    operations: Collection[TableTriggerOperation],
) -> sa.ScalarSelect[Any]:
    """The table's online triggers for any of the operations, as a JSON array."""
    has_online_binding = (
        sa.select(TriggerBinding.id)
        .where(
            TriggerBinding.trigger_id == Trigger.id,
            TriggerBinding.workspace_id == Trigger.workspace_id,
            TriggerBinding.status == TriggerStatus.ONLINE.value,
        )
        .exists()
    )
    entry = sa.func.jsonb_build_object(
        "id",
        TableTrigger.trigger_id,
        "operations",
        TableTrigger.operations,
        "filter",
        TableTrigger.filter,
    )
    return (
        sa.select(
            sa.func.coalesce(
                sa.func.jsonb_agg(aggregate_order_by(entry, TableTrigger.trigger_id)),
                sa.text("'[]'::jsonb"),
            )
        )
        .select_from(TableTrigger)
        .join(
            Trigger,
            sa.and_(
                Trigger.id == TableTrigger.trigger_id,
                Trigger.workspace_id == TableTrigger.workspace_id,
            ),
        )
        .where(
            TableTrigger.table_id == Table.id,
            TableTrigger.workspace_id == Table.workspace_id,
            TableTrigger.operations.overlap(
                sa.cast([op.value for op in operations], ARRAY(sa.String))
            ),
            Trigger.kind == TriggerKind.TABLE.value,
            Trigger.status == TriggerStatus.ONLINE.value,
            has_online_binding,
        )
        .scalar_subquery()
    )


async def plan_table_triggers(
    service: BaseWorkspaceService,
    table: Table,
    online: Sequence[OnlineTableTrigger],
) -> TableTriggerPlan | None:
    """Keep the triggers this write may fire, or None when it fires none.

    Called only when the table has online triggers, so a write to a table
    without one never checks the entitlement or reads the chain. A trigger is
    left out, and the write still succeeds, when:

    - the organization lacks the ``table_triggers`` entitlement (all of them);
    - the writer's chain is at the limit (all of them) or already holds it:
      a trigger fires at most once per chain;
    - its filter no longer compiles (a dropped column or a changed type).
    """
    if not online:
        return None
    if not await service.has_entitlement(Entitlement.TABLE_TRIGGERS):
        logger.debug(SKIPPED_EVENT, reason="not_entitled", table_id=str(table.id))
        return None
    chain = await current_trigger_chain(service.session, service.workspace_id)
    limit = min(config.TRACECAT__TABLE_TRIGGER_CHAIN_LIMIT, TRIGGER_CHAIN_MAX_LENGTH)
    if len(chain) >= limit:
        logger.info(
            SKIPPED_EVENT,
            reason="chain_limit",
            table_id=str(table.id),
            trigger_ids=[str(trigger.id) for trigger in online],
            chain=[str(each) for each in chain],
        )
        return None
    firing: list[FiringTrigger] = []
    for trigger in online:
        if trigger.id in chain:
            logger.info(
                SKIPPED_EVENT,
                reason="chain_repeat",
                table_id=str(table.id),
                trigger_id=str(trigger.id),
                chain=[str(each) for each in chain],
            )
            continue
        try:
            predicate = (
                compile_stored_filter(trigger.filter, table.columns)
                if trigger.filter is not None
                else None
            )
        except TracecatValidationError:
            logger.info(
                SKIPPED_EVENT,
                reason="filter_error",
                table_id=str(table.id),
                trigger_id=str(trigger.id),
            )
            continue
        firing.append(
            FiringTrigger(
                trigger_id=trigger.id,
                operations=frozenset(trigger.operations),
                predicate=predicate,
            )
        )
    if not firing:
        return None
    return TableTriggerPlan(
        workspace_id=service.workspace_id, chain=chain, triggers=tuple(firing)
    )


async def lock_rows(
    session: AsyncSession, table: sa.TableClause, where: ColumnElement[bool]
) -> None:
    """Lock the rows a write is about to change, in ID order.

    The write's statement reads the old rows from its snapshot, which is taken
    after this lock, so it sees exactly the values the write replaces.
    """
    conn = await session.connection()
    await conn.execute(
        sa.select(sa.column("id"))
        .select_from(table)
        .where(where)
        .order_by(sa.column("id"))
        .with_for_update()
    )


def queue_trigger_events(
    write: sa.Insert | sa.Update,
    plan: TableTriggerPlan,
    *,
    columns: Sequence[str],
    output: Sequence[str],
    old_rows: sa.Select[Any] | None = None,
    compared: Collection[str] = (),
) -> sa.Select[Any]:
    """Wrap a row write so the same statement queues its trigger events.

    Args:
        write: The insert, update or upsert, returning ``columns``.
        plan: The triggers to evaluate.
        columns: The visible columns ``write`` returns (``id`` first).
        output: Which of them the statement returns, as ``write`` did.
        old_rows: For updates and upserts, a select of ``id`` and ``compared``
            over the rows the write may change. A written row it does not
            return is an insert. None means every written row is an insert.
        compared: The columns the write sets; an update fires only when one
            of them changed.

    Returns:
        ``WITH written AS (write), ..., queued AS (INSERT INTO event_outbox
        ...) SELECT <output> FROM written``. Postgres runs the outbox insert
        whether or not the result is read.
    """
    written = write.cte("written")
    if old_rows is None:
        inserted: ColumnElement[bool] = sa.true()
        changed: ColumnElement[bool] = sa.true()
        source: sa.FromClause = written
    else:
        old = old_rows.cte("old_rows")
        inserted = old.c.id.is_(None)
        changed = sa.or_(
            inserted,
            *(old.c[name].is_distinct_from(written.c[name]) for name in compared),
        )
        source = written.outerjoin(old, old.c.id == written.c.id)

    # One row per written row. gen_random_uuid() makes the CTE run once, so
    # every trigger's event for one change shares the change's key.
    changes = (
        sa.select(
            *(written.c[name] for name in columns),
            sa.func.to_jsonb(written.table_valued()).label(_ROW),
            sa.cast(sa.func.gen_random_uuid(), sa.Text).label(_CHANGE),
            inserted.label(_INSERTED),
            changed.label(_CHANGED),
        )
        .select_from(source)
        .cte("changes")
    )
    events = [
        sa.select(
            sa.literal(plan.workspace_id, UUID(as_uuid=True)),
            sa.literal(TriggerKind.TABLE.value, sa.String),
            sa.literal(trigger.trigger_id, UUID(as_uuid=True)),
            changes.c[_CHANGE],
            changes.c[_ROW],
            sa.literal(list(plan.chain), ARRAY(UUID(as_uuid=True))),
        )
        .select_from(changes)
        .where(
            _fires_on(trigger.operations, changes),
            # Unqualified columns: they resolve to ``changes``, the only FROM.
            trigger.predicate if trigger.predicate is not None else sa.true(),
        )
        for trigger in plan.triggers
    ]
    queued = (
        sa.insert(EventOutbox)
        .from_select(
            [
                "workspace_id",
                "kind",
                "trigger_id",
                "occurrence_key",
                "payload",
                "chain",
            ],
            sa.union_all(*events),
            include_defaults=False,
        )
        .cte("queued")
    )
    return sa.select(*(written.c[name] for name in output)).add_cte(queued)


def _fires_on(
    operations: frozenset[TableTriggerOperation], changes: sa.CTE
) -> ColumnElement[bool]:
    """Whether a written row is a change of an operation the trigger fires on."""
    inserted = changes.c[_INSERTED]
    changed = changes.c[_CHANGED]
    match (
        TableTriggerOperation.INSERT in operations,
        TableTriggerOperation.UPDATE in operations,
    ):
        case (True, True):
            return changed
        case (True, False):
            return inserted
        case _:
            return sa.and_(sa.not_(inserted), changed)
