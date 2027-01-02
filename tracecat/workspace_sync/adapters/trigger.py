"""Trigger resource adapter: one file per trigger with its settings and bindings.

``table`` and ``object_storage`` triggers sync. Reads and writes go through
:class:`~tracecat.triggers.service.TriggersService`, the service behind the
Triggers tab and the MCP tools, so a pull runs the same checks: the kind's
entitlement, ``table:read`` for table triggers, and the right to run each
target it binds.

A trigger names what it references the way those resources import: its table
by name, its event source by the source's Git id, a workflow binding by the
workflow's Git source id, an agent binding by the preset's slug. Every
reference must be in the same commit, and a pull resolves it to the resource
that commit imports into the destination workspace, never to anything outside
it. A binding whose target is not in the commit is skipped (the trigger still
syncs) and listed in the pull preview; a trigger whose table or event source
is not in the commit blocks the pull.

Object storage triggers follow their entitlement differently from table
triggers: a pull without ``object_triggers`` skips them with a warning
(see ``without_unavailable_sources``), while table trigger files without
``table_triggers`` refuse the pull.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, TypedDict

import yaml
from pydantic import BaseModel
from sqlalchemy import select, true

from tracecat.authz.controls import check_scopes
from tracecat.db.models import AgentPreset, Table, Trigger, Workflow
from tracecat.exceptions import TracecatValidationError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams
from tracecat.sync import PullDiagnostic
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import TriggerKind, TriggerStatus, TriggerTargetType
from tracecat.triggers.handlers import get_handler
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    ObjectStorageTriggerConfig,
    ObjectStorageTriggerConfigRead,
    TableTriggerConfig,
    TableTriggerConfigRead,
    TriggerBindingCreate,
    TriggerBindingRead,
    TriggerBindingUpdate,
    TriggerConfig,
    TriggerCreate,
    TriggerRead,
    TriggerUpdate,
    WorkflowBindingTarget,
)
from tracecat.triggers.service import TriggersService
from tracecat.workspace_sync.adapters.base import (
    FlatManifestAdapter,
    ImportedResource,
    ProjectedResource,
    ResourceProjection,
    SyncMappingService,
)
from tracecat.workspace_sync.adapters.event_source import EventSourceAdapter
from tracecat.workspace_sync.adapters.workflow import WorkflowAdapter
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    TRIGGER_ROOT,
    ObjectStorageTriggerSettingsSpec,
    TableTriggerSettingsSpec,
    TriggerBindingSpec,
    TriggerResourceSpec,
    WorkspaceSpec,
)
from tracecat.workspace_sync.types import PathsByType

# Only used to read the source ids of the workflows triggers start.
_WORKFLOWS = WorkflowAdapter()
# Only used to read the source ids of the event sources triggers read.
_EVENT_SOURCES = EventSourceAdapter()

SYNCED_TRIGGER_KINDS = (TriggerKind.TABLE, TriggerKind.OBJECT_STORAGE)
"""Trigger kinds this adapter projects and imports."""
_KIND_READ_SCOPES = frozenset(
    scope
    for scope in (get_handler(kind).read_scope for kind in SYNCED_TRIGGER_KINDS)
    if scope is not None
)
"""Scopes the trigger service needs to show each synced kind."""

_PAGE_SIZE = 100


@dataclass(frozen=True, slots=True)
class TriggerReferenceCheck:
    """Problems with what a commit's triggers reference, found before a pull."""

    errors: list[PullDiagnostic]
    """References that block the pull: a trigger's missing table or source."""
    warnings: list[PullDiagnostic]
    """Bindings the pull will skip, for the user to fix after it."""


