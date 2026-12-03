"""Trigger resource adapter: one file per trigger with its settings and bindings.

Only ``table`` triggers sync today. Reads and writes go through
:class:`~tracecat.triggers.service.TriggersService`, the service behind the
Triggers tab and the MCP tools, so a pull runs the same checks: the kind's
entitlement, ``table:read``, and the right to run each target it binds.

Every reference is a Git source id: the table, and each binding's workflow or
agent preset. A pull resolves them inside the destination workspace only, via
its sync mappings or the resource's own id or name there. A binding whose
target is neither in the commit nor in the workspace is skipped (the trigger
still syncs) and listed in the pull preview; a trigger whose table is missing
blocks the pull.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from pydantic import BaseModel
from sqlalchemy import select

from tracecat.authz.controls import check_scopes
from tracecat.db.models import AgentPreset, Table, Trigger, Workflow
from tracecat.exceptions import TracecatValidationError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams
from tracecat.sync import PullDiagnostic
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import TriggerKind, TriggerTargetType
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    TableTriggerConfig,
    TableTriggerConfigRead,
    TriggerBindingCreate,
    TriggerBindingRead,
    TriggerBindingUpdate,
    TriggerCreate,
    TriggerRead,
    TriggerUpdate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService
from tracecat.workspace_sync.adapters.agent_preset import AgentPresetAdapter
from tracecat.workspace_sync.adapters.base import (
    FlatManifestAdapter,
    ImportedResource,
    ProjectedResource,
    ResourceProjection,
    SyncMappingService,
)
from tracecat.workspace_sync.adapters.table import TableAdapter
from tracecat.workspace_sync.adapters.workflow import WorkflowAdapter
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    TRIGGER_ROOT,
    TableTriggerSettingsSpec,
    TriggerBindingSpec,
    TriggerResourceSpec,
    WorkspaceSpec,
)
from tracecat.workspace_sync.types import PathsByType

# Only used to read and mint the source ids of what triggers reference.
_TABLES = TableAdapter()
_WORKFLOWS = WorkflowAdapter()
_PRESETS = AgentPresetAdapter()

_SYNCED_KINDS = (TriggerKind.TABLE,)
"""Trigger kinds this adapter projects and imports."""

_PAGE_SIZE = 100


@dataclass(frozen=True, slots=True)
class TriggerReferenceCheck:
    """Problems with what a commit's triggers reference, found before a pull."""

    errors: list[PullDiagnostic]
    """References that block the pull: a trigger's missing table."""
    warnings: list[PullDiagnostic]
    """Bindings the pull will skip, for the user to fix after it."""


