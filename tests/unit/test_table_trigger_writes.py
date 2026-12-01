"""Table row writes queue one outbox row per (changed row, matching trigger).

Writes go through ``TablesService`` against real physical tables; triggers are
created through ``TriggersService``. The outbox rows a write queued are read
back from ``event_outbox``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.database import TEST_DB_CONFIG
from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import ctx_trigger_chain
from tracecat.db.models import EventOutbox, Table, Workflow, Workspace
from tracecat.db.rls import set_rls_context
from tracecat.exceptions import TracecatNotFoundError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.service import BaseOrgService
from tracecat.tables.enums import SqlType
from tracecat.tables.exceptions import TableRowError
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableColumnUpdate,
    TableCreate,
    TableRowInsert,
)
from tracecat.tables.service import TablesService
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
    # No outbox write, no row lock and no chain lookup on the table itself.
    assert not [s for s in statements if "event_outbox" in s or "agent_session" in s]
    assert not [s for s in statements if "FOR UPDATE" in s and table.name in s]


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
    # The row as written, as the API returned it.
    assert event_row.payload["id"] == str(row["id"])
    assert event_row.payload["key"] == "a"
    assert event_row.payload["severity"] == "high"
    assert event_row.payload["score"] == 7
    assert set(event_row.payload) == {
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


async def test_several_triggers_share_one_change_key(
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
    keys_by_row: dict[str, set[str]] = {}
    for q in queued:
        keys_by_row.setdefault(q.payload["key"], set()).add(q.occurrence_key)
    # One key per change, shared by its triggers; different changes differ.
    assert all(len(keys) == 1 for keys in keys_by_row.values())
    assert keys_by_row["a"] != keys_by_row["b"]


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
    assert queued.payload["score"] == 2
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
    await tables.update_row(table, row["id"], {"severity": "high"})
    assert len(await _queued(session)) == 1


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
    assert [q.payload["key"] for q in await _queued(session)] == ["b"]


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
    assert [q.trigger_id for q in await _queued(session)] == [on_insert]
    await _clear(session)

    await upsert(key="a", severity="low")
    assert await _queued(session) == []

    row = await upsert(key="a", severity="high")
    (queued,) = await _queued(session)
    assert queued.trigger_id == on_update
    assert queued.payload["severity"] == "high"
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
    assert sorted(q.payload["key"] for q in queued) == ["a", "c"]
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
    fired = sorted((q.payload["key"], q.trigger_id) for q in await _queued(session))
    assert fired == sorted([("changed", on_update), ("new", on_insert)])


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

    assert [q.payload["key"] for q in await _queued(session)] == ["a"]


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
    assert [q.payload["score"] for q in queued] == [None, 3]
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