class TriggerAdapter(FlatManifestAdapter):
    """Sync adapter for triggers.

    A trigger's Git identity is a UUID, minted from its own row id on first
    push, because trigger names are not unique. Its file is named after its
    name. The content pack carries no triggers.
    """

    resource_type = SyncResourceType.TRIGGER
    spec_attr = "triggers"
    model = TriggerResourceSpec
    read_scope = "trigger:read"
    root_read_scopes = _KIND_READ_SCOPES
    create_scope = "trigger:create"
    update_scope = "trigger:update"
    # Either kind's feature lets the type sync; each kind syncs only with its own.
    required_entitlements = frozenset(
        {Entitlement.TABLE_TRIGGERS, Entitlement.OBJECT_TRIGGERS}
    )
    entitled_by_any = True
    root = TRIGGER_ROOT

    def pull_entitlements(self, spec: WorkspaceSpec) -> frozenset[Entitlement]:
        """Table trigger files need ``table_triggers``, or the pull is refused.

        Object storage triggers never refuse a pull: one without their
        entitlement skips them (``without_unavailable_sources``).
        """
        if any(trigger.kind == TriggerKind.TABLE for trigger in spec.triggers.values()):
            return frozenset({Entitlement.TABLE_TRIGGERS})
        return frozenset()

    def spec_read_scopes(self, spec: WorkspaceSpec) -> frozenset[str]:
        """The read scopes of the trigger kinds in ``spec``: ``table:read``
        only when it holds a table trigger.
        """
        kinds = {trigger.kind for trigger in spec.triggers.values()}
        return frozenset(
            scope for kind in kinds if (scope := get_handler(kind).read_scope)
        )

    async def project(
        self, workspace_service: SyncMappingService
    ) -> ResourceProjection:
        """Project every synced trigger the caller can read into specs.

        The service lists only kinds the organization is entitled to.
        """
        if workspace_service.is_managed_writer:
            return ResourceProjection(specs={}, resources=[])
        triggers = await _list_triggers(_service(workspace_service))
        if not triggers:
            return ResourceProjection(specs={}, resources=[])
        mapped = await self.source_ids_by_local_id(workspace_service)
        table_names = await _table_names(workspace_service)
        source_ids = await _EVENT_SOURCES.source_ids_by_local_id(workspace_service)
        preset_slugs = await _preset_slugs(workspace_service)
        specs: dict[str, BaseModel] = {}
        resources: list[ProjectedResource] = []
        for trigger in triggers:
            source_id = mapped.get(trigger.id) or str(trigger.id)
            settings = _settings_spec(trigger, table_names, source_ids)
            specs[source_id] = TriggerResourceSpec(
                id=source_id,
                name=trigger.name,
                kind=(
                    TriggerKind.TABLE
                    if isinstance(settings, TableTriggerSettingsSpec)
                    else TriggerKind.OBJECT_STORAGE
                ),
                status=trigger.status,
                settings=settings,
                bindings=_sorted_bindings(
                    _binding_spec(binding, preset_slugs) for binding in trigger.bindings
                ),
            )
            resources.append(self.projected_resource(source_id, trigger.id))
        return ResourceProjection(specs=specs, resources=resources)

    async def validate_export(
        self,
        workspace_service: SyncMappingService,
        local_ids: set[uuid.UUID] | None,
    ) -> None:
        """Refuse a push whose trigger files would be wrong. Push only.

        ``local_ids`` are the triggers the push selects; ``None`` or empty
        selects every trigger.

        Raises:
            ScopeDeniedError: If the workspace has synced triggers and the
                caller lacks a synced kind's read scope. The service leaves
                those triggers out, and the push would delete their files.
            TracecatValidationError: If a trigger's filter no longer fits its
                table, which a pull would refuse.
        """
        for kind in SYNCED_TRIGGER_KINDS:
            handler = get_handler(kind)
            if (scope := handler.read_scope) is None:
                continue
            # A kind the plan lacks is neither exported nor deleted: the
            # listing leaves it out and the push keeps its files.
            if (
                entitlement := handler.entitlement
            ) is not None and not await workspace_service.has_entitlement(entitlement):
                continue
            # Only the triggers this push exports: all of them, or the
            # selected ones.
            selected = Trigger.id.in_(local_ids) if local_ids else true()
            has_triggers = await workspace_service.session.scalar(
                select(Trigger.id)
                .where(
                    Trigger.workspace_id == workspace_service.workspace_id,
                    Trigger.kind == kind.value,
                    selected,
                )
                .limit(1)
            )
            if has_triggers is not None:
                check_scopes(workspace_service.role, scope)
        for trigger in await _list_triggers(_service(workspace_service)):
            if local_ids and trigger.id not in local_ids:
                continue
            config = trigger.config
            if (
                isinstance(config, TableTriggerConfigRead)
                and config.filter_error is not None
            ):
                raise TracecatValidationError(
                    f"Trigger {trigger.name!r} has a filter that no longer fits "
                    f"table {config.table_name!r} ({config.filter_error}). "
                    "Fix its filter before pushing."
                )

    async def referenced_local_ids(
        self, workspace_service: SyncMappingService, local_ids: set[uuid.UUID]
    ) -> dict[SyncResourceType, set[uuid.UUID]]:
        """Return the tables, event sources, workflows and agent presets the
        triggers reference.

        A push of triggers carries them, so a pull can resolve the triggers.
        An empty ``local_ids`` selects every trigger.
        """
        referenced: dict[SyncResourceType, set[uuid.UUID]] = {
            SyncResourceType.TABLE: set(),
            SyncResourceType.EVENT_SOURCE: set(),
            SyncResourceType.WORKFLOW: set(),
            SyncResourceType.AGENT_PRESET: set(),
        }
        for trigger in await _list_triggers(_service(workspace_service)):
            if local_ids and trigger.id not in local_ids:
                continue
            match trigger.config:
                case TableTriggerConfigRead(table_id=table_id):
                    referenced[SyncResourceType.TABLE].add(table_id)
                case ObjectStorageTriggerConfigRead(source_id=event_source_id):
                    referenced[SyncResourceType.EVENT_SOURCE].add(event_source_id)
                case _:
                    pass
            for binding in trigger.bindings:
                match binding.target_type:
                    case TriggerTargetType.WORKFLOW:
                        referenced[SyncResourceType.WORKFLOW].add(binding.target_id)
                    case TriggerTargetType.AGENT:
                        referenced[SyncResourceType.AGENT_PRESET].add(binding.target_id)
        return {resource_type: ids for resource_type, ids in referenced.items() if ids}

    def reference_check(
        self, spec: WorkspaceSpec, *, paths: PathsByType
    ) -> TriggerReferenceCheck:
        """Check that each trigger's table or event source, and its binding
        targets, are in the commit."""
        errors: list[PullDiagnostic] = []
        warnings: list[PullDiagnostic] = []
        for source_id, trigger in sorted(spec.triggers.items()):
            path = self.path_in(paths, source_id)
            if (error := _missing_feed(spec, path, trigger)) is not None:
                errors.append(error)
            for binding in trigger.bindings:
                if not _target_in_commit(spec, binding):
                    warnings.append(_skipped_binding(path, source_id, trigger, binding))
        return TriggerReferenceCheck(errors=errors, warnings=warnings)

    async def import_specs(
        self,
        workspace_service: SyncMappingService,
        workspace_spec: WorkspaceSpec,
    ) -> list[ImportedResource]:
        """Create or update each trigger and reconcile its bindings.

        Runs after workflows, so the targets the commit carries are imported
        and mapped. Bindings to targets the commit lacks are skipped. A pull
        that applies only what changed passes the whole commit as
        ``commit_spec``: references are checked against it, so an unchanged
        table or target still counts as in the commit.
        """
        if workspace_service.is_managed_writer or not workspace_spec.triggers:
            return []
        commit = workspace_service.commit_spec or workspace_spec
        service = _service(workspace_service)
        imported: list[ImportedResource] = []
        for source_id, spec in sorted(workspace_spec.triggers.items()):
            config = await _local_config(workspace_service, commit, spec)
            wanted = await _wanted_bindings(workspace_service, commit, spec)
            trigger_id = await self._local_trigger_id(workspace_service, source_id)
            if trigger_id is None:
                trigger = await service.create_trigger(
                    TriggerCreate(name=spec.name, config=config, status=spec.status),
                    commit=False,
                )
                trigger_id = trigger.id
                kept: list[TriggerBindingRead] = []
            else:
                current = await service.get_trigger(trigger_id)
                # Disarm bindings before updating the trigger so dropped or
                # offline targets are removed first.
                kept = await _disarm_bindings(
                    service, trigger_id, current.bindings, wanted
                )
                if update := _trigger_update(current, spec, config):
                    await service.update_trigger(trigger_id, update, commit=False)
            await _upsert_bindings(service, trigger_id, kept, wanted)
            imported.append(self.imported_resource(source_id, trigger_id))
        return imported

    async def _local_trigger_id(
        self, workspace_service: SyncMappingService, source_id: str
    ) -> uuid.UUID | None:
        """Find the workspace's synced trigger for ``source_id``.

        Falls back to the trigger whose own id is ``source_id``: the id a first
        push mints, before any mapping exists. That fallback skips a trigger
        already synced under another source id, so one trigger never takes two
        Git identities. Either way the trigger must be a synced kind in this
        workspace.
        """
        candidate = await self.local_id_for_source_id(workspace_service, source_id)
        if candidate is None:
            own_id = uuid.UUID(source_id)
            mapped = await self.source_ids_by_local_id(workspace_service)
            if own_id in mapped:
                return None
            candidate = own_id
        return await workspace_service.session.scalar(
            select(Trigger.id).where(
                Trigger.workspace_id == workspace_service.workspace_id,
                Trigger.id == candidate,
                Trigger.kind.in_([kind.value for kind in SYNCED_TRIGGER_KINDS]),
            )
        )


