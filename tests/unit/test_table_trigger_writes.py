"""Table row writes queue one outbox row per (changed row, matching trigger).

Writes go through ``TablesService`` against real physical tables; triggers are
created through ``TriggersService``. The outbox rows a write queued are read
back from ``event_outbox``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.scopes import ORG_ADMIN_SCOPES
from tracecat.contexts import ctx_trigger_chain
from tracecat.db.models import (
    EventOutbox,
    Organization,
    Table,
    TableTrigger,
    Trigger,
    Workflow,
    Workspace,
)
from tracecat.db.rls import set_rls_context
from tracecat.exceptions import TracecatNotFoundError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.service import BaseOrgService
from tracecat.tables import service as tables_service_module
from tracecat.tables.enums import SqlType
from tracecat.tables.exceptions import TableRowError
from tracecat.tables.row_changes import wrap_row_write
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableColumnUpdate,
    TableCreate,
    TableRowInsert,
    TableUpdate,
)
from tracecat.tables.service import BaseTablesService, TablesService
from tracecat.tables.triggers import load_table_for_write
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    TableTriggerOperation,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.schemas import (
    TableTriggerConfig,
    TriggerBindingCreate,
    TriggerBindingUpdate,
    TriggerCreate,
    TriggerUpdate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

INSERT = TableTriggerOperation.INSERT
UPDATE = TableTriggerOperation.UPDATE
HIGH = {"field": "severity", "op": "eq", "value": "high"}


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """No MinIO needed."""
    yield


@pytest.fixture
def entitlements() -> set[Entitlement]:
    return set(Entitlement)


@dataclass
class EntitlementChecks:
    calls: list[Entitlement]


@pytest.fixture(autouse=True)
def entitlement_checks(
    monkeypatch: pytest.MonkeyPatch, entitlements: set[Entitlement]
) -> EntitlementChecks:
    checks = EntitlementChecks(calls=[])

    async def _entitled(self: BaseOrgService, entitlement: Entitlement) -> bool:
        checks.calls.append(entitlement)
        return entitlement in entitlements

    monkeypatch.setattr(BaseOrgService, "has_entitlement", _entitled)
    return checks


@pytest.fixture
def tables(session: AsyncSession, svc_admin_role: Role) -> TablesService:
    return TablesService(session=session, role=svc_admin_role)


@pytest.fixture
def triggers(session: AsyncSession, svc_admin_role: Role) -> TriggersService:
    return TriggersService(session, svc_admin_role)


@pytest.fixture
async def table(tables: TablesService) -> Table:
    table = await tables.create_table(
        TableCreate(
            name=f"alerts_{uuid.uuid4().hex[:6]}",
            columns=[
                TableColumnCreate(name="key", type=SqlType.TEXT, is_index=True),
                TableColumnCreate(name="severity", type=SqlType.TEXT),
                TableColumnCreate(name="score", type=SqlType.INTEGER),
            ],
        )
    )
    return table


@pytest.fixture
async def workflow(session: AsyncSession, svc_workspace: Workspace) -> Workflow:
    workflow = Workflow(workspace_id=svc_workspace.id, title="On row", description="")
    session.add(workflow)
    await session.commit()
    return workflow


class WriterChain:
    """The writer's trigger chain, as an action's executor token carries it."""

    def set(self, ids: Sequence[uuid.UUID]) -> None:
        ctx_trigger_chain.set(tuple(ids))


@pytest.fixture
def chain() -> Iterator[WriterChain]:
    token = ctx_trigger_chain.set(())
    yield WriterChain()
    ctx_trigger_chain.reset(token)


async def _trigger(
    triggers: TriggersService,
    table: Table,
    workflow: Workflow,
    filter: dict[str, Any] | None = None,
    operations: list[TableTriggerOperation] | None = None,
) -> uuid.UUID:
    """An online table trigger with an online workflow binding."""
    created = await triggers.create_trigger(
        TriggerCreate(
            name=f"t-{uuid.uuid4().hex[:6]}",
            status=TriggerStatus.ONLINE,
            config=TableTriggerConfig.model_validate(
                {
                    "kind": "table",
                    "table_id": table.id,
                    "operations": operations or [INSERT, UPDATE],
                    "filter": filter,
                }
            ),
        )
    )
    await triggers.create_binding(created.id, _workflow_binding(workflow))
    return created.id


def _workflow_binding(workflow: Workflow) -> TriggerBindingCreate:
    return TriggerBindingCreate(
        target=WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW,
            workflow_id=WorkflowUUID.new(workflow.id),
        )
    )


@dataclass(frozen=True, slots=True)
class Queued:
    trigger_id: uuid.UUID
    payload: dict[str, Any]
    occurrence_key: str
    chain: list[uuid.UUID]


async def _queued(session: AsyncSession) -> list[Queued]:
    rows = await session.execute(
        select(
            EventOutbox.trigger_id,
            EventOutbox.payload,
            EventOutbox.occurrence_key,
            EventOutbox.chain,
            EventOutbox.kind,
            EventOutbox.source_id,
        )
        .where(EventOutbox.kind == "table")
        .order_by(EventOutbox.id)
    )
    result: list[Queued] = []
    for trigger_id, payload, key, chain, kind, source_id in rows.tuples():
        assert kind == "table"
        assert source_id is None
        assert trigger_id is not None
        result.append(Queued(trigger_id, payload, key, list(chain)))
    return result


async def _clear(session: AsyncSession) -> None:
    await session.execute(sa.delete(EventOutbox))
    await session.commit()


async def _insert(tables: TablesService, table: Table, **data: Any) -> dict[str, Any]:
    return await tables.insert_row(table, TableRowInsert(data=data))


# Inserts


async def test_a_table_without_triggers_queues_nothing_and_checks_nothing(
    tables: TablesService,
    session: AsyncSession,
    table: Table,
    entitlement_checks: EntitlementChecks,
) -> None:
    # Row history also wraps writes; with it off the write reads no old rows.
    table = await tables.update_table(table, TableUpdate(audit_enabled=False))
    statements: list[str] = []

    def _record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    engine = session.bind.sync_engine  # pyright: ignore[reportAttributeAccessIssue]
    event.listen(engine, "before_cursor_execute", _record)
    try:
        row = await _insert(tables, table, key="a", severity="high", score=1)
        await tables.update_row(table, row["id"], {"score": 2})
        await tables.batch_insert_rows(table, [{"key": "b", "severity": "high"}])
        await tables.batch_update_rows(table, [row["id"]], {"score": 3})
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    assert await _queued(session) == []
    assert entitlement_checks.calls == []
    # No outbox write, no row lock, no old rows, no history and no chain
    # lookup: the write is only wrapped to select what it returns.
    assert not [s for s in statements if "event_outbox" in s or "agent_session" in s]
    assert not [s for s in statements if "FOR UPDATE" in s and table.name in s]
    assert not [
        s for s in statements if "__tc_old_rows" in s or "table_row_change" in s
    ]


@pytest.mark.parametrize(
    ("filter", "matches"),
    [
        (None, True),
        (HIGH, True),
        ({"field": "severity", "op": "eq", "value": "low"}, False),
        ({"field": "severity", "op": "ne", "value": "low"}, True),
        ({"field": "severity", "op": "in", "value": ["low", "high"]}, True),
        ({"field": "severity", "op": "not_in", "value": ["high"]}, False),
        ({"field": "severity", "op": "contains", "value": "ig"}, True),
        ({"field": "severity", "op": "starts_with", "value": "lo"}, False),
        ({"field": "score", "op": "gt", "value": 5}, True),
        ({"field": "score", "op": "gte", "value": 8}, False),
        ({"field": "score", "op": "lt", "value": 7}, False),
        ({"field": "score", "op": "lte", "value": 7}, True),
        ({"field": "score", "op": "is_null"}, False),
        ({"not": {"field": "score", "op": "is_null"}}, True),
        ({"and": [HIGH, {"field": "score", "op": "gt", "value": 9}]}, False),
        ({"or": [{"field": "score", "op": "gt", "value": 9}, HIGH]}, True),
        ({"not": HIGH}, False),
    ],
)
async def test_an_insert_queues_one_event_when_the_filter_matches(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
    filter: dict[str, Any] | None,
    matches: bool,
) -> None:
    trigger_id = await _trigger(triggers, table, workflow, filter)

    row = await _insert(tables, table, key="a", severity="high", score=7)

    queued = await _queued(session)
    if not matches:
        assert queued == []
        return
    (event_row,) = queued
    assert event_row.trigger_id == trigger_id
    assert event_row.chain == []
    assert set(event_row.payload) == {"operation", "row", "previous"}
    assert event_row.payload["operation"] == "insert"
    assert event_row.payload["previous"] is None
    # The row as written, as the API returned it.
    written = event_row.payload["row"]
    assert written["id"] == str(row["id"])
    assert written["key"] == "a"
    assert written["severity"] == "high"
    assert written["score"] == 7
    assert set(written) == {
        "id",
        "created_at",
        "updated_at",
        "key",
        "severity",
        "score",
    }


async def test_an_insert_returns_the_row_as_before(
    tables: TablesService,
    triggers: TriggersService,
    table: Table,
    workflow: Workflow,
) -> None:
    await _trigger(triggers, table, workflow, HIGH)
    row = await _insert(tables, table, key="a", severity="high", score=7)
    assert set(row) == {"id", "created_at", "updated_at", "key", "severity", "score"}
    assert (await tables.get_row(table, row["id"]))["score"] == 7


async def test_operations_select_insert_or_update(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    on_insert = await _trigger(triggers, table, workflow, None, [INSERT])
    on_update = await _trigger(triggers, table, workflow, None, [UPDATE])

    row = await _insert(tables, table, key="a", severity="low", score=1)
    assert [q.trigger_id for q in await _queued(session)] == [on_insert]
    await _clear(session)

    await tables.update_row(table, row["id"], {"severity": "high"})
    assert [q.trigger_id for q in await _queued(session)] == [on_update]


async def test_several_triggers_each_queue_one_event_per_change(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    first = await _trigger(triggers, table, workflow, HIGH)
    second = await _trigger(triggers, table, workflow, None)
    unmatched = await _trigger(
        triggers, table, workflow, {"field": "score", "op": "gt", "value": 100}
    )

    await _insert(tables, table, key="a", severity="high", score=1)
    await _insert(tables, table, key="b", severity="high", score=1)

    queued = await _queued(session)
    assert sorted(q.trigger_id for q in queued) == sorted([first, second] * 2)
    assert unmatched not in {q.trigger_id for q in queued}
    # A key per (trigger, change): run IDs come from the binding and the key.
    assert len({q.occurrence_key for q in queued}) == 4


async def test_an_offline_trigger_or_binding_queues_nothing(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    created = await triggers.create_trigger(
        TriggerCreate(
            name="offline",
            config=TableTriggerConfig.model_validate(
                {"kind": "table", "table_id": table.id, "operations": [INSERT]}
            ),
        )
    )
    trigger_id = created.id
    binding = await triggers.create_binding(trigger_id, _workflow_binding(workflow))
    # Trigger offline, binding online.
    await _insert(tables, table, key="a", severity="high")
    assert await _queued(session) == []

    await triggers.update_trigger(
        trigger_id, TriggerUpdate(status=TriggerStatus.ONLINE)
    )
    await triggers.update_binding(
        trigger_id, binding.id, TriggerBindingUpdate(status=TriggerStatus.OFFLINE)
    )
    await _insert(tables, table, key="b", severity="high")
    assert await _queued(session) == []


# Updates


async def test_an_update_that_changes_nothing_fires_nothing(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    row = await _insert(tables, table, key="a", severity="high", score=1)
    trigger_id = await _trigger(triggers, table, workflow, HIGH, [UPDATE])

    await tables.update_row(table, row["id"], {"severity": "high", "score": 1})
    assert await _queued(session) == []

    updated = await tables.update_row(table, row["id"], {"score": 2})
    (queued,) = await _queued(session)
    assert queued.trigger_id == trigger_id
    assert queued.payload["operation"] == "update"
    assert queued.payload["row"]["score"] == 2
    assert queued.payload["row"]["severity"] == "high"
    assert queued.payload["previous"]["score"] == 1
    assert queued.payload["previous"]["severity"] == "high"
    assert queued.payload["previous"]["key"] == "a"
    assert set(queued.payload["previous"]) == set(queued.payload["row"])
    assert updated["score"] == 2


async def test_an_update_is_matched_on_the_new_row(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    row = await _insert(tables, table, key="a", severity="low", score=1)
    await _trigger(triggers, table, workflow, HIGH, [UPDATE])

    await tables.update_row(table, row["id"], {"score": 2})
    assert await _queued(session) == []

    # Moving a row into the filter fires with the pre-write values in previous.
    await tables.update_row(table, row["id"], {"severity": "high"})
    (entered,) = await _queued(session)
    assert entered.payload["operation"] == "update"
    assert entered.payload["row"]["severity"] == "high"
    assert entered.payload["row"]["score"] == 2
    assert entered.payload["previous"]["severity"] == "low"
    assert entered.payload["previous"]["score"] == 2
    await _clear(session)

    # Moving a row out of the filter fires nothing.
    await tables.update_row(table, row["id"], {"severity": "low"})
    assert await _queued(session) == []


async def test_previous_matches_insert_row_formatting_across_column_types(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    workflow: Workflow,
) -> None:
    typed = await tables.create_table(
        TableCreate(
            name=f"typed_{uuid.uuid4().hex[:6]}",
            columns=[
                TableColumnCreate(name="label", type=SqlType.TEXT),
                TableColumnCreate(name="count", type=SqlType.INTEGER),
                TableColumnCreate(name="amount", type=SqlType.NUMERIC),
                TableColumnCreate(name="active", type=SqlType.BOOLEAN),
                TableColumnCreate(name="day", type=SqlType.DATE),
                TableColumnCreate(name="seen_at", type=SqlType.TIMESTAMPTZ),
                TableColumnCreate(
                    name="status", type=SqlType.SELECT, options=["open", "closed"]
                ),
                TableColumnCreate(
                    name="tags", type=SqlType.MULTI_SELECT, options=["a", "b"]
                ),
                TableColumnCreate(name="meta", type=SqlType.JSONB),
            ],
        )
    )
    await _trigger(triggers, typed, workflow)

    row = await _insert(
        tables,
        typed,
        label="one",
        count=42,
        amount="12.50",
        active=True,
        day="2026-12-01",
        seen_at="2026-12-01T12:00:00Z",
        status="open",
        tags=["a"],
        meta={"nested": [1, True, None]},
    )
    (insert_event,) = await _queued(session)
    assert insert_event.payload["operation"] == "insert"
    assert insert_event.payload["previous"] is None
    await _clear(session)

    await tables.update_row(typed, row["id"], {"status": "closed"})
    (update_event,) = await _queued(session)
    assert update_event.payload["operation"] == "update"
    assert update_event.payload["previous"] == insert_event.payload["row"]
    assert update_event.payload["row"]["status"] == "closed"
    assert update_event.payload["row"]["meta"] == {"nested": [1, True, None]}


async def test_an_update_of_a_missing_row_still_raises(
    tables: TablesService,
    triggers: TriggersService,
    table: Table,
    workflow: Workflow,
) -> None:
    await _trigger(triggers, table, workflow, None, [UPDATE])
    with pytest.raises(TracecatNotFoundError):
        await tables.update_row(table, uuid.uuid4(), {"score": 2})


async def test_a_batch_update_fires_for_changed_rows_only(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    same = await _insert(tables, table, key="a", severity="high", score=5)
    changed = await _insert(tables, table, key="b", severity="high", score=1)
    await _trigger(triggers, table, workflow, None, [UPDATE])

    count = await tables.batch_update_rows(
        table, [same["id"], changed["id"]], {"score": 5}
    )

    assert count == 2
    (queued,) = await _queued(session)
    assert queued.payload["operation"] == "update"
    assert queued.payload["row"]["key"] == "b"
    assert queued.payload["row"]["score"] == 5
    assert queued.payload["previous"]["key"] == "b"
    assert queued.payload["previous"]["score"] == 1
    assert queued.payload["previous"]["severity"] == "high"


# Upserts and batches


async def test_an_upsert_counts_as_the_insert_or_update_it_was(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    on_insert = await _trigger(triggers, table, workflow, None, [INSERT])
    on_update = await _trigger(triggers, table, workflow, None, [UPDATE])

    async def upsert(**data: Any) -> dict[str, Any]:
        return await tables.insert_row(table, TableRowInsert(data=data, upsert=True))

    await upsert(key="a", severity="low")
    (inserted_event,) = await _queued(session)
    assert inserted_event.trigger_id == on_insert
    assert inserted_event.payload["operation"] == "insert"
    assert inserted_event.payload["row"]["severity"] == "low"
    assert inserted_event.payload["previous"] is None
    await _clear(session)

    unchanged = await upsert(key="a", severity="low")
    assert await _queued(session) == []

    row = await upsert(key="a", severity="high")
    (queued,) = await _queued(session)
    assert queued.trigger_id == on_update
    assert queued.payload["operation"] == "update"
    assert queued.payload["row"]["severity"] == "high"
    assert queued.payload["previous"]["severity"] == "low"
    assert queued.payload["previous"]["key"] == "a"
    assert (
        datetime.fromisoformat(queued.payload["previous"]["updated_at"])
        == unchanged["updated_at"]
    )
    assert set(queued.payload["previous"]) == set(inserted_event.payload["row"])
    assert row["severity"] == "high"


async def test_a_batch_insert_of_mixed_rows_queues_the_matching_ones(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    trigger_id = await _trigger(triggers, table, workflow, HIGH, [INSERT])

    # Two column sets: the batch writes them in two statements.
    count = await tables.batch_insert_rows(
        table,
        [
            {"key": "a", "severity": "high", "score": 1},
            {"key": "b", "severity": "low", "score": 1},
            {"key": "c", "severity": "high"},
            {"key": "d", "severity": "low"},
        ],
    )

    assert count == 4
    queued = await _queued(session)
    assert sorted(q.payload["row"]["key"] for q in queued) == ["a", "c"]
    assert all(
        q.payload["operation"] == "insert" and q.payload["previous"] is None
        for q in queued
    )
    assert {q.trigger_id for q in queued} == {trigger_id}
    assert len({q.occurrence_key for q in queued}) == 2


async def test_a_batch_upsert_fires_per_row_as_insert_or_changed_update(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    await tables.batch_insert_rows(
        table,
        [
            {"key": "same", "severity": "low", "score": 1},
            {"key": "changed", "severity": "low", "score": 1},
        ],
    )
    on_insert = await _trigger(triggers, table, workflow, None, [INSERT])
    on_update = await _trigger(triggers, table, workflow, None, [UPDATE])

    count = await tables.batch_insert_rows(
        table,
        [
            {"key": "same", "severity": "low", "score": 1},
            {"key": "changed", "severity": "low", "score": 2},
            {"key": "new", "severity": "low", "score": 1},
        ],
        upsert=True,
    )

    assert count == 3
    by_key = {q.payload["row"]["key"]: q for q in await _queued(session)}
    assert set(by_key) == {"changed", "new"}
    assert by_key["changed"].trigger_id == on_update
    assert by_key["changed"].payload["operation"] == "update"
    assert by_key["changed"].payload["row"]["score"] == 2
    assert by_key["changed"].payload["previous"]["score"] == 1
    assert by_key["changed"].payload["previous"]["severity"] == "low"
    assert by_key["new"].trigger_id == on_insert
    assert by_key["new"].payload["operation"] == "insert"
    assert by_key["new"].payload["previous"] is None


async def test_wide_batch_upserts_with_large_filters_stay_within_the_bind_limit(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    workflow: Workflow,
) -> None:
    # 1,000 rows of 32 values, plus each row's key to find its old row, bind
    # 33,000 parameters, and five filters of 1,000 values bind 5,000 more:
    # the statements must split around both, not just the rows.
    names = [f"c{i}" for i in range(31)]
    table = await tables.create_table(
        TableCreate(
            name=f"wide_{uuid.uuid4().hex[:6]}",
            columns=[
                TableColumnCreate(name="key", type=SqlType.TEXT, is_index=True),
                *(TableColumnCreate(name=name, type=SqlType.TEXT) for name in names),
            ],
        )
    )
    values = [f"v{i}" for i in range(1000)]
    for _ in range(5):
        await _trigger(
            triggers, table, workflow, {"field": "c0", "op": "in", "value": values}
        )
    rows = [{"key": str(i), **dict.fromkeys(names, "v1")} for i in range(1000)]

    assert await tables.batch_insert_rows(table, rows, upsert=True) == 1000
    assert len(await _queued(session)) == 5000


# Chains


async def test_a_trigger_already_in_the_chain_is_skipped(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
    chain: WriterChain,
) -> None:
    repeat = await _trigger(triggers, table, workflow)
    other = await _trigger(triggers, table, workflow)
    upstream = uuid.uuid4()
    chain.set([upstream, repeat])

    await _insert(tables, table, key="a", severity="high")

    (queued,) = await _queued(session)
    assert queued.trigger_id == other
    # The event carries the writer's chain; the dispatcher appends the trigger.
    assert queued.chain == [upstream, repeat]


async def test_a_chain_at_the_limit_fires_nothing(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
    chain: WriterChain,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _trigger(triggers, table, workflow)
    monkeypatch.setattr(config, "TRACECAT__TABLE_TRIGGER_CHAIN_LIMIT", 3)

    chain.set([uuid.uuid4() for _ in range(2)])
    await _insert(tables, table, key="a", severity="high")
    assert len(await _queued(session)) == 1
    await _clear(session)

    chain.set([uuid.uuid4() for _ in range(3)])
    row = await _insert(tables, table, key="b", severity="high")
    assert await _queued(session) == []
    # The write itself still happened.
    assert (await tables.get_row(table, row["id"]))["key"] == "b"


async def test_the_default_limit_is_ten(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
    chain: WriterChain,
) -> None:
    assert config.TRACECAT__TABLE_TRIGGER_CHAIN_LIMIT == 10
    await _trigger(triggers, table, workflow)
    chain.set([uuid.uuid4() for _ in range(9)])
    await _insert(tables, table, key="a", severity="high")
    assert len(await _queued(session)) == 1
    await _clear(session)
    chain.set([uuid.uuid4() for _ in range(10)])
    await _insert(tables, table, key="b", severity="high")
    assert await _queued(session) == []


# Flag off and broken filters


@pytest.mark.parametrize("entitlements", [set()])
async def test_without_the_entitlement_writes_queue_nothing(
    tables: TablesService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
    svc_admin_role: Role,
    entitlements: set[Entitlement],
) -> None:
    # Created while entitled (the plan changed since).
    entitlements.add(Entitlement.TABLE_TRIGGERS)
    await _trigger(TriggersService(session, svc_admin_role), table, workflow)
    entitlements.clear()

    row = await _insert(tables, table, key="a", severity="high", score=1)
    await tables.update_row(table, row["id"], {"score": 2})
    await tables.batch_insert_rows(table, [{"key": "b", "severity": "high"}])

    assert await _queued(session) == []
    assert (await tables.get_row(table, row["id"]))["score"] == 2


async def test_a_dropped_column_disables_the_trigger_but_not_the_write(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    await _trigger(
        triggers, table, workflow, {"field": "score", "op": "gt", "value": 0}
    )
    working = await _trigger(triggers, table, workflow, HIGH)
    (score,) = [c for c in table.columns if c.name == "score"]
    await tables.delete_column(score)
    # A new column under the old name is never matched by the old filter.
    await tables.create_column(
        table, TableColumnCreate(name="score", type=SqlType.INTEGER)
    )

    row = await _insert(tables, table, key="a", severity="high", score=5)

    assert row["score"] == 5
    assert [q.trigger_id for q in await _queued(session)] == [working]


async def test_a_renamed_column_stays_matched(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    await _trigger(triggers, table, workflow, HIGH)
    (severity,) = [c for c in table.columns if c.name == "severity"]
    await tables.update_column(severity, TableColumnUpdate(name="level"))

    await _insert(tables, table, key="a", level="high")
    await _insert(tables, table, key="b", level="low")

    assert [q.payload["row"]["key"] for q in await _queued(session)] == ["a"]


async def test_columns_named_like_the_statement_s_own_names_keep_the_full_row(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    workflow: Workflow,
) -> None:
    table = await tables.create_table(
        TableCreate(
            name=f"shadow_{uuid.uuid4().hex[:6]}",
            columns=[
                TableColumnCreate(name="written", type=SqlType.TEXT),
                TableColumnCreate(name="old_rows", type=SqlType.TEXT),
                TableColumnCreate(name="operation", type=SqlType.TEXT),
                TableColumnCreate(name="row", type=SqlType.TEXT),
                TableColumnCreate(name="previous", type=SqlType.TEXT),
                TableColumnCreate(name="key", type=SqlType.TEXT, is_index=True),
            ],
        )
    )
    await _trigger(triggers, table, workflow)

    await _insert(
        tables,
        table,
        key="a",
        written="example",
        operation="op-1",
        row="row-1",
        previous="prev-1",
    )
    await _insert(tables, table, key="b")
    await tables.insert_row(
        table,
        TableRowInsert(
            data={
                "key": "a",
                "written": "changed",
                "operation": "op-2",
                "row": "row-2",
                "previous": "prev-2",
            },
            upsert=True,
        ),
    )

    payloads = [q.payload for q in await _queued(session)]
    assert [p["operation"] for p in payloads] == ["insert", "insert", "update"]
    assert [p["row"]["key"] for p in payloads] == ["a", "b", "a"]
    assert [p["row"]["written"] for p in payloads] == ["example", None, "changed"]
    assert payloads[0]["previous"] is None
    assert payloads[1]["previous"] is None
    assert payloads[2]["previous"]["written"] == "example"
    assert payloads[2]["previous"]["operation"] == "op-1"
    assert payloads[2]["previous"]["row"] == "row-1"
    assert payloads[2]["previous"]["previous"] == "prev-1"
    assert all("__tc_inserted" not in p["row"] for p in payloads)
    assert "__tc_inserted" not in payloads[2]["previous"]


async def test_an_upsert_of_a_row_the_snapshot_missed_is_an_update(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two upserts of a new key at once: the second updates a row it never saw.

    It is an update (by ``xmax``), and with no old values to compare it fires
    as changed with ``previous`` null: an extra event, never a missed one.
    """
    await _insert(tables, table, key="a", severity="low")
    on_insert = await _trigger(triggers, table, workflow, None, [INSERT])
    on_update = await _trigger(triggers, table, workflow, None, [UPDATE])

    def hide_old_rows(*args: Any, **kwargs: Any) -> Any:
        # As if another writer inserted the key after this statement's snapshot.
        if (old_rows := kwargs.get("old_rows")) is not None:
            kwargs["old_rows"] = old_rows.where(sa.false())
        return wrap_row_write(*args, **kwargs)

    monkeypatch.setattr(tables_service_module, "wrap_row_write", hide_old_rows)

    await tables.insert_row(
        table, TableRowInsert(data={"key": "a", "severity": "low"}, upsert=True)
    )
    await tables.batch_insert_rows(
        table, [{"key": "a", "severity": "low"}], upsert=True
    )

    # The update is seen as one, and with no old row to compare, as changed.
    queued = await _queued(session)
    assert [q.trigger_id for q in queued] == [on_update, on_update]
    assert all(
        q.payload["operation"] == "update" and q.payload["previous"] is None
        for q in queued
    )
    assert on_insert not in {q.trigger_id for q in queued}