class TriggerAdapter(FlatManifestAdapter):
    """Sync adapter for triggers.

    A trigger's Git identity is a UUID, minted from its own row id on first
    push, because trigger names are not unique. Its file is named after its
    name. Managed rollouts carry no triggers.
    """

    resource_type = SyncResourceType.TRIGGER
    spec_attr = "triggers"
    model = TriggerResourceSpec
    read_scope = "trigger:read"
    create_scope = "trigger:create"
    update_scope = "trigger:update"
    required_entitlements = frozenset({Entitlement.TABLE_TRIGGERS})
    root = TRIGGER_ROOT

    async def project(
        self, workspace_service: SyncMappingService
    ) -> ResourceProjection:
        """Project every table trigger the caller can read into specs."""
        if workspace_service.is_managed_rollout:
            return ResourceProjection(specs={}, resources=[])
        triggers = await _list_triggers(_service(workspace_service))
        if not triggers:
            return ResourceProjection(specs={}, resources=[])
        mapped = await self.source_ids_by_local_id(workspace_service)
        table_ids = await _table_source_ids(workspace_service)
        workflow_ids = await _workflow_source_ids(workspace_service)
        preset_ids = await _preset_source_ids(workspace_service)
        specs: dict[str, BaseModel] = {}
        resources: list[ProjectedResource] = []
        for trigger in triggers:
            config = cast(TableTriggerConfigRead, trigger.config)
            source_id = mapped.get(trigger.id) or str(trigger.id)
            specs[source_id] = TriggerResourceSpec(
                id=source_id,
                name=trigger.name,
                kind=TriggerKind.TABLE,
                status=trigger.status,
                settings=TableTriggerSettingsSpec(
                    table=table_ids[config.table_id],
                    operations=config.operations,
                    filter=config.filter,
                ),
                bindings=[
                    _binding_spec(binding, workflow_ids, preset_ids)
                    for binding in sorted(
                        trigger.bindings,
                        key=lambda each: (each.target_type, str(each.target_id)),
                    )
                ],
            )
            resources.append(self.projected_resource(source_id, trigger.id))
        return ResourceProjection(specs=specs, resources=resources)

    async def referenced_local_ids(
        self, workspace_service: SyncMappingService, local_ids: set[uuid.UUID]
    ) -> dict[SyncResourceType, set[uuid.UUID]]:
        """Return the tables, workflows and agent presets the triggers reference.

        A push of triggers carries them, so a pull can resolve the triggers.
        An empty ``local_ids`` selects every trigger.
        """
        referenced: dict[SyncResourceType, set[uuid.UUID]] = {
            SyncResourceType.TABLE: set(),
            SyncResourceType.WORKFLOW: set(),
            SyncResourceType.AGENT_PRESET: set(),
        }
        for trigger in await _list_triggers(_service(workspace_service)):
            if local_ids and trigger.id not in local_ids:
                continue
            config = cast(TableTriggerConfigRead, trigger.config)
            referenced[SyncResourceType.TABLE].add(config.table_id)
            for binding in trigger.bindings:
                match binding.target_type:
                    case TriggerTargetType.WORKFLOW:
                        referenced[SyncResourceType.WORKFLOW].add(binding.target_id)
                    case TriggerTargetType.AGENT:
                        referenced[SyncResourceType.AGENT_PRESET].add(binding.target_id)
        return {resource_type: ids for resource_type, ids in referenced.items() if ids}

    async def reference_check(
        self,
        workspace_service: SyncMappingService,
        spec: WorkspaceSpec,
        *,
        paths: PathsByType,
    ) -> TriggerReferenceCheck:
        """Check what each trigger references, in the commit first, then locally."""
        errors: list[PullDiagnostic] = []
        warnings: list[PullDiagnostic] = []
        for source_id, trigger in sorted(spec.triggers.items()):
            path = self.path_in(paths, source_id)
            table = trigger.settings.table
            if (
                table not in spec.tables
                and await _local_table_id(workspace_service, table) is None
            ):
                errors.append(
                    PullDiagnostic(
                        workflow_path=path,
                        workflow_title=trigger.name,
                        error_type="dependency",
                        message=(
                            f"Trigger {trigger.name!r} fires on table {table!r}, "
                            "which is in neither this commit nor the workspace"
                        ),
                        details={"code": "trigger_table_not_found", "table": table},
                    )
                )
            for binding in trigger.bindings:
                if await _binding_in_commit_or_local(workspace_service, spec, binding):
                    continue
                warnings.append(_skipped_binding(path, trigger, binding))
        return TriggerReferenceCheck(errors=errors, warnings=warnings)

    async def import_specs(
        self,
        workspace_service: SyncMappingService,
        workspace_spec: WorkspaceSpec,
    ) -> list[ImportedResource]:
        """Create or update each trigger and reconcile its bindings.

        Runs after workflows, so the targets the commit carries are mapped.
        Bindings to targets the workspace lacks are skipped.
        """
        if workspace_service.is_managed_rollout or not workspace_spec.triggers:
            return []
        service = _service(workspace_service)
        imported: list[ImportedResource] = []
        for source_id, spec in sorted(workspace_spec.triggers.items()):
            table_id = await _local_table_id(workspace_service, spec.settings.table)
            if table_id is None:
                raise TracecatValidationError(
                    f"Trigger {spec.name!r} fires on a table that does not exist "
                    "in this workspace"
                )
            config = TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table_id,
                operations=spec.settings.operations,
                filter=spec.settings.filter,
            )
            trigger_id = await self._local_trigger_id(workspace_service, source_id)
            if trigger_id is None:
                trigger = await service.create_trigger(
                    TriggerCreate(name=spec.name, config=config, status=spec.status),
                    commit=False,
                )
                trigger_id = trigger.id
                current_bindings: list[TriggerBindingRead] = []
            else:
                current = await service.get_trigger(trigger_id)
                if update := _trigger_update(current, spec, config):
                    await service.update_trigger(trigger_id, update, commit=False)
                current_bindings = current.bindings
            await _reconcile_bindings(
                workspace_service, service, trigger_id, current_bindings, spec
            )
            imported.append(self.imported_resource(source_id, trigger_id))
        return imported

    async def _local_trigger_id(
        self, workspace_service: SyncMappingService, source_id: str
    ) -> uuid.UUID | None:
        """Find the workspace's synced trigger for ``source_id``.

        Falls back to the trigger whose own id is ``source_id``: the id a first
        push mints, before any mapping exists. Either way the trigger must be
        a synced kind in this workspace.
        """
        candidates = [await self.local_id_for_source_id(workspace_service, source_id)]
        candidates.append(uuid.UUID(source_id))
        for candidate in candidates:
            if candidate is None:
                continue
            found = await workspace_service.session.scalar(
                select(Trigger.id).where(
                    Trigger.workspace_id == workspace_service.workspace_id,
                    Trigger.id == candidate,
                    Trigger.kind.in_([kind.value for kind in _SYNCED_KINDS]),
                )
            )
            if found is not None:
                return found
        return None