def _service(workspace_service: SyncMappingService) -> TriggersService:
    return TriggersService(workspace_service.session, role=workspace_service.role)


async def _list_triggers(service: TriggersService) -> list[TriggerRead]:
    """Read every synced trigger through the service, oldest first."""
    triggers: list[TriggerRead] = []
    for kind in SYNCED_TRIGGER_KINDS:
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


def _settings_spec(
    trigger: TriggerRead,
    table_names: Mapping[uuid.UUID, str],
    source_ids: Mapping[uuid.UUID, str],
) -> TableTriggerSettingsSpec | ObjectStorageTriggerSettingsSpec:
    """A trigger's settings, naming its table or event source by Git identity.

    An event source is named by its sync mapping or its own id, as the event
    source export names it.
    """
    match trigger.config:
        case TableTriggerConfigRead() as config:
            return TableTriggerSettingsSpec(
                table=table_names[config.table_id],
                operations=config.operations,
                filter=config.filter,
            )
        case ObjectStorageTriggerConfigRead() as config:
            return ObjectStorageTriggerSettingsSpec(
                source=source_ids.get(config.source_id) or str(config.source_id),
                key_prefix=config.key_prefix,
            )
        case _:
            raise ValueError(f"{trigger.kind.value!r} triggers do not sync")