async def test_a_trigger_deleted_after_the_table_read_queues_nothing(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted = await _trigger(triggers, table, workflow)
    kept = await _trigger(triggers, table, workflow)

    async def read_then_delete(*args: Any, **kwargs: Any) -> Any:
        result = await load_table_for_write(*args, **kwargs)
        # Deleted between the read that found it and the write statement.
        await session.execute(sa.delete(Trigger).where(Trigger.id == deleted))
        return result

    monkeypatch.setattr(tables_service_module, "load_table_for_write", read_then_delete)

    row = await _insert(tables, table, key="a", severity="high")

    assert row["key"] == "a"
    assert [q.trigger_id for q in await _queued(session)] == [kept]


@pytest.mark.parametrize(
    "stored",
    [
        {"operations": ["insert", "delete"]},
        {"filter": {"bogus": 1}},
    ],
)
async def test_trigger_settings_this_version_cannot_read_skip_only_that_trigger(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
    stored: dict[str, Any],
) -> None:
    unreadable = await _trigger(triggers, table, workflow)
    readable = await _trigger(triggers, table, workflow)
    # As a newer release might write them during a rolling deploy.
    await session.execute(
        sa.update(TableTrigger)
        .where(TableTrigger.trigger_id == unreadable)
        .values(**stored)
    )
    await session.commit()

    row = await _insert(tables, table, key="a", severity="high")

    assert row["key"] == "a"
    assert [q.trigger_id for q in await _queued(session)] == [readable]


async def test_a_failed_write_queues_nothing(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
) -> None:
    await _trigger(triggers, table, workflow)
    await _insert(tables, table, key="a", severity="high")
    await _clear(session)
    with pytest.raises(TableRowError):
        await _insert(tables, table, key="a", severity="high")
    await session.rollback()
    assert await _queued(session) == []


# Row-level security


@pytest.fixture(scope="session")
def writer_role_name() -> Iterator[str]:
    """A login role without BYPASSRLS, so tenant policies apply to it."""
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "master").replace("-", "_")
    role_name = f"rls_writer_{worker_id}_{uuid.uuid4().hex[:8]}"
    engine = create_engine(TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(text(f'CREATE ROLE "{role_name}" NOBYPASSRLS'))
        yield role_name
    finally:
        with engine.connect() as conn:
            conn.execute(text(f'DROP OWNED BY "{role_name}"'))
            conn.execute(text(f'DROP ROLE IF EXISTS "{role_name}"'))
        engine.dispose()


async def test_writes_queue_events_with_row_level_security_on(
    tables: TablesService,
    triggers: TriggersService,
    session: AsyncSession,
    table: Table,
    workflow: Workflow,
    svc_admin_role: Role,
    svc_workspace: Workspace,
    writer_role_name: str,
) -> None:
    trigger_id = await _trigger(triggers, table, workflow, HIGH)
    schema = tables._get_schema_name()
    for grant in (
        f'GRANT USAGE ON SCHEMA public, "{schema}" TO "{writer_role_name}"',
        f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "{writer_role_name}"',
        f'GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO "{writer_role_name}"',
        f'GRANT SELECT, INSERT, UPDATE ON "{schema}"."{table.name}" TO "{writer_role_name}"',
    ):
        await session.execute(text(grant))
    await session.commit()

    async def as_writer(role: Role) -> None:
        await session.execute(text(f'SET ROLE "{writer_role_name}"'))
        await set_rls_context(
            session,
            org_id=role.organization_id,
            workspace_id=role.workspace_id,
            user_id=role.user_id,
            bypass=False,
        )

    try:
        await as_writer(svc_admin_role)
        row = await tables.insert_row(
            table, TableRowInsert(data={"key": "a", "severity": "high"}), commit=False
        )
        await tables.update_row(table, row["id"], {"score": 3})
        await session.execute(text("RESET ROLE"))
    finally:
        await session.execute(text("RESET ROLE"))
    await session.commit()

    queued = await _queued(session)
    assert [q.trigger_id for q in queued] == [trigger_id, trigger_id]
    assert [q.payload["operation"] for q in queued] == ["insert", "update"]
    assert [q.payload["row"]["score"] for q in queued] == [None, 3]
    assert queued[0].payload["previous"] is None
    assert queued[1].payload["previous"]["score"] is None
    assert queued[1].payload["previous"]["severity"] == "high"
    assert queued[1].payload["previous"] == queued[0].payload["row"]
    assert (
        await session.scalar(
            select(sa.func.count())
            .select_from(EventOutbox)
            .where(
                EventOutbox.workspace_id != svc_workspace.id,
                EventOutbox.kind == "table",
            )
        )
        == 0
    )


async def test_previous_equals_pre_write_row_under_concurrent_updates() -> None:
    """Two sessions updating the same row serialize on ``FOR UPDATE``.

    The second session takes its snapshot after acquiring the lock, so its
    ``previous`` holds the first session's committed row, not the stale row
    from before the lock wait.
    """
    engine = create_async_engine(
        TEST_DB_CONFIG.test_url,
        isolation_level="READ COMMITTED",
        poolclass=NullPool,
    )
    maker = async_sessionmaker(engine, expire_on_commit=False)
    org_id: uuid.UUID | None = None
    live_table: Table | None = None
    live_role: Role | None = None
    trigger_id: uuid.UUID | None = None
    try:
        async with maker() as setup:
            await setup.execute(text("SET LOCAL lock_timeout = '10s'"))
            slug = f"conc-org-{uuid.uuid4().hex[:6]}"
            org = Organization(name=slug, slug=slug)
            setup.add(org)
            await setup.flush()
            org_id = org.id
            ws = Workspace(name="conc-ws", organization_id=org.id)
            setup.add(ws)
            await setup.flush()
            live_workflow = Workflow(
                workspace_id=ws.id, title="Concurrent", description=""
            )
            setup.add(live_workflow)
            await setup.commit()

            live_role = Role(
                type="user",
                workspace_id=ws.id,
                organization_id=org.id,
                user_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=ORG_ADMIN_SCOPES,
            )
            live_tables = TablesService(session=setup, role=live_role)
            live_table = await live_tables.create_table(
                TableCreate(
                    name=f"conc_{uuid.uuid4().hex[:6]}",
                    columns=[
                        TableColumnCreate(name="key", type=SqlType.TEXT, is_index=True),
                        TableColumnCreate(name="severity", type=SqlType.TEXT),
                        TableColumnCreate(name="score", type=SqlType.INTEGER),
                    ],
                )
            )
            live_triggers = TriggersService(setup, live_role)
            trigger_id = await _trigger(
                live_triggers, live_table, live_workflow, None, [UPDATE]
            )
            row = await _insert(
                live_tables, live_table, key="a", severity="high", score=1
            )
            await setup.execute(
                sa.delete(EventOutbox).where(EventOutbox.trigger_id == trigger_id)
            )
            await setup.commit()

        async with maker() as s1, maker() as s2, maker() as observer:
            await s1.execute(text("SET LOCAL lock_timeout = '10s'"))
            await s2.execute(text("SET LOCAL lock_timeout = '10s'"))
            # Stay in s2's transaction so pg_backend_pid() stays on the same connection.
            s2_pid = await s2.scalar(text("SELECT pg_backend_pid()"))

            # Session 1 locks and updates score 1 -> 2 without committing yet.
            svc1 = BaseTablesService(session=s1, role=live_role)
            await svc1.update_row(live_table, row["id"], {"score": 2})

            # Session 2 tries to update score -> 3 and blocks on lock_rows.
            svc2 = TablesService(session=s2, role=live_role)
            second = asyncio.create_task(
                svc2.update_row(live_table, row["id"], {"score": 3})
            )
            try:
                # Wait until session 2 is blocked on a lock in Postgres.
                waiting: str | None = None
                for _ in range(100):
                    waiting = await observer.scalar(
                        text(
                            "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                        ),
                        {"pid": s2_pid},
                    )
                    if waiting == "Lock":
                        break
                    await asyncio.sleep(0.02)
                assert waiting == "Lock"
                assert not second.done()

                # Session 1 commits; session 2 unblocks and sees score=2 as previous.
                await s1.commit()
                await second
            finally:
                if not second.done():
                    await s1.rollback()
                    second.cancel()
                    with contextlib.suppress(BaseException):
                        await second

        async with maker() as verify:
            rows = (
                (
                    await verify.execute(
                        select(EventOutbox.payload)
                        .where(EventOutbox.trigger_id == trigger_id)
                        .order_by(EventOutbox.id)
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 2
        first_payload, second_payload = rows
        assert first_payload["operation"] == "update"
        assert first_payload["previous"]["score"] == 1
        assert first_payload["row"]["score"] == 2
        assert second_payload["operation"] == "update"
        assert second_payload["previous"] == first_payload["row"]
        assert second_payload["row"]["score"] == 3
    finally:
        async with maker() as cleanup:
            await cleanup.execute(text("SET LOCAL lock_timeout = '10s'"))
            if trigger_id is not None:
                await cleanup.execute(
                    sa.delete(EventOutbox).where(EventOutbox.trigger_id == trigger_id)
                )
            if live_table is not None and live_role is not None:
                await TablesService(session=cleanup, role=live_role).delete_table(
                    live_table
                )
            if live_role is not None:
                await cleanup.execute(
                    sa.delete(Workflow).where(
                        Workflow.workspace_id == live_role.workspace_id
                    )
                )
                await cleanup.execute(
                    sa.delete(Workspace).where(Workspace.id == live_role.workspace_id)
                )
            if org_id is not None:
                await cleanup.execute(
                    sa.delete(Organization).where(Organization.id == org_id)
                )
            await cleanup.commit()
        await engine.dispose()