def _service(workspace_service: SyncMappingService) -> TriggersService:
    return TriggersService(workspace_service.session, role=workspace_service.role)


async def _list_triggers(service: TriggersService) -> list[TriggerRead]:
    """Read every synced trigger through the service, oldest first."""
    triggers: list[TriggerRead] = []
    for kind in _SYNCED_KINDS:
        cursor: str | None = None
        while True:
            page = await service.list_triggers(
                PageParams(limit=_PAGE_SIZE, cursor=cursor),
                kind=kind,
                order_by="created_at",
                sort="asc",
            )
            triggers.extend(page.items)
            if not page.has_more or page.next_cursor is None:
                break
            cursor = page.next_cursor
    return triggers


def _binding_spec(
    binding: TriggerBindingRead,
    workflow_ids: Mapping[uuid.UUID, str],
    preset_ids: Mapping[uuid.UUID, str],
) -> TriggerBindingSpec:
    match binding.target_type:
        case TriggerTargetType.WORKFLOW:
            return TriggerBindingSpec(
                workflow=workflow_ids.get(binding.target_id)
                or WorkflowUUID.new(binding.target_id).short(),
                status=binding.status,
            )
        case TriggerTargetType.AGENT:
            return TriggerBindingSpec(
                agent=preset_ids.get(binding.target_id) or str(binding.target_id),
                instruction=binding.instruction,
                status=binding.status,
            )


def _trigger_update(
    current: TriggerRead, spec: TriggerResourceSpec, config: TableTriggerConfig
) -> TriggerUpdate | None:
    """Return only what changes, so an unchanged trigger is not written."""
    current_config = cast(TableTriggerConfigRead, current.config)
    changed_config = (
        current_config.table_id != config.table_id
        or current_config.operations != config.operations
        or _filter_data(current_config) != _filter_data(config)
        or current_config.filter_error is not None
    )
    update = TriggerUpdate(
        name=spec.name if spec.name != current.name else None,
        config=config if changed_config else None,
        status=spec.status if spec.status != current.status else None,
    )
    if update.name is None and update.config is None and update.status is None:
        return None
    return update