class _MissingTableFeedDetails(TypedDict):
    """Structured diagnostic details when a trigger's table is missing."""

    code: Literal["trigger_table_not_found"]
    table: str


class _MissingSourceFeedDetails(TypedDict):
    """Structured diagnostic details when a trigger's event source is missing."""

    code: Literal["trigger_source_not_found"]
    event_source: str


type _MissingFeedDetails = _MissingTableFeedDetails | _MissingSourceFeedDetails


class _SkippedBindingDetails(TypedDict):
    """Structured diagnostic details when a trigger binding's target is missing."""

    code: Literal["trigger_binding_target_not_found"]
    trigger: str
    target_type: Literal["workflow", "agent"]
    target: str


def _missing_feed(
    spec: WorkspaceSpec, path: str, trigger: TriggerResourceSpec
) -> PullDiagnostic | None:
    """A blocking error if the trigger's table or event source is not in the commit."""
    match trigger.settings:
        case TableTriggerSettingsSpec(table=table):
            if _table_in_commit(spec, table):
                return None
            message = (
                f"Trigger {trigger.name!r} fires on table {table!r}, "
                "which is not in this commit"
            )
            details: _MissingFeedDetails = {
                "code": "trigger_table_not_found",
                "table": table,
            }
        case ObjectStorageTriggerSettingsSpec(source=event_source):
            if event_source in spec.event_sources:
                return None
            message = (
                f"Trigger {trigger.name!r} reads event source {event_source!r}, "
                "which is not in this commit"
            )
            details = {"code": "trigger_source_not_found", "event_source": event_source}
    return PullDiagnostic(
        workflow_path=path,
        workflow_title=trigger.name,
        error_type="dependency",
        message=message,
        details=dict(details),
    )


