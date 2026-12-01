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

import functools
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from pydantic import TypeAdapter, ValidationError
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

# Names the statement adds. User columns cannot start with the internal
# prefix, so these never collide with the written row's columns.
_OLD_ID = "__tc_old_id"
_OLD = "__tc_old_"
_OLD_ROW = "__tc_old_row"
_OLD_SRC = "__tc_old_src"
_INSERTED = "__tc_inserted"
_WRITTEN = "__tc_written"
_OLD_ROWS = "__tc_old_rows"


@dataclass(frozen=True, slots=True)
class OnlineTableTrigger:
    """An online ``table`` trigger with an online binding, as the write reads it."""

    id: uuid.UUID
    operations: list[TableTriggerOperation]
    filter: dict[str, Any] | None
    """The stored filter (``tracecat.triggers.table_filter``), or None."""


_ONLINE_TRIGGER = TypeAdapter(OnlineTableTrigger)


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
        sa.select(Table, _online_triggers(frozenset(operations)))
        .where(Table.id == table_id, Table.workspace_id == workspace_id)
        .options(selectinload(Table.columns))
        .execution_options(populate_existing=True)
    )
    row = (await session.execute(stmt)).tuples().one_or_none()
    if row is None:
        raise TracecatNotFoundError("Table not found")
    table, online = row
    return table, _parse_triggers(table, online)


def _parse_triggers(table: Table, online: list[Any]) -> list[OnlineTableTrigger]:
    """The triggers this version can read; any other is skipped, never the write.

    A trigger written by a newer release (an operation or filter this one
    doesn't know) must not fail writes to its table during a rolling deploy.
    """
    triggers: list[OnlineTableTrigger] = []
    for raw in online:
        try:
            triggers.append(_ONLINE_TRIGGER.validate_python(raw))
        except ValidationError:
            logger.warning(
                SKIPPED_EVENT,
                reason="metadata_error",
                table_id=str(table.id),
                trigger_id=str(raw.get("id")) if isinstance(raw, dict) else None,
            )
    return triggers


@functools.cache
def _online_triggers(
    operations: frozenset[TableTriggerOperation],
) -> sa.ScalarSelect[Any]:
    """The table's online triggers for any of the operations, as a JSON array.

    Built once per set of operations: every row write runs it, and building
    the expression costs more than the query.
    """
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
            TableTrigger.operations.overlap(sorted(op.value for op in operations)),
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
        except (TracecatValidationError, ValidationError):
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
    output: Sequence[str],
    old_rows: sa.Select[Any] | None = None,
    compared: Sequence[str] = (),
    upsert: bool = False,
) -> sa.Select[Any]:
    """Wrap a row write so the same statement queues its trigger events.

    Args:
        write: The insert, update or upsert, returning the visible columns.
        plan: The triggers to evaluate.
        output: Which columns the statement returns, as ``write`` did.
        old_rows: For updates and upserts, a select of the visible columns
            over the rows the write may change, read after they are locked.
            None means every written row is an insert.
        compared: The columns the write sets; an update fires only when one
            of them changed.
        upsert: ``write`` is an ``INSERT ... ON CONFLICT``. Each row is an
            insert or an update by its ``xmax``, which is exact even when
            another writer inserted the key after this statement's snapshot.
            Such an update has no old row to compare, so it counts as changed
            with ``previous`` set to ``null``: a real change is never missed,
            at the cost of at most one extra event when both writers wrote the
            same values.

    Returns:
        ``WITH written AS (write), old_rows AS (...), queued AS (INSERT INTO
        event_outbox SELECT ... FROM written WHERE <filter> UNION ALL ...)
        SELECT <output> FROM written``. Each queued payload is
        ``{"operation": "insert"|"update", "row": {...}, "previous": {...}|null}``.
        Postgres runs the outbox insert whether or not the result is read.
    """
    if upsert:
        # A row the statement inserted has xmax 0; one it updated, its own xid.
        write = write.returning(sa.literal_column("xmax = 0").label(_INSERTED))
    # Reserved names: user columns cannot start with the internal prefix, so
    # neither these nor the filters' unqualified columns can be shadowed.
    written = write.cte(_WRITTEN)
    source: sa.FromClause = written
    inserted: ColumnElement[bool] = (
        written.c[_INSERTED]
        if upsert
        else (sa.true() if old_rows is None else sa.false())
    )
    changed: ColumnElement[bool] = sa.true()
    row_payload: ColumnElement[Any] = sa.func.to_jsonb(written.table_valued())
    if upsert:
        row_payload = row_payload.op("-")(sa.literal(_INSERTED, sa.Text))
    operation = sa.case(
        (inserted, sa.literal(TableTriggerOperation.INSERT.value, sa.Text)),
        else_=sa.literal(TableTriggerOperation.UPDATE.value, sa.Text),
    )
    previous_payload: ColumnElement[Any] = sa.null()
    if old_rows is not None:
        # Prefixed names, so the filters' unqualified columns can only mean
        # the written row. The whole old row rides along as one record and
        # becomes JSON only for rows that pass a filter; a row with no old
        # row (inserted, or written concurrently) gets null.
        old_src = old_rows.subquery(_OLD_SRC)
        old = sa.select(
            old_src.c.id.label(_OLD_ID),
            *(old_src.c[name].label(f"{_OLD}{i}") for i, name in enumerate(compared)),
            old_src.table_valued().label(_OLD_ROW),
        ).cte(_OLD_ROWS)
        changed = sa.or_(
            inserted,
            # Updated, but not in the snapshot: written concurrently.
            old.c[_OLD_ID].is_(None),
            *(
                old.c[f"{_OLD}{i}"].is_distinct_from(written.c[name])
                for i, name in enumerate(compared)
            ),
        )
        previous_payload = sa.func.to_jsonb(old.c[_OLD_ROW])
        source = written.outerjoin(old, old.c[_OLD_ID] == written.c.id)

    payload: ColumnElement[Any] = sa.func.jsonb_build_object(
        "operation",
        operation,
        "row",
        row_payload,
        "previous",
        previous_payload,
    )

    # The payload is built only for rows that pass the filter. Each event gets
    # its own key: run IDs are per binding, and a binding has one trigger.
    events = [
        sa.select(
            sa.literal(plan.workspace_id, UUID(as_uuid=True)),
            sa.literal(TriggerKind.TABLE.value, sa.String),
            sa.literal(trigger.trigger_id, UUID(as_uuid=True)),
            sa.cast(sa.func.gen_random_uuid(), sa.Text),
            payload,
            sa.literal(list(plan.chain), ARRAY(UUID(as_uuid=True))),
        )
        .select_from(source)
        .where(
            _fires_on(trigger.operations, inserted, changed),
            trigger.predicate if trigger.predicate is not None else sa.true(),
            _still_exists(trigger.trigger_id, plan.workspace_id),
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


def _still_exists(
    trigger_id: uuid.UUID, workspace_id: uuid.UUID
) -> ColumnElement[bool]:
    """Whether the trigger still exists, holding it until the write commits.

    A trigger deleted after the table read queues nothing (the outbox row's
    key on it would fail the user's write), and one being deleted waits for
    this write, whose events its delete then removes.
    """
    return (
        sa.select(Trigger.id)
        .where(Trigger.id == trigger_id, Trigger.workspace_id == workspace_id)
        .with_for_update(read=True, key_share=True)
        .exists()
    )


def _fires_on(
    operations: frozenset[TableTriggerOperation],
    inserted: ColumnElement[bool],
    changed: ColumnElement[bool],
) -> ColumnElement[bool]:
    """Whether a written row is a change of an operation the trigger fires on."""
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
