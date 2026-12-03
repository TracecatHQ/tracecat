"""Workspace sync of table triggers: file shape, round trip, missing targets."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db.models import (
    AgentPreset,
    Table,
    TableColumn,
    Trigger,
    TriggerBinding,
    Workflow,
    Workspace,
)
from tracecat.dsl.common import DSLEntrypoint, DSLInput
from tracecat.dsl.schemas import ActionStatement
from tracecat.exceptions import EntitlementRequired, TracecatValidationError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.managed_resources.rollout import (
    _without_triggers,  # pyright: ignore[reportPrivateUsage]
)
from tracecat.query.filters import Condition, FilterOp
from tracecat.registry.lock.types import RegistryLock
from tracecat.service import BaseOrgService
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    TableTriggerOperation,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    TableTriggerConfig,
    TableTriggerConfigRead,
    TriggerBindingCreate,
    TriggerCreate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService
from tracecat.workspace_sync.adapters import (
    AGENT_PRESET_RESOURCE_ADAPTER,
    TABLE_RESOURCE_ADAPTER,
    TRIGGER_RESOURCE_ADAPTER,
)
from tracecat.workspace_sync.adapters.base import SyncMappingService
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    MANIFEST_FILENAME,
    TRIGGER_ROOT,
    TableTriggerSettingsSpec,
    TriggerBindingSpec,
    TriggerResourceSpec,
    WorkflowResourceSpec,
    WorkspaceManifest,
    WorkspaceRemoteSnapshot,
    WorkspaceSpec,
)
from tracecat.workspace_sync.serialization import canonical_json_text
from tracecat.workspace_sync.service import WorkspaceSyncService
from tracecat.workspace_sync.types import SyncMappingTarget
from tracecat.workspace_sync.workflow import serialize_workflow_spec

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

INSTRUCTION = "Summarize the new alert."


class _SyncService(SyncMappingService):
    service_name = "workspace_sync_test"


@pytest.fixture
def entitlements() -> set[Entitlement]:
    return set(Entitlement)


@pytest.fixture(autouse=True)
def entitled(monkeypatch: pytest.MonkeyPatch, entitlements: set[Entitlement]) -> None:
    async def _entitled(self: BaseOrgService, entitlement: Entitlement) -> bool:
        return entitlement in entitlements

    monkeypatch.setattr(BaseOrgService, "has_entitlement", _entitled)
    monkeypatch.setattr(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    )


@pytest.fixture
async def dest_role(
    session: AsyncSession, svc_workspace: Workspace
) -> AsyncIterator[Role]:
    """A second workspace in the same organization, to pull into."""
    workspace = Workspace(name="dest", organization_id=svc_workspace.organization_id)
    session.add(workspace)
    await session.commit()
    yield Role(
        type="user",
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


async def _table(session: AsyncSession, role: Role, name: str = "alerts") -> Table:
    assert role.workspace_id is not None
    table = Table(workspace_id=role.workspace_id, name=name)
    session.add(table)
    await session.flush()
    session.add_all(
        [
            TableColumn(table_id=table.id, name="severity", type="TEXT"),
            TableColumn(table_id=table.id, name="score", type="INTEGER"),
        ]
    )
    await session.commit()
    await session.refresh(table, ["columns"])
    return table


async def _workflow(session: AsyncSession, role: Role, title: str) -> Workflow:
    workflow = Workflow(
        title=title, description="", status="offline", workspace_id=role.workspace_id
    )
    session.add(workflow)
    await session.commit()
    return workflow


async def _preset(session: AsyncSession, role: Role, slug: str) -> AgentPreset:
    assert role.workspace_id is not None
    preset = AgentPreset(
        workspace_id=role.workspace_id,
        name=slug.title(),
        slug=slug,
        model_name="m",
        model_provider="p",
    )
    session.add(preset)
    await session.commit()
    return preset


def _workflow_spec(source_id: str, title: str) -> WorkflowResourceSpec:
    return WorkflowResourceSpec(
        id=source_id,
        definition=DSLInput(
            title=title,
            description="Synthetic test workflow",
            entrypoint=DSLEntrypoint(ref="reshape"),
            actions=[
                ActionStatement(
                    ref="reshape",
                    action="core.transform.reshape",
                    args={"value": "test"},
                )
            ],
        ),
    )


def _trigger_spec(
    *,
    table: str,
    bindings: list[TriggerBindingSpec],
    source_id: str | None = None,
    name: str = "New alerts",
    status: TriggerStatus = TriggerStatus.ONLINE,
) -> TriggerResourceSpec:
    return TriggerResourceSpec(
        id=source_id or str(uuid.uuid4()),
        name=name,
        kind=TriggerKind.TABLE,
        status=status,
        settings=TableTriggerSettingsSpec(
            table=table, operations=[TableTriggerOperation.INSERT]
        ),
        bindings=bindings,
    )


def _snapshot(spec: WorkspaceSpec) -> WorkspaceRemoteSnapshot:
    return WorkspaceRemoteSnapshot(
        commit_sha="a" * 40,
        files={},
        spec=spec,
        paths={
            SyncResourceType.TRIGGER: {
                source_id: f"{TRIGGER_ROOT}/{source_id}.yml"
                for source_id in spec.triggers
            }
        },
    )


async def _bindings(
    session: AsyncSession, trigger_id: uuid.UUID
) -> list[TriggerBinding]:
    return list(
        await session.scalars(
            select(TriggerBinding).where(TriggerBinding.trigger_id == trigger_id)
        )
    )


# ----- Spec -----


def test_spec_validates_bindings_and_id() -> None:
    spec = _trigger_spec(
        table="alerts",
        bindings=[TriggerBindingSpec(workflow="wf_a")],
        source_id="0B8D7E31-4A2F-4D0C-9C65-7F3A1E52D840",
    )
    assert spec.id == "0b8d7e31-4a2f-4d0c-9c65-7f3a1e52d840"
    assert spec.bindings[0].status == TriggerStatus.ONLINE

    with pytest.raises(ValidationError, match="UUID"):
        _trigger_spec(table="alerts", bindings=[], source_id="new-alerts")
    with pytest.raises(ValidationError, match="exactly one"):
        TriggerBindingSpec()
    with pytest.raises(ValidationError, match="exactly one"):
        TriggerBindingSpec(workflow="wf_a", agent="triage", instruction="x")
    with pytest.raises(ValidationError, match="needs an instruction"):
        TriggerBindingSpec(agent="triage")
    with pytest.raises(ValidationError, match="agent targets only"):
        TriggerBindingSpec(workflow="wf_a", instruction="x")
    with pytest.raises(ValidationError, match="each target once"):
        _trigger_spec(
            table="alerts",
            bindings=[
                TriggerBindingSpec(workflow="wf_a"),
                TriggerBindingSpec(workflow="wf_a", status=TriggerStatus.OFFLINE),
            ],
        )


def test_workspace_files_written_before_triggers_still_parse() -> None:
    """A manifest without a ``triggers`` root keeps the default root."""
    manifest = WorkspaceManifest().model_dump(mode="json")
    del manifest["resources"]["triggers"]
    parsed = WorkspaceManifest.model_validate(manifest)
    assert parsed.resources.triggers == f"{TRIGGER_ROOT}/"
    assert WorkspaceSpec().triggers == {}


async def test_repository_written_before_triggers_imports_as_before(
    session: AsyncSession, svc_role: Role
) -> None:
    """A pre-trigger repository (old manifest, one workflow) imports unchanged."""
    manifest = WorkspaceManifest().model_dump(mode="json")
    del manifest["resources"]["triggers"]
    workflow = _workflow_spec("wf_legacy", "Legacy workflow")
    files = {
        MANIFEST_FILENAME: canonical_json_text(manifest),
        "workflows/Legacy-workflow/definition.yml": serialize_workflow_spec(workflow),
    }
    sync = WorkspaceSyncService(session, svc_role)

    snapshot, diagnostics = await sync.parse_files(files, commit_sha="c" * 40)
    result = await sync._import_snapshot(snapshot, sync_schedules=False)

    assert diagnostics == []
    assert snapshot.spec.triggers == {}
    assert SyncResourceType.TRIGGER not in snapshot.paths
    assert result.success, result.diagnostics
    assert result.warnings == []
    titles = await session.scalars(
        select(Workflow.title).where(Workflow.workspace_id == svc_role.workspace_id)
    )
    assert list(titles) == ["Legacy workflow"]
    triggers = await session.scalars(
        select(Trigger.id).where(Trigger.workspace_id == svc_role.workspace_id)
    )
    assert list(triggers) == []


# ----- Projection -----


async def test_projection_writes_sync_ids_and_no_local_ids(
    session: AsyncSession, svc_role: Role
) -> None:
    table = await _table(session, svc_role)
    workflow = await _workflow(session, svc_role, "Enrich alert")
    preset = await _preset(session, svc_role, "triage")
    service = TriggersService(session, svc_role)
    trigger = await service.create_trigger(
        TriggerCreate(
            name="New alerts",
            status=TriggerStatus.ONLINE,
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT],
                filter=Condition(field="severity", op=FilterOp.EQ, value="high"),
            ),
        )
    )
    await service.create_binding(
        trigger.id,
        TriggerBindingCreate(
            target=WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(workflow.id),
            )
        ),
    )
    await service.create_binding(
        trigger.id,
        TriggerBindingCreate(
            target=AgentBindingTarget(
                type=TriggerTargetType.AGENT,
                agent_preset_id=preset.id,
                instruction=INSTRUCTION,
            ),
            status=TriggerStatus.OFFLINE,
        ),
    )

    projection = await WorkspaceSyncService(session, svc_role).project_workspace(
        resource_ids={SyncResourceType.TRIGGER: set()},
        create_missing_mappings=False,
    )

    files = {
        path: yaml.safe_load(content)
        for path, content in projection.files.items()
        if path.startswith(f"{TRIGGER_ROOT}/")
    }
    assert files == {
        f"{TRIGGER_ROOT}/New-alerts.yml": {
            "version": 1,
            "type": "trigger",
            "id": str(trigger.id),
            "name": "New alerts",
            "kind": "table",
            "status": "online",
            "settings": {
                "table": "alerts",
                "operations": ["insert"],
                "filter": {"field": "severity", "op": "eq", "value": "high"},
            },
            "bindings": [
                {"agent": "triage", "instruction": INSTRUCTION, "status": "offline"},
                {
                    "workflow": WorkflowUUID.new(workflow.id).short(),
                    "status": "online",
                },
            ],
        }
    }
    # No workspace-local UUID of the table or preset leaks into Git.
    text = projection.files[f"{TRIGGER_ROOT}/New-alerts.yml"]
    assert str(table.id) not in text and str(preset.id) not in text


async def test_push_of_triggers_carries_what_they_reference(
    session: AsyncSession, svc_role: Role
) -> None:
    table = await _table(session, svc_role)
    workflow = await _workflow(session, svc_role, "Enrich alert")
    preset = await _preset(session, svc_role, "triage")
    service = TriggersService(session, svc_role)
    trigger = await service.create_trigger(
        TriggerCreate(
            name="New alerts",
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT],
            ),
        )
    )
    for target in (
        WorkflowBindingTarget(
            type=TriggerTargetType.WORKFLOW, workflow_id=WorkflowUUID.new(workflow.id)
        ),
        AgentBindingTarget(
            type=TriggerTargetType.AGENT,
            agent_preset_id=preset.id,
            instruction=INSTRUCTION,
        ),
    ):
        await service.create_binding(trigger.id, TriggerBindingCreate(target=target))
    sync = _SyncService(session=session, role=svc_role)

    assert await TRIGGER_RESOURCE_ADAPTER.referenced_local_ids(sync, set()) == {
        SyncResourceType.TABLE: {table.id},
        SyncResourceType.WORKFLOW: {workflow.id},
        SyncResourceType.AGENT_PRESET: {preset.id},
    }
    assert (
        await TRIGGER_RESOURCE_ADAPTER.referenced_local_ids(sync, {uuid.uuid4()}) == {}
    )


# ----- Pull -----


async def test_push_then_pull_into_another_workspace_round_trips(
    session: AsyncSession, svc_role: Role, dest_role: Role
) -> None:
    """A table trigger and its bindings land in another workspace, then re-export
    as the same file."""
    table = await _table(session, svc_role)
    workflow = await _workflow(session, svc_role, "Enrich alert")
    preset = await _preset(session, svc_role, "triage")
    service = TriggersService(session, svc_role)
    trigger = await service.create_trigger(
        TriggerCreate(
            name="New alerts",
            status=TriggerStatus.ONLINE,
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT, TableTriggerOperation.UPDATE],
                filter=Condition(field="score", op=FilterOp.GT, value=5),
            ),
        )
    )
    await service.create_binding(
        trigger.id,
        TriggerBindingCreate(
            target=WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(workflow.id),
            )
        ),
    )
    await service.create_binding(
        trigger.id,
        TriggerBindingCreate(
            target=AgentBindingTarget(
                type=TriggerTargetType.AGENT,
                agent_preset_id=preset.id,
                instruction=INSTRUCTION,
            )
        ),
    )

    # Push: what the source writes for each resource the trigger needs.
    source = _SyncService(session=session, role=svc_role)
    trigger_specs = (await TRIGGER_RESOURCE_ADAPTER.project(source)).specs
    table_specs = (await TABLE_RESOURCE_ADAPTER.project(source)).specs
    preset_specs = (await AGENT_PRESET_RESOURCE_ADAPTER.project(source)).specs
    workflow_source_id = WorkflowUUID.new(workflow.id).short()
    files = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    for adapter, specs in (
        (TRIGGER_RESOURCE_ADAPTER, trigger_specs),
        (TABLE_RESOURCE_ADAPTER, table_specs),
        (AGENT_PRESET_RESOURCE_ADAPTER, preset_specs),
    ):
        for source_id, spec in specs.items():
            path = adapter.path_for_key(adapter.path_key(source_id, spec))
            files[path] = adapter.serialize_primary(spec)
    trigger_files = [
        text for path, text in files.items() if path.startswith(f"{TRIGGER_ROOT}/")
    ]
    assert len(trigger_files) == 1
    assert "secret" not in trigger_files[0].lower()

    # Pull into the other workspace.
    dest = WorkspaceSyncService(session, dest_role)
    snapshot, diagnostics = await dest.parse_files(files, commit_sha="b" * 40)
    assert diagnostics == []
    snapshot = snapshot.model_copy(
        update={
            "spec": snapshot.spec.model_copy(
                update={
                    "workflows": {
                        workflow_source_id: _workflow_spec(
                            workflow_source_id, "Enrich alert"
                        )
                    }
                }
            )
        }
    )
    result = await dest._import_snapshot(snapshot, sync_schedules=False)
    assert result.success, result.diagnostics
    assert result.warnings == []

    pulled = list(
        await session.scalars(
            select(Trigger).where(Trigger.workspace_id == dest_role.workspace_id)
        )
    )
    assert [(t.name, t.kind, t.status) for t in pulled] == [
        ("New alerts", "table", "online")
    ]
    read = await TriggersService(session, dest_role).get_trigger(pulled[0].id)
    config = read.config
    assert isinstance(config, TableTriggerConfigRead)
    dest_table = await session.scalar(
        select(Table).where(Table.workspace_id == dest_role.workspace_id)
    )
    assert dest_table is not None and config.table_id == dest_table.id
    assert config.operations == [
        TableTriggerOperation.INSERT,
        TableTriggerOperation.UPDATE,
    ]
    assert config.filter == Condition(field="score", op=FilterOp.GT, value=5)
    dest_workflow = await session.scalar(
        select(Workflow).where(Workflow.workspace_id == dest_role.workspace_id)
    )
    dest_preset = await session.scalar(
        select(AgentPreset).where(AgentPreset.workspace_id == dest_role.workspace_id)
    )
    assert dest_workflow is not None and dest_preset is not None
    assert {
        (b.target_type, b.target_id, b.instruction, b.status) for b in read.bindings
    } == {
        (TriggerTargetType.WORKFLOW, dest_workflow.id, None, TriggerStatus.ONLINE),
        (TriggerTargetType.AGENT, dest_preset.id, INSTRUCTION, TriggerStatus.ONLINE),
    }

    # Re-exporting the destination writes the same trigger file.
    dest_sync = _SyncService(session=session, role=dest_role)
    assert (await TRIGGER_RESOURCE_ADAPTER.project(dest_sync)).specs == trigger_specs

    # A second pull of the same file changes nothing.
    again = await dest._import_snapshot(snapshot, sync_schedules=False)
    assert again.success
    assert {b.id for b in await _bindings(session, pulled[0].id)} == {
        b.id for b in read.bindings
    }


async def test_pull_updates_in_place_and_reconciles_bindings(
    session: AsyncSession, svc_role: Role
) -> None:
    table = await _table(session, svc_role)
    first = await _workflow(session, svc_role, "First")
    second = await _workflow(session, svc_role, "Second")
    sync = WorkspaceSyncService(session, svc_role)
    source_id = str(uuid.uuid4())

    def spec(status: TriggerStatus, *workflows: Workflow) -> WorkspaceSpec:
        return WorkspaceSpec(
            triggers={
                source_id: _trigger_spec(
                    table=table.name,
                    source_id=source_id,
                    status=status,
                    bindings=[
                        TriggerBindingSpec(workflow=WorkflowUUID.new(wf.id).short())
                        for wf in workflows
                    ],
                )
            }
        )

    first_pull = await sync._import_snapshot(
        _snapshot(spec(TriggerStatus.ONLINE, first)), sync_schedules=False
    )
    second_pull = await sync._import_snapshot(
        _snapshot(spec(TriggerStatus.OFFLINE, second)), sync_schedules=False
    )

    assert first_pull.success and second_pull.success
    triggers = list(
        await session.scalars(
            select(Trigger).where(Trigger.workspace_id == svc_role.workspace_id)
        )
    )
    assert [t.status for t in triggers] == ["offline"]
    assert [b.workflow_id for b in await _bindings(session, triggers[0].id)] == [
        second.id
    ]


async def test_missing_binding_target_is_skipped_and_listed(
    session: AsyncSession, svc_role: Role
) -> None:
    """Q4: keep the trigger, skip the binding, and tell the user."""
    table = await _table(session, svc_role)
    workflow = await _workflow(session, svc_role, "Enrich alert")
    source_id = str(uuid.uuid4())
    spec = WorkspaceSpec(
        triggers={
            source_id: _trigger_spec(
                table=table.name,
                source_id=source_id,
                bindings=[
                    TriggerBindingSpec(workflow=WorkflowUUID.new(workflow.id).short()),
                    TriggerBindingSpec(workflow="wf_missing"),
                    TriggerBindingSpec(agent="ghost", instruction=INSTRUCTION),
                ],
            )
        }
    )

    result = await WorkspaceSyncService(session, svc_role)._import_snapshot(
        _snapshot(spec), sync_schedules=False
    )

    assert result.success, result.diagnostics
    assert [
        (w.details["target_type"], w.details["target"]) for w in result.warnings
    ] == [("workflow", "wf_missing"), ("agent", "ghost")]
    assert all(
        w.workflow_path == f"{TRIGGER_ROOT}/{source_id}.yml" for w in result.warnings
    )
    trigger = await session.scalar(
        select(Trigger).where(Trigger.workspace_id == svc_role.workspace_id)
    )
    assert trigger is not None
    assert [b.workflow_id for b in await _bindings(session, trigger.id)] == [
        workflow.id
    ]


async def test_missing_table_blocks_the_pull(
    session: AsyncSession, svc_role: Role
) -> None:
    sync = _SyncService(session=session, role=svc_role)
    spec = WorkspaceSpec(
        triggers={(s := _trigger_spec(table="gone", bindings=[])).id: s}
    )

    check = await TRIGGER_RESOURCE_ADAPTER.reference_check(
        sync, spec, paths={SyncResourceType.TRIGGER: {s.id: "triggers/x.yml"}}
    )

    assert [d.details["code"] for d in check.errors] == ["trigger_table_not_found"]
    result = await WorkspaceSyncService(session, svc_role)._import_snapshot(
        _snapshot(spec), sync_schedules=False
    )
    assert not result.success
    with pytest.raises(TracecatValidationError):
        await TRIGGER_RESOURCE_ADAPTER.import_specs(sync, spec)


async def test_pull_never_binds_to_another_workspace(
    session: AsyncSession, svc_role: Role, dest_role: Role
) -> None:
    """References resolve inside the destination only, even by raw id or slug."""
    other_table = await _table(session, svc_role, name="alerts")
    other_workflow = await _workflow(session, svc_role, "Enrich alert")
    other_preset = await _preset(session, svc_role, "triage")
    # The source workspace's own sync mappings must not resolve either.
    await WorkspaceSyncService(session, svc_role)._upsert_mappings(
        [
            SyncMappingTarget(
                resource_type=SyncResourceType.WORKFLOW.value,
                source_id="wf_mapped_elsewhere",
                source_path="workflows/enrich/definition.yml",
                local_id=other_workflow.id,
            )
        ]
    )
    dest_table = await _table(session, dest_role, name="dest_alerts")
    source_id = str(uuid.uuid4())
    spec = WorkspaceSpec(
        triggers={
            source_id: _trigger_spec(
                table=dest_table.name,
                source_id=source_id,
                bindings=[
                    TriggerBindingSpec(
                        workflow=WorkflowUUID.new(other_workflow.id).short()
                    ),
                    TriggerBindingSpec(workflow="wf_mapped_elsewhere"),
                    TriggerBindingSpec(agent="triage", instruction=INSTRUCTION),
                ],
            )
        }
    )
    # The other workspace's table name does not resolve in the destination.
    other_spec = WorkspaceSpec(
        triggers={
            (s := _trigger_spec(table=other_table.name, bindings=[])).id: s,
        }
    )

    dest = _SyncService(session=session, role=dest_role)
    check = await TRIGGER_RESOURCE_ADAPTER.reference_check(
        dest, spec, paths={SyncResourceType.TRIGGER: {source_id: "triggers/x.yml"}}
    )
    assert check.errors == []
    assert len(check.warnings) == 3
    other_check = await TRIGGER_RESOURCE_ADAPTER.reference_check(
        dest, other_spec, paths={SyncResourceType.TRIGGER: {s.id: "triggers/y.yml"}}
    )
    assert [d.details["code"] for d in other_check.errors] == [
        "trigger_table_not_found"
    ]

    (imported,) = await TRIGGER_RESOURCE_ADAPTER.import_specs(dest, spec)
    assert await _bindings(session, imported.local_id) == []
    bound_elsewhere = await session.scalar(
        select(TriggerBinding.id).where(
            (TriggerBinding.workflow_id == other_workflow.id)
            | (TriggerBinding.agent_preset_id == other_preset.id)
        )
    )
    assert bound_elsewhere is None


async def test_pull_without_the_entitlement_is_refused(
    session: AsyncSession, svc_role: Role, entitlements: set[Entitlement]
) -> None:
    entitlements.discard(Entitlement.TABLE_TRIGGERS)
    spec = WorkspaceSpec(triggers={(s := _trigger_spec(table="t", bindings=[])).id: s})
    service = WorkspaceSyncService(session, svc_role)
    with pytest.raises(EntitlementRequired):
        await service._require_spec_entitlements(spec)
    projection = await service.project_workspace(create_missing_mappings=False)
    assert projection.spec.triggers == {}


def test_managed_rollouts_carry_no_triggers() -> None:
    trigger = _trigger_spec(table="alerts", bindings=[])
    path = f"{TRIGGER_ROOT}/new-alerts.yml"
    snapshot = WorkspaceRemoteSnapshot(
        commit_sha="a" * 40,
        files={path: "x", MANIFEST_FILENAME: "{}"},
        spec=WorkspaceSpec(triggers={trigger.id: trigger}),
        paths={SyncResourceType.TRIGGER: {trigger.id: path}},
    )

    stripped = _without_triggers(snapshot)

    assert stripped.spec.triggers == {}
    assert stripped.files == {MANIFEST_FILENAME: "{}"}
    assert SyncResourceType.TRIGGER not in stripped.paths


# ----- Trigger service: writes inside a caller's transaction -----


async def test_service_can_leave_the_commit_to_the_caller(
    session: AsyncSession, svc_role: Role
) -> None:
    table = await _table(session, svc_role)
    service = TriggersService(session, svc_role)
    config = TableTriggerConfig(
        kind=TriggerKind.TABLE,
        table_id=table.id,
        operations=[TableTriggerOperation.INSERT],
    )

    async with session.begin_nested() as savepoint:
        trigger = await service.create_trigger(
            TriggerCreate(name="Draft", config=config), commit=False
        )
        trigger_id = trigger.id
        assert session.in_nested_transaction()
        await savepoint.rollback()

    assert await session.scalar(select(Trigger).where(Trigger.id == trigger_id)) is None


async def test_service_refuses_caller_commit_for_schedules(
    session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Nightly")
    service = TriggersService(session, svc_role)
    with pytest.raises(ValueError, match="always commit"):
        await service.create_trigger(
            TriggerCreate.model_validate(
                {
                    "name": "Nightly",
                    "config": {
                        "kind": "schedule",
                        "workflow_id": str(workflow.id),
                        "cron": "0 0 * * *",
                    },
                }
            ),
            commit=False,
        )