async def _local_config(
    workspace_service: SyncMappingService,
    commit: WorkspaceSpec,
    spec: TriggerResourceSpec,
) -> TableTriggerConfig | ObjectStorageTriggerConfig:
    """The trigger's config with its table or event source resolved locally.

    The table or source must be in the commit; it resolves to the one the
    commit imported into this workspace.

    Raises:
        TracecatValidationError: If it is not in the commit.
    """
    match spec.settings:
        case TableTriggerSettingsSpec() as settings:
            table_id = (
                await _local_table_id(workspace_service, settings.table)
                if _table_in_commit(commit, settings.table)
                else None
            )
            if table_id is None:
                raise TracecatValidationError(
                    f"Trigger {spec.name!r} fires on table "
                    f"{settings.table!r}, which is not in this commit"
                )
            return TableTriggerConfig(
                kind=TriggerKind.TABLE,
                table_id=table_id,
                operations=settings.operations,
                filter=settings.filter,
            )
        case ObjectStorageTriggerSettingsSpec() as settings:
            source_id = (
                await _EVENT_SOURCES.local_source_id(workspace_service, settings.source)
                if settings.source in commit.event_sources
                else None
            )
            if source_id is None:
                raise TracecatValidationError(
                    f"Trigger {spec.name!r} reads event source "
                    f"{settings.source!r}, which is not in this commit"
                )
            return ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE,
                source_id=source_id,
                key_prefix=settings.key_prefix,
            )


def _binding_spec(
    binding: TriggerBindingRead, preset_slugs: Mapping[uuid.UUID, str]
) -> TriggerBindingSpec:
    match binding.target_type:
        case TriggerTargetType.WORKFLOW:
            # The workflow's own short id; ``with_workflow_source_ids`` swaps
            # in the source id the export assigns it.
            return TriggerBindingSpec(
                workflow=WorkflowUUID.new(binding.target_id).short(),
                status=binding.status,
            )
        case TriggerTargetType.AGENT:
            return TriggerBindingSpec(
                agent=preset_slugs.get(binding.target_id) or str(binding.target_id),
                instruction=binding.instruction,
                status=binding.status,
            )


def with_workflow_source_ids(
    triggers: Mapping[str, TriggerResourceSpec], source_ids: Mapping[str, str]
) -> dict[str, TriggerResourceSpec]:
    """Rewrite workflow bindings from short ids to the export's source ids.

    Projection names each bound workflow by its short id. ``source_ids`` maps
    a short id to the source id the same export gives that workflow, so the
    binding names exactly the workflow file the export writes.
    """
    return {
        source_id: trigger.model_copy(
            update={
                "bindings": _sorted_bindings(
                    binding.model_copy(
                        update={"workflow": source_ids[binding.workflow]}
                    )
                    if binding.workflow is not None and binding.workflow in source_ids
                    else binding
                    for binding in trigger.bindings
                )
            }
        )
        for source_id, trigger in triggers.items()
    }


def trigger_files_of_kinds(
    files: Mapping[str, str], root: str, kinds: Collection[TriggerKind]
) -> list[str]:
    """Return the trigger files under ``root`` whose ``kind`` is in ``kinds``.

    A full push from an organization entitled to only some trigger kinds
    deletes stale files of those kinds alone: every other file under the
    root, such as one another workspace pushed, stays. A file that does not
    parse, or names no kind, stays too.
    """
    wanted = {kind.value for kind in kinds}
    paths: list[str] = []
    for path, content in files.items():
        if not path.startswith(f"{root}/"):
            continue
        try:
            raw = yaml.safe_load(content)
        except yaml.YAMLError:
            continue
        match raw:
            case {"kind": str(kind)} if kind in wanted:
                paths.append(path)
            case _:
                pass
    return sorted(paths)


