"""Table triggers: settings, filters, entitlement, scopes and table changes."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db.models import (
    AgentPreset,
    Table,
    TableColumn,
    TableTrigger,
    Trigger,
    TriggerBinding,
    Workflow,
    Workspace,
)
from tracecat.exceptions import (
    EntitlementRequired,
    ScopeDeniedError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams
from tracecat.query.filters import AndClause, Condition, FilterOp
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    TableTriggerOperation,
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    TableTriggerConfig,
    TableTriggerConfigRead,
    TriggerBindingCreate,
    TriggerBindingUpdate,
    TriggerCreate,
    TriggerUpdate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService
from tracecat.triggers.table_filter import compile_stored_filter

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

INSERT = TableTriggerOperation.INSERT
UPDATE = TableTriggerOperation.UPDATE


@pytest.fixture
def entitlements() -> set[Entitlement]:
    """The plan features the org has; tests remove what they need to."""
    return set(Entitlement)


@pytest.fixture(autouse=True)
def entitled(monkeypatch: pytest.MonkeyPatch, entitlements: set[Entitlement]) -> None:
    async def _entitled(self: TriggersService, entitlement: Entitlement) -> bool:
        return entitlement in entitlements

    monkeypatch.setattr(TriggersService, "has_entitlement", _entitled)


@pytest.fixture
def service(session: AsyncSession, svc_role: Role) -> TriggersService:
    return TriggersService(session, svc_role)


@pytest.fixture
async def table(session: AsyncSession, svc_workspace: Workspace) -> Table:
    """Table metadata only: no trigger code reads the physical table."""
    table = Table(workspace_id=svc_workspace.id, name=f"alerts_{uuid.uuid4().hex[:6]}")
    session.add(table)
    await session.flush()
    session.add_all(
        [
            TableColumn(table_id=table.id, name="severity", type="TEXT"),
            TableColumn(table_id=table.id, name="score", type="INTEGER"),
            TableColumn(table_id=table.id, name="raw", type="JSONB"),
        ]
    )
    await session.commit()
    await session.refresh(table, ["columns"])
    return table


def _column(table: Table, name: str) -> TableColumn:
    (column,) = [c for c in table.columns if c.name == name]
    return column


def _config(
    table: Table | uuid.UUID,
    filter: dict[str, Any] | None = None,
    operations: list[TableTriggerOperation] | None = None,
) -> TableTriggerConfig:
    return TableTriggerConfig.model_validate(
        {
            "kind": "table",
            "table_id": table.id if isinstance(table, Table) else table,
            "operations": operations or [INSERT],
            "filter": filter,
        }
    )


def _read(config: object) -> TableTriggerConfigRead:
    assert isinstance(config, TableTriggerConfigRead)
    return config


HIGH = {"field": "severity", "op": "eq", "value": "high"}
# Every admin scope but the table ones (``table:update`` implies ``table:read``).
_WITHOUT_TABLE_SCOPES = frozenset(
    scope for scope in ADMIN_SCOPES if not scope.startswith("table:")
)


async def _stored(session: AsyncSession, trigger_id: uuid.UUID) -> TableTrigger:
    row = await session.scalar(
        select(TableTrigger)
        .where(TableTrigger.trigger_id == trigger_id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def test_create_read_and_update_a_table_trigger(
    service: TriggersService, session: AsyncSession, table: Table
) -> None:
    created = await service.create_trigger(
        TriggerCreate(
            name="High alerts",
            config=_config(
                table,
                {"and": [HIGH, {"field": "score", "op": "gte", "value": 5}]},
                [UPDATE, INSERT, UPDATE],
            ),
        )
    )

    read = await service.get_trigger(created.id)
    assert read.kind is TriggerKind.TABLE
    assert read.status is TriggerStatus.OFFLINE
    config = _read(read.config)
    assert config.table_id == table.id
    assert config.table_name == table.name
    assert config.operations == [INSERT, UPDATE]
    assert config.filter == AndClause.model_validate(
        {
            "and": [
                Condition(field="severity", op=FilterOp.EQ, value="high"),
                Condition(field="score", op=FilterOp.GTE, value=5),
            ]
        }
    )
    assert config.filter_error is None
    # Stored by column ID, not name.
    stored = await _stored(session, created.id)
    assert stored.operations == ["insert", "update"]
    assert stored.filter == {
        "and": [
            {"field": str(_column(table, "severity").id), "op": "eq", "value": "high"},
            {"field": str(_column(table, "score").id), "op": "gte", "value": 5},
        ]
    }

    await service.update_trigger(
        created.id,
        TriggerUpdate(
            config=_config(table, None, [UPDATE]), status=TriggerStatus.ONLINE
        ),
    )
    updated = await service.get_trigger(created.id)
    assert updated.status is TriggerStatus.ONLINE
    assert _read(updated.config).operations == [UPDATE]
    assert _read(updated.config).filter is None

    listed = await service.list_triggers(PageParams(), kind=TriggerKind.TABLE)
    assert [t.id for t in listed.items] == [created.id]


@pytest.mark.parametrize(
    "filter",
    [
        {"field": "missing", "op": "eq", "value": "x"},
        # Not an operation text columns take.
        {"field": "severity", "op": "gt", "value": "x"},
        {"field": "score", "op": "eq", "value": "not a number"},
        # JSONB columns cannot be filtered.
        {"field": "raw", "op": "is_null"},
        # The row ID is not a filter field.
        {"field": "id", "op": "is_null"},
    ],
)
async def test_a_filter_must_fit_the_table(
    service: TriggersService, session: AsyncSession, table: Table, filter: Any
) -> None:
    with pytest.raises(TriggerError) as exc:
        await service.create_trigger(
            TriggerCreate(name="bad", config=_config(table, filter))
        )
    assert exc.value.code is TriggerErrorCode.INVALID
    assert (
        await session.scalar(select(Trigger.id).where(Trigger.kind == "table")) is None
    )


async def test_system_columns_are_filtered_by_name(
    service: TriggersService, session: AsyncSession, table: Table
) -> None:
    created = await service.create_trigger(
        TriggerCreate(
            name="recent",
            config=_config(
                table, {"field": "created_at", "op": "gte", "value": "2026-01-01"}
            ),
        )
    )
    assert (await _stored(session, created.id)).filter == {
        "field": "created_at",
        "op": "gte",
        "value": "2026-01-01",
    }
    config = _read((await service.get_trigger(created.id)).config)
    assert config.filter == Condition(
        field="created_at", op=FilterOp.GTE, value="2026-01-01"
    )
    assert config.filter_error is None


async def test_the_table_must_be_in_the_workspace_and_cannot_change(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
    table: Table,
) -> None:
    other_workspace = Workspace(
        name="other", organization_id=svc_workspace.organization_id
    )
    session.add(other_workspace)
    await session.flush()
    elsewhere = Table(workspace_id=other_workspace.id, name="elsewhere")
    second = Table(workspace_id=svc_workspace.id, name="second")
    session.add_all([elsewhere, second])
    await session.commit()
    # A refused write rolls back and expires loaded rows; keep plain IDs.
    table_id, elsewhere_id, second_id = table.id, elsewhere.id, second.id

    with pytest.raises(TriggerError) as exc:
        await service.create_trigger(
            TriggerCreate(name="x", config=_config(elsewhere_id))
        )
    assert exc.value.code is TriggerErrorCode.NOT_FOUND

    created = await service.create_trigger(
        TriggerCreate(name="x", config=_config(table_id))
    )
    created_id = created.id
    with pytest.raises(TriggerError) as exc:
        await service.update_trigger(
            created_id, TriggerUpdate(config=_config(second_id))
        )
    assert exc.value.code is TriggerErrorCode.INVALID
    assert (await _stored(session, created_id)).table_id == table_id


async def test_table_triggers_take_any_workflow_and_agent_targets(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
    table: Table,
) -> None:
    workflow = Workflow(workspace_id=svc_workspace.id, title="On alert", description="")
    preset = AgentPreset(
        workspace_id=svc_workspace.id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add_all([workflow, preset])
    await session.commit()
    created = await service.create_trigger(
        TriggerCreate(name="x", config=_config(table))
    )

    for target in (
        WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow.id)
        ),
        AgentBindingTarget(
            type=TriggerTargetType.AGENT, agent_preset_id=preset.id, instruction="i"
        ),
    ):
        await service.create_binding(created.id, TriggerBindingCreate(target=target))

    read = await service.get_trigger(created.id)
    assert {b.target_type for b in read.bindings} == {
        TriggerTargetType.WORKFLOW,
        TriggerTargetType.AGENT,
    }


async def test_without_the_entitlement_the_kind_is_hidden_and_refused(
    service: TriggersService,
    table: Table,
    entitlements: set[Entitlement],
) -> None:
    created = await service.create_trigger(
        TriggerCreate(name="x", config=_config(table))
    )
    entitlements.discard(Entitlement.TABLE_TRIGGERS)

    page = await service.list_triggers(PageParams())
    assert created.id not in [t.id for t in page.items]
    assert [(c.kind, c.entitlement, c.count) for c in page.locked] == [
        (TriggerKind.TABLE, Entitlement.TABLE_TRIGGERS, 1)
    ]
    workflow_target = WorkflowBindingTarget(
        type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(uuid.uuid4())
    )
    for call in (
        service.get_trigger(created.id),
        service.create_trigger(TriggerCreate(name="y", config=_config(table))),
        service.update_trigger(created.id, TriggerUpdate(name="z")),
        service.delete_trigger(created.id),
        service.create_binding(
            created.id, TriggerBindingCreate(target=workflow_target)
        ),
    ):
        with pytest.raises(EntitlementRequired):
            await call


async def test_reading_a_table_trigger_needs_table_read(
    service: TriggersService,
    session: AsyncSession,
    svc_role: Role,
    table: Table,
) -> None:
    created = await service.create_trigger(
        TriggerCreate(name="x", config=_config(table, HIGH))
    )
    no_tables = TriggersService(
        session,
        svc_role.model_copy(update={"scopes": _WITHOUT_TABLE_SCOPES}),
    )

    page = await no_tables.list_triggers(PageParams())
    assert created.id not in [t.id for t in page.items]
    for call in (
        no_tables.get_trigger(created.id),
        no_tables.create_trigger(TriggerCreate(name="y", config=_config(table))),
        no_tables.update_trigger(created.id, TriggerUpdate(name="z")),
    ):
        with pytest.raises(ScopeDeniedError):
            await call


async def test_a_renamed_column_stays_matched(
    service: TriggersService, session: AsyncSession, table: Table
) -> None:
    created = await service.create_trigger(
        TriggerCreate(name="x", config=_config(table, HIGH))
    )
    await session.execute(
        update(TableColumn)
        .where(TableColumn.id == _column(table, "severity").id)
        .values(name="priority")
    )
    await session.commit()

    config = _read((await service.get_trigger(created.id)).config)
    assert config.filter == Condition(field="priority", op=FilterOp.EQ, value="high")
    assert config.filter_error is None
    await session.refresh(table, ["columns"])
    stored = await _stored(session, created.id)
    assert stored.filter is not None
    compiled = compile_stored_filter(stored.filter, table.columns)
    assert "priority" in str(compiled)


async def test_a_dropped_column_never_matches_a_new_one_of_the_same_name(
    service: TriggersService, session: AsyncSession, table: Table
) -> None:
    created = await service.create_trigger(
        TriggerCreate(name="x", config=_config(table, HIGH))
    )
    dropped_id = _column(table, "severity").id
    await session.execute(delete(TableColumn).where(TableColumn.id == dropped_id))
    # A new column under the old name.
    session.add(TableColumn(table_id=table.id, name="severity", type="TEXT"))
    await session.commit()
    await session.refresh(table, ["columns"])

    config = _read((await service.get_trigger(created.id)).config)
    assert config.filter == Condition(
        field=str(dropped_id), op=FilterOp.EQ, value="high"
    )
    assert config.filter_error is not None
    stored = await _stored(session, created.id)
    assert stored.filter is not None
    with pytest.raises(TracecatValidationError):
        compile_stored_filter(stored.filter, table.columns)

    # Replacing the filter fixes it, against the new column.
    await service.update_trigger(created.id, TriggerUpdate(config=_config(table, HIGH)))
    fixed = _read((await service.get_trigger(created.id)).config)
    assert fixed.filter_error is None
    assert (await _stored(session, created.id)).filter == {
        "field": str(_column(table, "severity").id),
        "op": "eq",
        "value": "high",
    }


async def test_a_column_type_change_that_breaks_the_filter_is_reported(
    service: TriggersService, session: AsyncSession, table: Table
) -> None:
    created = await service.create_trigger(
        TriggerCreate(
            name="x",
            config=_config(
                table, {"field": "severity", "op": "starts_with", "value": "h"}
            ),
        )
    )
    await session.execute(
        update(TableColumn)
        .where(TableColumn.id == _column(table, "severity").id)
        .values(type="INTEGER")
    )
    await session.commit()

    config = _read((await service.get_trigger(created.id)).config)
    assert config.filter_error is not None


async def test_deleting_the_table_deletes_its_triggers(
    service: TriggersService,
    session: AsyncSession,
    svc_workspace: Workspace,
    table: Table,
) -> None:
    workflow = Workflow(workspace_id=svc_workspace.id, title="On alert", description="")
    session.add(workflow)
    await session.commit()
    created = await service.create_trigger(
        TriggerCreate(name="x", config=_config(table))
    )
    await service.create_binding(
        created.id,
        TriggerBindingCreate(
            target=WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(workflow.id),
            )
        ),
    )
    trigger_id = created.id

    await session.execute(delete(Table).where(Table.id == table.id))
    await session.commit()

    assert (
        await session.scalar(select(Trigger.id).where(Trigger.id == trigger_id)) is None
    )
    assert (
        await session.scalar(
            select(TriggerBinding.id).where(TriggerBinding.trigger_id == trigger_id)
        )
        is None
    )
    page = await service.list_triggers(PageParams())
    assert trigger_id not in [t.id for t in page.items]


async def test_deleting_a_table_trigger_removes_its_settings(
    service: TriggersService, session: AsyncSession, table: Table
) -> None:
    created = await service.create_trigger(
        TriggerCreate(name="x", config=_config(table))
    )
    trigger_id = created.id
    await service.delete_trigger(trigger_id)
    assert (
        await session.scalar(
            select(TableTrigger.trigger_id).where(TableTrigger.trigger_id == trigger_id)
        )
        is None
    )
    # The table stays.
    assert await session.scalar(select(Table.id).where(Table.id == table.id))


async def test_a_live_binding_needs_table_read(
    service: TriggersService,
    session: AsyncSession,
    svc_role: Role,
    svc_workspace: Workspace,
    table: Table,
) -> None:
    """A binding hands each row to its target, where the caller can read it."""
    workflow = Workflow(workspace_id=svc_workspace.id, title="On alert", description="")
    session.add(workflow)
    await session.commit()
    created = await service.create_trigger(
        TriggerCreate(name="x", config=_config(table))
    )
    target = WorkflowBindingTarget(
        type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow.id)
    )
    binding = await service.create_binding(
        created.id,
        TriggerBindingCreate(target=target, status=TriggerStatus.OFFLINE),
    )
    # May run workflows and edit triggers, may not read tables.
    no_tables = TriggersService(
        session,
        svc_role.model_copy(update={"scopes": _WITHOUT_TABLE_SCOPES}),
    )

    with pytest.raises(ScopeDeniedError):
        await no_tables.create_binding(created.id, TriggerBindingCreate(target=target))
    with pytest.raises(ScopeDeniedError):
        await no_tables.update_binding(
            created.id, binding.id, TriggerBindingUpdate(status=TriggerStatus.ONLINE)
        )
    # Switching a binding off stays open.
    off = await no_tables.update_binding(
        created.id, binding.id, TriggerBindingUpdate(status=TriggerStatus.OFFLINE)
    )
    assert off.status == TriggerStatus.OFFLINE.value