def _filter_data(config: TableTriggerConfig) -> object:
    if config.filter is None:
        return None
    return config.filter.model_dump(mode="json", exclude_none=True)


async def _reconcile_bindings(
    workspace_service: SyncMappingService,
    service: TriggersService,
    trigger_id: uuid.UUID,
    current: list[TriggerBindingRead],
    spec: TriggerResourceSpec,
) -> None:
    """Make the trigger's bindings match the file, skipping missing targets.

    A binding the file no longer lists is deleted, which needs
    ``trigger:delete`` as on the route.
    """
    by_target = {
        (TriggerTargetType(binding.target_type), binding.target_id): binding
        for binding in current
    }
    wanted: set[tuple[TriggerTargetType, uuid.UUID]] = set()
    for binding in spec.bindings:
        target = await _local_target(workspace_service, binding)
        if target is None:
            continue
        wanted.add(target)
        target_type, target_id = target
        existing = by_target.get(target)
        if existing is None:
            await service.create_binding(
                trigger_id,
                TriggerBindingCreate(
                    target=_binding_target(target_type, target_id, binding),
                    status=binding.status,
                ),
                commit=False,
            )
            continue
        instruction = (
            binding.instruction
            if binding.instruction is not None
            and binding.instruction != existing.instruction
            else None
        )
        status = binding.status if binding.status != existing.status else None
        if instruction is not None or status is not None:
            await service.update_binding(
                trigger_id,
                existing.id,
                TriggerBindingUpdate(status=status, instruction=instruction),
                commit=False,
            )
    stale = [binding for key, binding in by_target.items() if key not in wanted]
    if stale:
        check_scopes(service.role, "trigger:delete")
    for binding in stale:
        await service.delete_binding(trigger_id, binding.id, commit=False)


def _binding_target(
    target_type: TriggerTargetType, target_id: uuid.UUID, binding: TriggerBindingSpec
) -> WorkflowBindingTarget | AgentBindingTarget:
    match target_type:
        case TriggerTargetType.WORKFLOW:
            return WorkflowBindingTarget(
                type=TriggerTargetType.WORKFLOW,
                workflow_id=WorkflowUUID.new(target_id),
            )
        case TriggerTargetType.AGENT:
            # The spec requires an instruction on every agent binding.
            return AgentBindingTarget(
                type=TriggerTargetType.AGENT,
                agent_preset_id=target_id,
                instruction=binding.instruction or "",
            )


def _skipped_binding(
    path: str, trigger: TriggerResourceSpec, binding: TriggerBindingSpec
) -> PullDiagnostic:
    target_type, target = binding.target_key()
    noun = "workflow" if target_type == "workflow" else "agent"
    return PullDiagnostic(
        workflow_path=path,
        workflow_title=trigger.name,
        error_type="dependency",
        message=(
            f"Trigger {trigger.name!r} will not start {noun} {target!r}: it is in "
            "neither this commit nor the workspace. The trigger is pulled without "
            "it; add the target in the Triggers tab once it exists."
        ),
        details={
            "code": "trigger_binding_target_not_found",
            "target_type": target_type,
            "target": target,
        },
    )


async def _binding_in_commit_or_local(
    workspace_service: SyncMappingService,
    spec: WorkspaceSpec,
    binding: TriggerBindingSpec,
) -> bool:
    if binding.workflow is not None and binding.workflow in spec.workflows:
        return True
    if binding.agent is not None and binding.agent in spec.agent_presets:
        return True
    return await _local_target(workspace_service, binding) is not None


async def _local_target(
    workspace_service: SyncMappingService, binding: TriggerBindingSpec
) -> tuple[TriggerTargetType, uuid.UUID] | None:
    """Resolve a binding's target inside this workspace, or ``None``."""
    if binding.workflow is not None:
        workflow_id = await _local_workflow_id(workspace_service, binding.workflow)
        if workflow_id is None:
            return None
        return (TriggerTargetType.WORKFLOW, workflow_id)
    if binding.agent is not None:
        preset_id = await _local_preset_id(workspace_service, binding.agent)
        if preset_id is None:
            return None
        return (TriggerTargetType.AGENT, preset_id)
    return None