def _sorted_bindings(
    bindings: Iterable[TriggerBindingSpec],
) -> list[TriggerBindingSpec]:
    """Order bindings by their Git identity, the same in every workspace."""
    return sorted(bindings, key=lambda binding: binding.target_key())


def _trigger_update(
    current: TriggerRead,
    spec: TriggerResourceSpec,
    config: TableTriggerConfig | ObjectStorageTriggerConfig,
) -> TriggerUpdate | None:
    """Return only what changes, so an unchanged trigger is not written."""
    changed_config = _config_changed(current.config, config)
    update = TriggerUpdate(
        name=spec.name if spec.name != current.name else None,
        config=config if changed_config else None,
        status=spec.status if spec.status != current.status else None,
    )
    if update.name is None and update.config is None and update.status is None:
        return None
    return update


def _config_changed(current: object, config: TriggerConfig) -> bool:
    """Whether ``config`` differs from the trigger's current settings.

    A different kind counts as a change, which the service then refuses.
    """
    match current, config:
        case TableTriggerConfigRead(), TableTriggerConfig():
            return (
                current.table_id != config.table_id
                or current.operations != config.operations
                or _filter_data(current) != _filter_data(config)
                or current.filter_error is not None
            )
        case ObjectStorageTriggerConfigRead(), ObjectStorageTriggerConfig():
            return (
                current.source_id != config.source_id
                or current.key_prefix != config.key_prefix
            )
        case _:
            return True


def _filter_data(config: TableTriggerConfig) -> object:
    if config.filter is None:
        return None
    return config.filter.model_dump(mode="json", exclude_none=True)


type _TargetKey = tuple[TriggerTargetType, uuid.UUID]


def _target_of(binding: TriggerBindingRead) -> _TargetKey:
    return (TriggerTargetType(binding.target_type), binding.target_id)


async def _wanted_bindings(
    workspace_service: SyncMappingService,
    commit: WorkspaceSpec,
    spec: TriggerResourceSpec,
) -> dict[_TargetKey, TriggerBindingSpec]:
    """Resolve the file's bindings whose targets are in the commit.

    A trigger's bindings after a pull are exactly these; one whose target is
    not in the commit is skipped. The outcome depends on the commit alone,
    so the preview can state it.
    """
    wanted: dict[_TargetKey, TriggerBindingSpec] = {}
    for binding in spec.bindings:
        if target := await _local_target(workspace_service, commit, binding):
            wanted[target] = binding
    return wanted


async def _disarm_bindings(
    service: TriggersService,
    trigger_id: uuid.UUID,
    current: list[TriggerBindingRead],
    wanted: Mapping[_TargetKey, TriggerBindingSpec],
) -> list[TriggerBindingRead]:
    """Delete the bindings not in ``wanted``, turn off those the file turns
    off, and return the bindings kept, as they now are.

    Deleting needs ``trigger:delete``, as on the route.
    """
    stale = [binding for binding in current if _target_of(binding) not in wanted]
    if stale:
        check_scopes(service.role, "trigger:delete")
    for binding in stale:
        await service.delete_binding(trigger_id, binding.id, commit=False)
    kept: list[TriggerBindingRead] = []
    for binding in current:
        if (spec := wanted.get(_target_of(binding))) is None:
            continue
        if (
            binding.status == TriggerStatus.ONLINE
            and spec.status == TriggerStatus.OFFLINE
        ):
            await service.update_binding(
                trigger_id,
                binding.id,
                TriggerBindingUpdate(status=TriggerStatus.OFFLINE),
                commit=False,
            )
            binding = binding.model_copy(update={"status": TriggerStatus.OFFLINE})
        kept.append(binding)
    return kept


