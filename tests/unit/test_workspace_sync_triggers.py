"""Workspace sync of table triggers: file shape, round trip, missing targets."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
import yaml
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.authz.controls import scope_matches
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db.models import (
    AgentPreset,
    Table,
    TableColumn,
    Trigger,
    TriggerBinding,
    Workflow,
    WorkflowDefinition,
    Workspace,
)
from tracecat.dsl.common import DSLEntrypoint, DSLInput
from tracecat.dsl.schemas import ActionStatement
from tracecat.exceptions import (
    EntitlementRequired,
    ScopeDeniedError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.managed_resources.rollout import (
    _without_triggers,  # pyright: ignore[reportPrivateUsage]
)
from tracecat.query.filters import Condition, FilterOp
from tracecat.registry.lock.types import RegistryLock
from tracecat.service import BaseOrgService
from tracecat.sync import PullResult, validation_summary
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    TableTriggerOperation,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.handlers.base import EXECUTE_SCOPE_BY_TARGET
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
from tracecat.workspace_sync.adapters.registry import workspace_spec_from_maps
from tracecat.workspace_sync.adapters.trigger import with_workflow_source_ids
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.operations.domain import durable_pull_preview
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
from tracecat.workspace_sync.service import (
    WorkspaceSyncService,
    _export_read_scopes_for_projection,
    _export_read_scopes_for_spec,
    _pull_scopes_for_spec,
)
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


async def _commit_files(
    session: AsyncSession,
    role: Role,
    *,
    workflows: list[Workflow],
    triggers: list[TriggerResourceSpec],
) -> dict[str, str]:
    """Repository files as a push from ``role``'s workspace writes them.

    Carries every table and agent preset of that workspace, the given
    workflows under their short ids, and the given trigger files.
    """
    source = _SyncService(session=session, role=role)
    files = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    for adapter in (TABLE_RESOURCE_ADAPTER, AGENT_PRESET_RESOURCE_ADAPTER):
        for source_id, spec in (await adapter.project(source)).specs.items():
            path = adapter.path_for_key(adapter.path_key(source_id, spec))
            files[path] = adapter.serialize_primary(spec)
    for workflow in workflows:
        short_id = WorkflowUUID.new(workflow.id).short()
        files[f"workflows/{short_id}/definition.yml"] = serialize_workflow_spec(
            _workflow_spec(short_id, workflow.title)
        )
    for trigger in triggers:
        adapter = TRIGGER_RESOURCE_ADAPTER
        path = adapter.path_for_key(adapter.path_key(trigger.id, trigger))
        files[path] = adapter.serialize_primary(trigger)
    return files


async def _pull(session: AsyncSession, role: Role, files: dict[str, str]) -> PullResult:
    sync = WorkspaceSyncService(session, role)
    snapshot, diagnostics = await sync.parse_files(files, commit_sha="d" * 40)
    assert diagnostics == []
    return await sync._import_snapshot(snapshot, sync_schedules=False)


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


def test_spec_strips_names_and_instructions_as_the_service_does() -> None:
    """Whitespace-only text fails when the file is parsed, not mid-pull."""
    with pytest.raises(ValidationError):
        _trigger_spec(table="alerts", bindings=[], name="   ")
    with pytest.raises(ValidationError):
        TriggerBindingSpec(agent="triage", instruction="  ")
    spec = _trigger_spec(table="alerts", bindings=[], name="  New alerts ")
    assert spec.name == "New alerts"


def test_unsupported_kind_reads_as_plain_text_in_the_preview() -> None:
    """The preview names the kind, not the TriggerKind enum repr."""
    data = _trigger_spec(table="alerts", bindings=[]).model_dump(mode="json")
    assert TriggerResourceSpec.model_validate(data).kind == TriggerKind.TABLE

    with pytest.raises(ValidationError) as exc_info:
        TriggerResourceSpec.model_validate({**data, "kind": "s3"})
    assert validation_summary(exc_info.value) == (
        "kind: Trigger kind 's3' isn't supported in Git sync. "
        "Supported kinds: table, object_storage."
    )


def test_bindings_are_ordered_by_their_git_identity() -> None:
    """Local UUID order differs between workspaces; the file order must not."""
    trigger = _trigger_spec(
        table="alerts",
        bindings=[
            TriggerBindingSpec(workflow="short-b"),
            TriggerBindingSpec(agent="triage", instruction="Triage it."),
            TriggerBindingSpec(workflow="short-a"),
        ],
    )

    (rewritten,) = with_workflow_source_ids(
        {trigger.id: trigger}, {"short-a": "wf_b", "short-b": "wf_a"}
    ).values()

    assert [b.target_key() for b in rewritten.bindings] == [
        ("agent", "triage"),
        ("workflow", "wf_a"),
        ("workflow", "wf_b"),
    ]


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
    reexport = await dest.project_workspace(create_missing_mappings=False)
    assert reexport.spec.triggers == trigger_specs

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
    source_id = str(uuid.uuid4())

    async def files(status: TriggerStatus, workflow: Workflow) -> dict[str, str]:
        trigger = _trigger_spec(
            table=table.name,
            source_id=source_id,
            status=status,
            bindings=[
                TriggerBindingSpec(workflow=WorkflowUUID.new(workflow.id).short())
            ],
        )
        return await _commit_files(
            session, svc_role, workflows=[first, second], triggers=[trigger]
        )

    first_pull = await _pull(
        session, svc_role, await files(TriggerStatus.ONLINE, first)
    )
    second_pull = await _pull(
        session, svc_role, await files(TriggerStatus.OFFLINE, second)
    )

    assert first_pull.success, first_pull.diagnostics
    assert second_pull.success, second_pull.diagnostics
    triggers = list(
        await session.scalars(
            select(Trigger).where(Trigger.workspace_id == svc_role.workspace_id)
        )
    )
    assert [t.status for t in triggers] == ["offline"]
    assert [b.workflow_id for b in await _bindings(session, triggers[0].id)] == [
        second.id
    ]


async def test_binding_target_missing_from_the_commit_is_skipped_and_listed(
    session: AsyncSession, svc_role: Role
) -> None:
    """Q4: keep the trigger, skip the binding, and tell the user.

    A target only the workspace has, outside the commit, is skipped too.
    """
    table = await _table(session, svc_role)
    pushed = await _workflow(session, svc_role, "Enrich alert")
    local_only = await _workflow(session, svc_role, "Local only")
    trigger = _trigger_spec(
        table=table.name,
        bindings=[
            TriggerBindingSpec(workflow=WorkflowUUID.new(pushed.id).short()),
            TriggerBindingSpec(workflow="wf_missing"),
            TriggerBindingSpec(workflow=WorkflowUUID.new(local_only.id).short()),
            TriggerBindingSpec(agent="ghost", instruction=INSTRUCTION),
        ],
    )
    files = await _commit_files(
        session, svc_role, workflows=[pushed], triggers=[trigger]
    )

    result = await _pull(session, svc_role, files)

    assert result.success, result.diagnostics
    assert [
        (w.details["target_type"], w.details["target"]) for w in result.warnings
    ] == [
        ("workflow", "wf_missing"),
        ("workflow", WorkflowUUID.new(local_only.id).short()),
        ("agent", "ghost"),
    ]
    assert all(w.workflow_path.startswith(f"{TRIGGER_ROOT}/") for w in result.warnings)
    pulled = await session.scalar(
        select(Trigger).where(Trigger.workspace_id == svc_role.workspace_id)
    )
    assert pulled is not None
    assert [b.workflow_id for b in await _bindings(session, pulled.id)] == [pushed.id]


async def test_table_missing_from_the_commit_blocks_the_pull(
    session: AsyncSession, svc_role: Role
) -> None:
    """Even a table the workspace has blocks it, when the commit lacks it."""
    await _table(session, svc_role, name="local_only")
    sync = _SyncService(session=session, role=svc_role)
    spec = WorkspaceSpec(
        triggers={
            (gone := _trigger_spec(table="gone", bindings=[])).id: gone,
            (local := _trigger_spec(table="local_only", bindings=[])).id: local,
        }
    )
    paths = {SyncResourceType.TRIGGER: {gone.id: "triggers/a.yml", local.id: "b"}}

    check = TRIGGER_RESOURCE_ADAPTER.reference_check(spec, paths=paths)

    assert sorted(d.details["table"] for d in check.errors) == ["gone", "local_only"]
    assert {d.details["code"] for d in check.errors} == {"trigger_table_not_found"}
    result = await WorkspaceSyncService(session, svc_role)._import_snapshot(
        _snapshot(spec), sync_schedules=False
    )
    assert not result.success
    with pytest.raises(TracecatValidationError):
        await TRIGGER_RESOURCE_ADAPTER.import_specs(sync, spec)


async def test_pull_never_binds_to_another_workspace(
    session: AsyncSession, svc_role: Role, dest_role: Role
) -> None:
    """Every reference resolves to what the pull imports into the destination.

    The commit names the source workspace's table, preset and workflow by
    the same name, slug and raw short id; another workflow by a source id the
    source workspace maps. None of them binds outside the destination.
    """
    await _table(session, svc_role, name="alerts")
    other_workflow = await _workflow(session, svc_role, "Enrich alert")
    other_preset = await _preset(session, svc_role, "triage")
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
    other_short_id = WorkflowUUID.new(other_workflow.id).short()
    trigger = _trigger_spec(
        table="alerts",
        bindings=[
            TriggerBindingSpec(workflow=other_short_id),
            TriggerBindingSpec(workflow="wf_mapped_elsewhere"),
            TriggerBindingSpec(agent="triage", instruction=INSTRUCTION),
        ],
    )
    files = await _commit_files(
        session, svc_role, workflows=[other_workflow], triggers=[trigger]
    )
    files["workflows/wf_mapped_elsewhere/definition.yml"] = serialize_workflow_spec(
        _workflow_spec("wf_mapped_elsewhere", "Mapped elsewhere")
    )

    result = await _pull(session, dest_role, files)

    assert result.success, result.diagnostics
    assert result.warnings == []
    pulled = await session.scalar(
        select(Trigger).where(Trigger.workspace_id == dest_role.workspace_id)
    )
    assert pulled is not None
    bindings = await _bindings(session, pulled.id)
    assert len(bindings) == 3
    dest_workflows = set(
        await session.scalars(
            select(Workflow.id).where(Workflow.workspace_id == dest_role.workspace_id)
        )
    )
    dest_presets = set(
        await session.scalars(
            select(AgentPreset.id).where(
                AgentPreset.workspace_id == dest_role.workspace_id
            )
        )
    )
    assert {b.workflow_id for b in bindings if b.workflow_id} <= dest_workflows
    assert {b.agent_preset_id for b in bindings if b.agent_preset_id} <= dest_presets
    dest_table = await session.scalar(
        select(Table.id).where(Table.workspace_id == dest_role.workspace_id)
    )
    read = await TriggersService(session, dest_role).get_trigger(pulled.id)
    assert isinstance(read.config, TableTriggerConfigRead)
    assert read.config.table_id == dest_table
    bound_elsewhere = await session.scalar(
        select(TriggerBinding.id).where(
            (TriggerBinding.workflow_id == other_workflow.id)
            | (TriggerBinding.agent_preset_id == other_preset.id)
        )
    )
    assert bound_elsewhere is None


async def test_pull_of_only_changed_resources_keeps_unchanged_targets(
    session: AsyncSession, svc_role: Role
) -> None:
    """A durable apply writes only what changed, but checks the whole commit.

    The table, workflow and agent preset stay unchanged while the trigger
    changes: the pull succeeds and keeps both bindings.
    """
    table = await _table(session, svc_role)
    workflow = await _workflow(session, svc_role, "Enrich alert")
    await _preset(session, svc_role, "triage")
    source_id = str(uuid.uuid4())

    def trigger(status: TriggerStatus) -> TriggerResourceSpec:
        return _trigger_spec(
            table=table.name,
            source_id=source_id,
            status=status,
            bindings=[
                TriggerBindingSpec(workflow=WorkflowUUID.new(workflow.id).short()),
                TriggerBindingSpec(agent="triage", instruction=INSTRUCTION),
            ],
        )

    first = await _pull(
        session,
        svc_role,
        await _commit_files(
            session,
            svc_role,
            workflows=[workflow],
            triggers=[trigger(TriggerStatus.ONLINE)],
        ),
    )
    assert first.success, first.diagnostics
    pulled = await session.scalar(
        select(Trigger).where(Trigger.workspace_id == svc_role.workspace_id)
    )
    assert pulled is not None
    before = {b.id for b in await _bindings(session, pulled.id)}
    assert len(before) == 2

    sync = WorkspaceSyncService(session, svc_role)
    files = await _commit_files(
        session,
        svc_role,
        workflows=[workflow],
        triggers=[trigger(TriggerStatus.OFFLINE)],
    )
    snapshot, diagnostics = await sync.parse_files(files, commit_sha="e" * 40)
    assert diagnostics == []
    result = await sync.import_prepared_snapshot(
        snapshot,
        sync_schedules=False,
        changed_resources={(SyncResourceType.TRIGGER.value, source_id)},
    )

    assert result.success, result.diagnostics
    await session.refresh(pulled)
    assert pulled.status == "offline"
    assert {b.id for b in await _bindings(session, pulled.id)} == before


async def test_pull_removes_a_binding_whose_target_left_the_commit(
    session: AsyncSession, svc_role: Role
) -> None:
    """A trigger's bindings after a pull are its file's targets in the commit."""
    table = await _table(session, svc_role)
    workflow = await _workflow(session, svc_role, "Enrich alert")
    trigger = _trigger_spec(
        table=table.name,
        bindings=[TriggerBindingSpec(workflow=WorkflowUUID.new(workflow.id).short())],
    )
    first = await _pull(
        session,
        svc_role,
        await _commit_files(
            session, svc_role, workflows=[workflow], triggers=[trigger]
        ),
    )
    assert first.success, first.diagnostics

    second = await _pull(
        session,
        svc_role,
        await _commit_files(session, svc_role, workflows=[], triggers=[trigger]),
    )

    assert second.success, second.diagnostics
    assert [w.details["code"] for w in second.warnings] == [
        "trigger_binding_target_not_found"
    ]
    pulled = await session.scalar(
        select(Trigger).where(Trigger.workspace_id == svc_role.workspace_id)
    )
    assert pulled is not None
    assert await _bindings(session, pulled.id) == []


@pytest.mark.parametrize("keep_offline", [False, True])
async def test_pull_disarms_bindings_before_turning_the_trigger_online(
    session: AsyncSession, svc_role: Role, keep_offline: bool
) -> None:
    """Turning a trigger online checks the bindings still online; one the file
    drops or turns off needs no right to run its target."""
    table = await _table(session, svc_role)
    preset = await _preset(session, svc_role, "triage")
    service = TriggersService(session, svc_role)
    created = await service.create_trigger(
        TriggerCreate(
            name="New alerts",
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT],
            ),
            status=TriggerStatus.OFFLINE,
        )
    )
    await service.create_binding(
        created.id,
        TriggerBindingCreate(
            target=AgentBindingTarget(
                type=TriggerTargetType.AGENT,
                agent_preset_id=preset.id,
                instruction="Triage it.",
            ),
            status=TriggerStatus.ONLINE,
        ),
    )
    agent_execute = EXECUTE_SCOPE_BY_TARGET[TriggerTargetType.AGENT]
    role = svc_role.model_copy(
        update={
            "scopes": frozenset(
                s for s in ADMIN_SCOPES if not scope_matches(s, agent_execute)
            )
        }
    )
    online = _trigger_spec(
        table=table.name,
        bindings=[
            TriggerBindingSpec(
                agent="triage", instruction="Triage it.", status=TriggerStatus.OFFLINE
            )
        ]
        if keep_offline
        else [],
        source_id=str(created.id),
        status=TriggerStatus.ONLINE,
    )

    result = await _pull(
        session,
        role,
        await _commit_files(session, role, workflows=[], triggers=[online]),
    )

    assert result.success, result.diagnostics
    pulled = await TriggersService(session, svc_role).get_trigger(created.id)
    assert pulled.status == TriggerStatus.ONLINE
    assert [(b.target_id, b.status) for b in pulled.bindings] == (
        [(preset.id, TriggerStatus.OFFLINE)] if keep_offline else []
    )


async def test_durable_preview_lists_skipped_bindings_only_for_triggers_it_writes(
    session: AsyncSession, svc_role: Role, dest_role: Role
) -> None:
    """The durable apply leaves an unchanged trigger file alone, so nothing is
    skipped on it. The synchronous pull applies every trigger and lists all."""
    table = await _table(session, svc_role)
    workflow = await _workflow(session, svc_role, "Enrich alert")
    trigger = _trigger_spec(
        table=table.name,
        bindings=[TriggerBindingSpec(workflow=WorkflowUUID.new(workflow.id).short())],
    )
    first = await _pull(
        session,
        dest_role,
        await _commit_files(
            session, svc_role, workflows=[workflow], triggers=[trigger]
        ),
    )
    assert first.success, first.diagnostics

    sync = WorkspaceSyncService(session, dest_role)

    async def preview(spec: TriggerResourceSpec) -> PullResult:
        files = await _commit_files(session, svc_role, workflows=[], triggers=[spec])
        snapshot, diagnostics = await sync.parse_files(files, commit_sha="e" * 40)
        assert diagnostics == []
        prepared = await sync.prepare_pull_preview(snapshot, sync_schedules=False)
        assert isinstance(prepared.preview, PullResult)
        assert prepared.preview.success, prepared.preview.diagnostics
        return prepared.preview

    def triggers(result: PullResult) -> list[str]:
        return [w.details["trigger"] for w in result.warnings]

    unchanged = await preview(trigger)
    assert triggers(unchanged) == [trigger.id]
    assert triggers(durable_pull_preview(unchanged)) == []
    renamed = await preview(trigger.model_copy(update={"name": "Renamed alerts"}))
    assert triggers(durable_pull_preview(renamed)) == [trigger.id]


async def test_push_without_table_read_is_refused(
    session: AsyncSession, svc_role: Role
) -> None:
    """The listing hides table triggers without ``table:read``; a push from it
    would delete their files."""
    table = await _table(session, svc_role)
    await TriggersService(session, svc_role).create_trigger(
        TriggerCreate(
            name="New alerts",
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT],
            ),
        )
    )
    # Any ``table:`` scope implies ``table:read``.
    scopes = frozenset(s for s in ADMIN_SCOPES if not s.startswith("table:"))
    role = svc_role.model_copy(update={"scopes": scopes})

    # Reads (pull diffs, fingerprints) still project, without the triggers.
    projection = await TRIGGER_RESOURCE_ADAPTER.project(
        _SyncService(session=session, role=role)
    )
    assert projection.specs == {}
    with pytest.raises(ScopeDeniedError):
        await WorkspaceSyncService(session, role).project_workspace(
            resource_ids={SyncResourceType.TRIGGER: set()},
            create_missing_mappings=False,
            validate_export=True,
        )


async def test_a_push_that_deletes_the_trigger_root_needs_table_read(
    session: AsyncSession, svc_role: Role
) -> None:
    """A package push owns ``triggers/`` without selecting a trigger."""
    projection = await WorkspaceSyncService(session, svc_role).project_workspace(
        resource_ids={SyncResourceType.TRIGGER: set()},
        create_missing_mappings=False,
    )

    assert {"trigger:read", "table:read"} <= _export_read_scopes_for_projection(
        projection, ["triggers"]
    )
    assert "table:read" not in _export_read_scopes_for_projection(projection, [])


def test_a_pull_of_trigger_files_needs_table_read() -> None:
    """A preview shows the files' text, which the Triggers tab gates."""
    trigger = _trigger_spec(table="alerts", bindings=[])
    spec = workspace_spec_from_maps({"triggers": {trigger.id: trigger}})

    for dry_run in (True, False):
        assert "table:read" in _pull_scopes_for_spec(spec, dry_run=dry_run)
    # The stored preview re-checks these on every read of its diffs.
    assert "table:read" in _export_read_scopes_for_spec(spec)


