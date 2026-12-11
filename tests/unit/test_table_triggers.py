"""Table triggers: settings, filters, entitlement, scopes and table changes."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import (
    Table,
    TableColumn,
    TableTrigger,
    Trigger,
    Workspace,
)
from tracecat.exceptions import (
    EntitlementRequired,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams
from tracecat.query.filters import Condition, FilterOp
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    TableTriggerOperation,
    TriggerErrorCode,
    TriggerKind,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.schemas import (
    TableTriggerConfig,
    TableTriggerConfigRead,
    TriggerBindingCreate,
    TriggerCreate,
    TriggerUpdate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

INSERT = TableTriggerOperation.INSERT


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


async def _stored(session: AsyncSession, trigger_id: uuid.UUID) -> TableTrigger:
    row = await session.scalar(
        select(TableTrigger)
        .where(TableTrigger.trigger_id == trigger_id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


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