async def _upsert_bindings(
    service: TriggersService,
    trigger_id: uuid.UUID,
    kept: list[TriggerBindingRead],
    wanted: Mapping[_TargetKey, TriggerBindingSpec],
) -> None:
    """Create each wanted binding, or update the one the trigger has."""
    existing_by_target = {_target_of(binding): binding for binding in kept}
    for target, binding in wanted.items():
        target_type, target_id = target
        existing = existing_by_target.get(target)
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
    path: str,
    source_id: str,
    trigger: TriggerResourceSpec,
    binding: TriggerBindingSpec,
) -> PullDiagnostic:
    target_type, target = binding.target_key()
    noun = "workflow" if target_type == "workflow" else "agent"
    details: _SkippedBindingDetails = {
        "code": "trigger_binding_target_not_found",
        "trigger": source_id,
        "target_type": target_type,
        "target": target,
    }
    return PullDiagnostic(
        workflow_path=path,
        workflow_title=trigger.name,
        error_type="dependency",
        message=(
            f"Trigger {trigger.name!r} names {noun} {target!r}, which is not in "
            "this commit. After the pull the trigger does not start it: no "
            "binding is created, and an existing one is removed. Push the "
            "target with the trigger to keep it."
        ),
        details=dict(details),
    )


def _table_in_commit(spec: WorkspaceSpec, name: str) -> bool:
    return any(table.name == name for table in spec.tables.values())


def _target_in_commit(spec: WorkspaceSpec, binding: TriggerBindingSpec) -> bool:
    if binding.workflow is not None:
        return binding.workflow in spec.workflows
    if binding.agent is not None:
        return any(
            preset.slug == binding.agent for preset in spec.agent_presets.values()
        )
    return False


async def _local_target(
    workspace_service: SyncMappingService,
    commit: WorkspaceSpec,
    binding: TriggerBindingSpec,
) -> tuple[TriggerTargetType, uuid.UUID] | None:
    """Resolve a binding's target to what the commit imported, or ``None``."""
    if not _target_in_commit(commit, binding):
        return None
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
    workspace_service: SyncMappingService, name: str
) -> uuid.UUID | None:
    """The workspace's table of this name; table names are unique per workspace."""
    return await workspace_service.session.scalar(
        select(Table.id).where(
            Table.workspace_id == workspace_service.workspace_id, Table.name == name
        )
    )


async def _local_workflow_id(
    workspace_service: SyncMappingService, source_id: str
) -> uuid.UUID | None:
    """The workspace's workflow mapped to ``source_id`` by this pull."""
    mapped = await _WORKFLOWS.local_id_for_source_id(workspace_service, source_id)
    if mapped is None:
        return None
    return await workspace_service.session.scalar(
        select(Workflow.id).where(
            Workflow.workspace_id == workspace_service.workspace_id,
            Workflow.id == mapped,
        )
    )


async def _local_preset_id(
    workspace_service: SyncMappingService, slug: str
) -> uuid.UUID | None:
    """The workspace's live agent preset with this slug."""
    return await workspace_service.session.scalar(
        select(AgentPreset.id).where(
            AgentPreset.workspace_id == workspace_service.workspace_id,
            AgentPreset.slug == slug,
            AgentPreset.deleted_at.is_(None),
        )
    )


async def _table_names(workspace_service: SyncMappingService) -> dict[uuid.UUID, str]:
    rows = await workspace_service.session.execute(
        select(Table.id, Table.name).where(
            Table.workspace_id == workspace_service.workspace_id
        )
    )
    return dict(rows.tuples().all())


async def _preset_slugs(workspace_service: SyncMappingService) -> dict[uuid.UUID, str]:
    rows = await workspace_service.session.execute(
        select(AgentPreset.id, AgentPreset.slug).where(
            AgentPreset.workspace_id == workspace_service.workspace_id,
            AgentPreset.deleted_at.is_(None),
        )
    )
    return dict(rows.tuples().all())


__all__ = ["TriggerAdapter", "TriggerReferenceCheck", "with_workflow_source_ids"]