async def test_push_refuses_a_filter_that_no_longer_fits_its_table(
    session: AsyncSession, svc_role: Role
) -> None:
    """A destination pull would reject the deleted column, so the push does."""
    table = await _table(session, svc_role)
    healthy = await TriggersService(session, svc_role).create_trigger(
        TriggerCreate(
            name="Any alert",
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT],
            ),
        )
    )
    await TriggersService(session, svc_role).create_trigger(
        TriggerCreate(
            name="New alerts",
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT],
                filter=Condition(field="severity", op=FilterOp.EQ, value="high"),
            ),
        )
    )
    await session.execute(
        delete(TableColumn).where(
            TableColumn.table_id == table.id, TableColumn.name == "severity"
        )
    )
    await session.commit()

    # A pull can still diff the broken trigger, and replace its filter.
    projection = await TRIGGER_RESOURCE_ADAPTER.project(
        _SyncService(session=session, role=svc_role)
    )
    assert len(projection.specs) == 2
    sync = WorkspaceSyncService(session, svc_role)
    with pytest.raises(TracecatValidationError, match="no longer fits"):
        await sync.project_workspace(
            resource_ids={SyncResourceType.TRIGGER: set()},
            create_missing_mappings=False,
            validate_export=True,
        )
    # A push of only the healthy trigger is not blocked by the broken one.
    selected = await sync.project_workspace(
        resource_ids={SyncResourceType.TRIGGER: {healthy.id}},
        create_missing_mappings=False,
        validate_export=True,
    )
    assert [t.name for t in selected.spec.triggers.values()] == ["Any alert"]