async def _local_table_id(
    workspace_service: SyncMappingService, source_id: str
) -> uuid.UUID | None:
    """Resolve a table source id: its mapping, else a table of that name."""
    session = workspace_service.session
    workspace_id = workspace_service.workspace_id
    if mapped := await _TABLES.local_id_for_source_id(workspace_service, source_id):
        if found := await session.scalar(
            select(Table.id).where(
                Table.workspace_id == workspace_id, Table.id == mapped
            )
        ):
            return found
    return await session.scalar(
        select(Table.id).where(
            Table.workspace_id == workspace_id, Table.name == source_id
        )
    )


async def _local_workflow_id(
    workspace_service: SyncMappingService, source_id: str
) -> uuid.UUID | None:
    """Resolve a workflow source id: its mapping, else the workflow's own short id."""
    session = workspace_service.session
    workspace_id = workspace_service.workspace_id
    candidates: list[uuid.UUID] = []
    if mapped := await _WORKFLOWS.local_id_for_source_id(workspace_service, source_id):
        candidates.append(mapped)
    try:
        candidates.append(WorkflowUUID.new(source_id))
    except ValueError:
        pass
    for candidate in candidates:
        if found := await session.scalar(
            select(Workflow.id).where(
                Workflow.workspace_id == workspace_id, Workflow.id == candidate
            )
        ):
            return found
    return None


async def _local_preset_id(
    workspace_service: SyncMappingService, source_id: str
) -> uuid.UUID | None:
    """Resolve an agent preset source id: its mapping, else a preset of that slug."""
    session = workspace_service.session
    workspace_id = workspace_service.workspace_id
    if mapped := await _PRESETS.local_id_for_source_id(workspace_service, source_id):
        if found := await session.scalar(
            select(AgentPreset.id).where(
                AgentPreset.workspace_id == workspace_id,
                AgentPreset.id == mapped,
                AgentPreset.deleted_at.is_(None),
            )
        ):
            return found
    return await session.scalar(
        select(AgentPreset.id).where(
            AgentPreset.workspace_id == workspace_id,
            AgentPreset.slug == source_id,
            AgentPreset.deleted_at.is_(None),
        )
    )


async def _table_source_ids(
    workspace_service: SyncMappingService,
) -> dict[uuid.UUID, str]:
    """Source id of every table, minted as the table adapter's projection does."""
    rows = await workspace_service.session.execute(
        select(Table.id, Table.name)
        .where(Table.workspace_id == workspace_service.workspace_id)
        .order_by(Table.name.asc(), Table.id.asc())
    )
    assigner = await _TABLES.source_id_assigner(workspace_service)
    return {table_id: assigner.assign(table_id, name) for table_id, name in rows}


async def _preset_source_ids(
    workspace_service: SyncMappingService,
) -> dict[uuid.UUID, str]:
    """Source id of every agent preset, minted as its adapter's projection does."""
    rows = await workspace_service.session.execute(
        select(AgentPreset.id, AgentPreset.slug)
        .where(
            AgentPreset.workspace_id == workspace_service.workspace_id,
            AgentPreset.deleted_at.is_(None),
        )
        .order_by(AgentPreset.slug.asc(), AgentPreset.id.asc())
    )
    assigner = await _PRESETS.source_id_assigner(workspace_service)
    return {preset_id: assigner.assign(preset_id, slug) for preset_id, slug in rows}


async def _workflow_source_ids(
    workspace_service: SyncMappingService,
) -> dict[uuid.UUID, str]:
    """Mapped source id of every synced workflow, keyed by local id."""
    return await _WORKFLOWS.source_ids_by_local_id(workspace_service)


__all__ = ["TriggerAdapter", "TriggerReferenceCheck"]