async def test_push_names_the_workflow_id_the_export_assigns(
    session: AsyncSession, svc_role: Role
) -> None:
    """A workflow whose short id another workflow's mapping holds is exported
    under a suffixed id, and the trigger binding names that same id."""
    table = await _table(session, svc_role)
    holder = await _workflow(session, svc_role, "Holder")
    target = await _workflow(session, svc_role, "Target")
    session.add_all(
        [
            WorkflowDefinition(
                workspace_id=svc_role.workspace_id,
                workflow_id=workflow.id,
                version=1,
                content=_workflow_spec("unused", workflow.title).definition.model_dump(
                    mode="json"
                ),
            )
            for workflow in (holder, target)
        ]
    )
    await session.commit()
    target_short_id = WorkflowUUID.new(target.id).short()
    sync = WorkspaceSyncService(session, svc_role)
    await sync._upsert_mappings(
        [
            SyncMappingTarget(
                resource_type=SyncResourceType.WORKFLOW.value,
                source_id=target_short_id,
                source_path="workflows/holder/definition.yml",
                local_id=holder.id,
            )
        ]
    )
    service = TriggersService(session, svc_role)
    created = await service.create_trigger(
        TriggerCreate(
            name="New alerts",
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT],
            ),
        )
    )
    await service.create_binding(
        created.id,
        TriggerBindingCreate(
            target=WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(target.id),
            )
        ),
    )

    projection = await sync.project_workspace(create_missing_mappings=False)

    (trigger,) = projection.spec.triggers.values()
    (binding,) = trigger.bindings
    assert binding.workflow is not None
    assert binding.workflow != target_short_id
    assert projection.spec.workflows[binding.workflow].definition.title == "Target"


async def test_raw_id_never_adopts_a_trigger_synced_under_another_id(
    session: AsyncSession, svc_role: Role
) -> None:
    table = await _table(session, svc_role)
    service = TriggersService(session, svc_role)
    existing = await service.create_trigger(
        TriggerCreate(
            name="Synced",
            config=TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table.id,
                operations=[TableTriggerOperation.INSERT],
            ),
        )
    )
    sync = WorkspaceSyncService(session, svc_role)
    await sync._upsert_mappings(
        [
            SyncMappingTarget(
                resource_type=SyncResourceType.TRIGGER.value,
                source_id=str(uuid.uuid4()),
                source_path="triggers/Synced.yml",
                local_id=existing.id,
            )
        ]
    )
    copy = _trigger_spec(table=table.name, bindings=[], source_id=str(existing.id))
    files = await _commit_files(session, svc_role, workflows=[], triggers=[copy])

    result = await _pull(session, svc_role, files)

    assert result.success, result.diagnostics
    names = await session.scalars(
        select(Trigger.name)
        .where(Trigger.workspace_id == svc_role.workspace_id)
        .order_by(Trigger.name)
    )
    assert list(names) == ["New alerts", "Synced"]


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
