"""Simple workspace import/export service for VCS-backed specs."""

from __future__ import annotations

import re
import uuid
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from difflib import unified_diff
from typing import Any, Literal, Self, cast

from pydantic import BaseModel, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.authz.controls import get_missing_scopes, has_any_scope
from tracecat.db.locks import lock_trigger_config
from tracecat.db.models import (
    CaseDropdownDefinition,
    CaseFields,
    CaseTag,
    Form,
    ManagedResource,
    Workflow,
    Workspace,
    WorkspaceSyncResourceMapping,
)
from tracecat.db.session_events import AfterCommitQueue
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import (
    EntitlementRequired,
    RegistryLockInvalidDataError,
    ScopeDeniedError,
    TracecatNotFoundError,
    TracecatSettingsError,
    TracecatValidationError,
)
from tracecat.git.types import GitUrl
from tracecat.git.utils import parse_git_url
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.managed_resources.guard import hold_for_customer_write
from tracecat.managed_resources.include import (
    PACKAGE_INCLUDE_FILENAME,
    render_package_include,
)
from tracecat.managed_resources.source_setting import is_managed_source
from tracecat.registry.repositories.schemas import (
    GitBranchInfo,
    GitCommitInfo,
    GitTagInfo,
)
from tracecat.sync import (
    CatalogMappingRequirement,
    CommitInfo,
    McpIntegrationMappingRequirement,
    PullDiagnostic,
    PullOptions,
    PullResourceDiff,
    PullResult,
    ResourcePullCount,
    SecretStoreMappingRequirement,
    SyncPreviewResource,
    first_diff_per_resource,
)
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import TriggerKind
from tracecat.triggers.handlers import get_handler
from tracecat.triggers.service import managed_sns_settings
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.store.import_service import (
    WorkflowImportError,
    WorkflowImportService,
)
from tracecat.workflow.store.schemas import (
    RemoteWorkflowDefinition,
    validate_short_branch_name,
)
from tracecat.workspace_sync.adapters import (
    AGENT_PRESET_RESOURCE_ADAPTER,
    BUNDLED_RESOURCE_ADAPTERS,
    CASE_CLOSURE_REQUIREMENTS_RESOURCE_ADAPTER,
    CASE_TAG_RESOURCE_ADAPTER,
    CASE_TYPE_RESOURCE_ADAPTER,
    EVENT_SOURCE_RESOURCE_ADAPTER,
    NON_WORKFLOW_RESOURCE_ADAPTERS,
    POST_WORKFLOW_IMPORT_ADAPTERS,
    RESOURCE_ADAPTERS_BY_TYPE,
    RESPONSE_ACTION_RESOURCE_ADAPTER,
    SECRET_METADATA_RESOURCE_ADAPTER,
    TRIGGER_RESOURCE_ADAPTER,
    WORKFLOW_RESOURCE_ADAPTER,
    WORKSPACE_RESOURCE_ADAPTERS,
    ResourceAdapter,
    workspace_spec_from_maps,
)
from tracecat.workspace_sync.adapters.base import (
    ResourceDependencyRefs,
    SyncMappingService,
    WorkspaceSpecField,
)
from tracecat.workspace_sync.adapters.bundled import BundledManifestAdapter
from tracecat.workspace_sync.adapters.event_source import (
    without_unavailable_sources,
)
from tracecat.workspace_sync.adapters.trigger import (
    SYNCED_TRIGGER_KINDS,
    trigger_files_of_kinds,
    with_workflow_source_ids,
)
from tracecat.workspace_sync.enums import SyncResourceType, VcsProvider
from tracecat.workspace_sync.exceptions import (
    PushPathConflictError,
    WorkflowExportValidationError,
)
from tracecat.workspace_sync.export_diagnostics import WorkflowExportDiagnosticsService
from tracecat.workspace_sync.importer import (
    ImportedResource,
    WorkspaceResourceImportService,
)
from tracecat.workspace_sync.layout import (
    ResourcePathIndex,
    normalized_path_roots,
    partial_push_delete_roots,
    path_is_under_roots,
    plan_push_paths,
    plan_resource_paths,
    without_resources,
)
from tracecat.workspace_sync.package import (
    include_reader,
    package_push_projection,
    read_package,
)
from tracecat.workspace_sync.projector import (
    ProjectedResource,
    WorkspaceResourceProjection,
    WorkspaceResourceProjector,
)
from tracecat.workspace_sync.resources import (
    is_primary_resource_path,
    locate_resources,
    merge_base_bundles,
    parse_workspace_spec_files,
    primary_resource_filter,
    serialize_workspace_spec_files,
    validate_workspace_dependencies,
    workflow_references,
)
from tracecat.workspace_sync.schemas import (
    MANIFEST_FILENAME,
    TRIGGER_ROOT,
    AgentPresetResourceSpec,
    AgentPresetSkillBinding,
    AgentPresetSubagentRef,
    CaseClosureRequirementsResourceSpec,
    ResourceRef,
    WorkflowExportDiagnostic,
    WorkflowResourceSpec,
    WorkspaceManifest,
    WorkspaceManifestResources,
    WorkspacePackageRead,
    WorkspaceProjection,
    WorkspaceRemoteSnapshot,
    WorkspaceSpec,
    WorkspaceSyncExportPreview,
    WorkspaceSyncExportPreviewRequest,
    WorkspaceSyncExportRequest,
    WorkspaceSyncExportResult,
    WorkspaceSyncPreviewResource,
    workspace_manifest_from_json,
)
from tracecat.workspace_sync.serialization import canonical_json_text
from tracecat.workspace_sync.transport import (
    VcsSyncTransport,
    VcsTransportFactory,
    VcsTreeSnapshot,
    vcs_transport_for_provider,
)
from tracecat.workspace_sync.types import (
    PathsByType,
    PreparedPullPreview,
    PreparedSnapshot,
    PushBase,
    PushProjection,
    ResourcePathMap,
    SyncCommitConflictError,
    SyncMappingTarget,
    SyncWorkflowImportError,
)
from tracecat.workspace_sync.workflow import (
    workflow_spec_from_orm,
    workflow_spec_to_remote,
    workflow_spec_with_source_workflow_ids,
)
from tracecat.workspaces.service import WorkspaceService

MAX_PULL_RESOURCE_DIFF_LINES = 240
"""Maximum number of unified-diff lines kept per resource in a pull preview."""

# Import errors whose messages are safe to show; ValueError covers input validation.
_USER_FACING_IMPORT_ERRORS = (
    EntitlementRequired,
    RegistryLockInvalidDataError,
    ScopeDeniedError,
    TracecatValidationError,
    ValueError,
)


@dataclass(frozen=True, slots=True)
class ProjectableWorkflowClosure:
    """Workflow closure plus any DSLs read while resolving that closure."""

    workflows: list[Workflow]
    dsl_by_id: dict[uuid.UUID, DSLInput]


class WorkspaceSyncService(SyncMappingService):
    """Direct workspace import/export over a VCS provider."""

    service_name = "workspace_sync"

    def __init__(
        self,
        session: AsyncSession,
        role: Role | None = None,
        *,
        provider: VcsProvider = VcsProvider.GITHUB,
        transport_factory: VcsTransportFactory | None = None,
        mapping_namespace: str | None = None,
    ) -> None:
        """Initialize the service for ``provider``.

        ``provider`` selects the VCS the operation reads from and writes to, and
        namespaces this workspace's sync mappings. ``transport_factory`` overrides
        :func:`vcs_transport_for_provider`, which lets tests substitute an
        in-memory transport.
        """
        super().__init__(
            session=session,
            role=role,
            mapping_provider=provider,
            mapping_namespace=mapping_namespace,
        )
        self._transport_factory = transport_factory

    @classmethod
    async def for_workspace(
        cls,
        session: AsyncSession,
        role: Role,
        *,
        transport_factory: VcsTransportFactory | None = None,
    ) -> Self:
        """Construct the service using the provider configured in workspace settings.

        The VCS provider is workspace state (``git_provider``), not a request
        input: it selects which organization VCS connection this workspace syncs
        through and must agree with the ``git_repo_url`` resolved from the same
        settings. Resolving it here keeps a single server-side source of truth
        rather than trusting a client-supplied value.
        """
        workspace_id = role.workspace_id
        if workspace_id is None:
            raise TracecatNotFoundError("Workspace not found")
        workspace = await WorkspaceService(session=session, role=role).get_workspace(
            workspace_id
        )
        if workspace is None:
            raise TracecatNotFoundError("Workspace not found")
        settings = workspace.settings
        raw_provider = settings.get("git_provider") if settings else None
        try:
            provider = VcsProvider(raw_provider) if raw_provider else VcsProvider.GITHUB
        except ValueError as e:
            raise TracecatSettingsError(
                f"Unsupported Git provider configured for this workspace: {raw_provider}"
            ) from e
        return cls(
            session,
            role,
            provider=provider,
            transport_factory=transport_factory,
        )

    async def export_workspace(
        self,
        params: WorkspaceSyncExportRequest,
    ) -> WorkspaceSyncExportResult:
        """Export selected or all syncable resources to a branch and optional PR."""
        self._require_push_scope()
        self._validate_export_params(params)
        url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        # Only a partial push looks at the resource files already on the
        # branch. A full or package push deletes every one it does not write.
        # An empty selection exports everything, as ``project_push`` does.
        partial = bool(params.resources) and not await self.is_package_source()
        base = await self._read_push_base(
            transport,
            url=url,
            branch=params.branch,
            base_branch=params.pr_base_branch,
            resource_filter=is_primary_resource_path if partial else _trigger_files,
        )
        push = await self.project_push(
            resources=params.resources,
            include_schedules=params.include_schedules,
            package_include=params.package_include,
            remote_include=include_reader(
                base.tree.files.get(PACKAGE_INCLUDE_FILENAME) if base else None
            ),
            create_missing_mappings=True,
            base=base.tree if base else None,
        )
        projection = push.projection
        delete_missing_paths_under = push.delete_roots
        self.logger.info(
            "Projected workspace sync export",
            operation="export",
            package_export=push.package_include is not None,
            projected_file_count=len(projection.files),
            projected_resource_counts=projection.spec.resource_count_map(),
        )
        commit = await _write_push(
            transport,
            url=url,
            params=params,
            files=projection.files,
            base=base,
            delete_roots=delete_missing_paths_under,
        )
        await self.session.commit()
        return WorkspaceSyncExportResult(
            commit=commit,
            files=sorted(projection.files),
        )

    async def project_export_preview(
        self,
        *,
        resource_ids: dict[SyncResourceType, set[uuid.UUID]] | None,
        include_schedules: bool,
    ) -> WorkspaceProjection:
        """Project and authorize an export without creating sync mappings."""
        self._require_push_scope()
        projection = await self.project_workspace(
            resource_ids=resource_ids,
            include_schedules=include_schedules,
            create_missing_mappings=False,
            validate_export=True,
            owns_repository=resource_ids is None,
        )
        self._require_projected_export_scopes(projection.spec)
        self._validate_projected_workspace_dependencies(projection.spec)
        return projection

    async def is_package_source(self) -> bool:
        """Return whether this workspace is the managed resources source.

        Raises:
            TracecatValidationError: It is the source, but its Git binding
                changed since a platform admin pinned it.
        """
        if self.workspace_id is None:
            return False
        return await is_managed_source(self.session, self.workspace_id)

    async def project_push(
        self,
        *,
        resources: list[ResourceRef] | None,
        include_schedules: bool,
        package_include: list[str] | None,
        remote_include: Callable[[], Awaitable[str | None]],
        create_missing_mappings: bool,
        base: VcsTreeSnapshot | None = None,
    ) -> PushProjection:
        """Project what a push writes and which stale paths it may delete.

        Ordinary workspaces export ``resources`` (or everything). The managed
        resources source workspace always exports in package mode: the
        include file selects the resources, and every other resource file is
        deleted. ``package_include`` replaces the include file;
        ``remote_include`` reads the one already in the repository and is
        only awaited when ``package_include`` is ``None``. ``base`` is the
        tree the push writes onto; when given, the push also deletes the old
        files of resources that moved and refuses to overwrite another one.

        Raises:
            TracecatValidationError: ``package_include`` was sent for a
                workspace that is not the package source, or the include
                file is invalid.
        """
        self._require_push_scope()
        if not await self.is_package_source():
            if package_include is not None:
                raise TracecatValidationError(
                    "Package include patterns are only accepted for the managed "
                    "resources source workspace"
                )
            resource_ids = await self._local_ids_from_resource_refs(resources)
            full_workspace_export = resource_ids is None
            projection = await self.project_workspace(
                resource_ids=resource_ids,
                include_schedules=include_schedules,
                create_missing_mappings=create_missing_mappings,
                validate_export=True,
                owns_repository=full_workspace_export,
            )
            self._require_projected_export_scopes(projection.spec)
            self._validate_projected_workspace_dependencies(projection.spec)
            projection = await self._without_managed(projection)
            delete_roots = await self._export_delete_roots(
                projection,
                full_workspace_export=full_workspace_export,
                resource_ids=resource_ids,
                base=base,
            )
            return PushProjection(
                projection=_with_base_bundles(projection, base, delete_roots),
                local_projection=projection,
                delete_roots=delete_roots,
            )

        include_text = (
            render_package_include(package_include)
            if package_include is not None
            else (await remote_include() or "")
        )
        package = await package_push_projection(
            self,
            include_text=include_text,
            create_missing_mappings=create_missing_mappings,
        )
        self._require_projected_export_scopes(package.projection.spec)
        self._validate_projected_workspace_dependencies(package.projection.spec)
        self._enforce_required_scopes(
            sorted(
                _export_read_scopes_for_projection(
                    package.projection, package.delete_roots
                )
            )
        )
        return PushProjection(
            projection=package.projection,
            local_projection=package.projection,
            delete_roots=package.delete_roots,
            package_include=package.include_text,
        )

    async def read_package(self, *, ref: str | None) -> WorkspacePackageRead:
        """Return the package selection and every resource's package status.

        Reads the include file at ``ref``, or at the repository's default
        branch. A workspace that is not the package source gets
        ``is_source=False`` and nothing else.
        """
        self._require_sync_operation_scope()
        if not await self.is_package_source():
            return WorkspacePackageRead(is_source=False)
        url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        ref = ref or url.ref or await self._default_branch(transport, url=url)
        include_text = await self._branch_include(transport, url=url, ref=ref)
        return await read_package(self, include_text=include_text or "", ref=ref)

    async def _default_branch_include(self) -> str | None:
        """Read the package include file on the binding's or default branch."""
        url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        ref = url.ref or await self._default_branch(transport, url=url)
        return await self._branch_include(transport, url=url, ref=ref)

    async def _branch_include(
        self, transport: VcsSyncTransport, *, url: GitUrl, ref: str | None
    ) -> str | None:
        if not ref or not await transport.branch_exists(url=url, branch=ref):
            return None
        tree = await transport.read_files(url=url, ref=ref, ref_kind="branch")
        return tree.files.get(PACKAGE_INCLUDE_FILENAME)

    async def _default_branch(
        self, transport: VcsSyncTransport, *, url: GitUrl
    ) -> str | None:
        branches = await transport.list_branches(url=url, limit=10000)
        return next((branch.name for branch in branches if branch.is_default), None)

    async def _managed_ids_by_type(self) -> dict[SyncResourceType, set[uuid.UUID]]:
        """Return this workspace's managed local ids, grouped by resource type."""
        rows = (
            await self.session.execute(
                select(ManagedResource.resource_type, ManagedResource.local_id).where(
                    ManagedResource.workspace_id == self.workspace_id,
                    # Registry repositories a package installed are recorded
                    # here too, but they are not workspace sync resources.
                    ManagedResource.resource_type.in_(
                        [resource_type.value for resource_type in SyncResourceType]
                    ),
                )
            )
        ).tuples()
        managed: dict[SyncResourceType, set[uuid.UUID]] = {}
        for resource_type, local_id in rows:
            managed.setdefault(SyncResourceType(resource_type), set()).add(local_id)
        return managed

    async def _without_managed(
        self, projection: WorkspaceProjection
    ) -> WorkspaceProjection:
        """Drop managed resources from a customer push.

        Runs after export validation, so customer resources that reference a
        managed one still export with the reference as written. The
        customer's repository just never holds the managed definition.
        """
        if self.is_managed_writer:
            return projection
        managed = await self._managed_ids_by_type()
        if not managed:
            return projection
        dropped: set[tuple[SyncResourceType, str]] = set()
        for target in projection.mapping_targets:
            resource_type = SyncResourceType(target.resource_type)
            if target.local_id in managed.get(resource_type, ()):
                dropped.add((resource_type, target.source_id))
        if not dropped:
            return projection
        # Projection created customer mappings for these before they were
        # dropped. Remove them, so the customer's sync never treats a managed
        # resource as one it pushed.
        for resource_type, local_ids in managed.items():
            await self.session.execute(
                delete(WorkspaceSyncResourceMapping).where(
                    WorkspaceSyncResourceMapping.workspace_id == self.workspace_id,
                    WorkspaceSyncResourceMapping.provider
                    == self._mapping_provider_value,
                    WorkspaceSyncResourceMapping.resource_type == resource_type.value,
                    WorkspaceSyncResourceMapping.local_id.in_(local_ids),
                )
            )
        kept = without_resources(
            {
                adapter.resource_type: adapter.specs(projection.spec)
                for adapter in WORKSPACE_RESOURCE_ADAPTERS
            },
            dropped,
        )
        spec = workspace_spec_from_maps(
            {
                adapter.spec_attr: kept[adapter.resource_type]
                for adapter in WORKSPACE_RESOURCE_ADAPTERS
            }
        )
        paths = without_resources(projection.paths, dropped)
        return projection.model_copy(
            update={
                "spec": spec,
                "files": self._files_from_spec(
                    manifest=projection.manifest, spec=spec, paths=paths
                ),
                "paths": paths,
                "mapping_targets": [
                    target
                    for target in projection.mapping_targets
                    if (SyncResourceType(target.resource_type), target.source_id)
                    not in dropped
                ],
            }
        )

    async def _skip_managed_incoming(
        self, snapshot: WorkspaceRemoteSnapshot
    ) -> tuple[WorkspaceRemoteSnapshot, list[str]]:
        """Drop incoming resources that would change a managed resource.

        A repository resource is skipped when its sync mapping points at a
        managed resource, or when it would be adopted onto one by natural
        key: workflow alias, or the adapter's import identity such as a
        preset slug or an ``(environment, name)`` pair. The managed resource
        is left unchanged.

        Returns:
            The filtered snapshot and the repository paths that were skipped.
        """
        # A managed writer owns every managed row in its workspace: rollouts
        # and the content pack never share one (spec 13a).
        if self.is_managed_writer:
            return snapshot, []
        # Held until the caller's transaction ends, so no rollout can claim a
        # resource between this check and the import that follows it.
        await hold_for_customer_write(self.session, self.workspace_id)
        managed = await self._managed_ids_by_type()
        if not managed:
            return snapshot, []
        current = await self.project_workspace(
            resource_ids=managed, create_missing_mappings=False
        )
        managed_keys = {
            (target.resource_type, target.source_id)
            for target in current.mapping_targets
            if target.local_id
            in managed.get(SyncResourceType(target.resource_type), ())
        }
        identities: dict[SyncResourceType, set[tuple[str, ...]]] = {}
        for adapter in WORKSPACE_RESOURCE_ADAPTERS:
            for source_id, resource_spec in adapter.specs(current.spec).items():
                if (adapter.resource_type.value, source_id) not in managed_keys:
                    continue
                if identity := _natural_identity(adapter, resource_spec):
                    identities.setdefault(adapter.resource_type, set()).add(identity)

        adopted_by_source_id = await self._managed_source_id_keys(managed)
        incoming_paths = _snapshot_paths(snapshot)
        # A set: bundled resources share one path.
        skipped: set[str] = set()
        kept: dict[str, dict[str, BaseModel]] = {}
        for adapter in WORKSPACE_RESOURCE_ADAPTERS:
            incoming = adapter.specs(snapshot.spec)
            mapped = await self._mapped_local_ids(adapter.resource_type, incoming)
            kept[adapter.spec_attr] = {}
            for source_id, resource_spec in incoming.items():
                identity = _natural_identity(adapter, resource_spec)
                if (
                    mapped.get(source_id) in managed.get(adapter.resource_type, ())
                    or (
                        identity is not None
                        and identity in identities.get(adapter.resource_type, ())
                    )
                    or source_id in adopted_by_source_id.get(adapter.resource_type, ())
                ):
                    skipped.add(adapter.path_in(incoming_paths, source_id))
                    continue
                kept[adapter.spec_attr][source_id] = resource_spec
        if not skipped:
            return snapshot, []
        kept_spec = workspace_spec_from_maps(kept)
        return (
            snapshot.model_copy(
                update={
                    "spec": kept_spec,
                    "paths": plan_resource_paths(kept_spec, fixed=snapshot.paths),
                }
            ),
            sorted(skipped),
        )

    async def _skip_unavailable_sources(
        self, snapshot: WorkspaceRemoteSnapshot
    ) -> tuple[WorkspaceRemoteSnapshot, list[PullDiagnostic]]:
        """Drop incoming event sources and object storage triggers this
        workspace can't create, and list each one.

        Without the ``object_triggers`` entitlement that is all of them; with
        it, managed sources this deployment can't provision and the triggers
        that read them. The pull goes ahead without them.
        """
        spec = snapshot.spec
        if not spec.event_sources and not any(
            trigger.kind == TriggerKind.OBJECT_STORAGE
            for trigger in spec.triggers.values()
        ):
            return snapshot, []
        kept, skipped = without_unavailable_sources(
            spec,
            _snapshot_paths(snapshot),
            entitled=await self.has_entitlement(Entitlement.OBJECT_TRIGGERS),
            managed_sns=managed_sns_settings(),
        )
        if not skipped:
            return snapshot, []
        return (
            snapshot.model_copy(
                update={
                    "spec": kept,
                    "paths": plan_resource_paths(kept, fixed=snapshot.paths),
                }
            ),
            skipped,
        )

    async def _managed_source_id_keys(
        self, managed: Mapping[SyncResourceType, set[uuid.UUID]]
    ) -> dict[SyncResourceType, set[str]]:
        """Keys the importer adopts a managed resource by when they equal a source id.

        Dropdowns are adopted by ``ref`` and case fields by schema key, even
        under a different display name.
        """
        keys: dict[SyncResourceType, set[str]] = {}
        if dropdown_ids := managed.get(SyncResourceType.CASE_DROPDOWN):
            keys[SyncResourceType.CASE_DROPDOWN] = set(
                await self.session.scalars(
                    select(CaseDropdownDefinition.ref).where(
                        CaseDropdownDefinition.id.in_(dropdown_ids)
                    )
                )
            )
        if field_ids := managed.get(SyncResourceType.CASE_FIELD):
            fields = await self.session.scalar(
                select(CaseFields).where(CaseFields.workspace_id == self.workspace_id)
            )
            if fields is not None:
                # Same derivation as the case field adapter's local ids.
                keys[SyncResourceType.CASE_FIELD] = {
                    name
                    for name in fields.schema or {}
                    if uuid.uuid5(fields.id, name) in field_ids
                }
        return keys

    async def _mapped_local_ids(
        self, resource_type: SyncResourceType, specs: Mapping[str, BaseModel]
    ) -> dict[str, uuid.UUID]:
        """Resolve incoming source ids to local ids through this namespace's mappings."""
        if not specs:
            return {}
        mappings = await self._mappings_by_source_ids(
            source_ids_by_resource_type={resource_type.value: set(specs)}
        )
        return {
            source_id: mapping.local_id for (_, source_id), mapping in mappings.items()
        }

    async def _read_push_base(
        self,
        transport: VcsSyncTransport,
        *,
        url: GitUrl,
        branch: str,
        base_branch: str | None,
        resource_filter: Callable[[str], bool],
    ) -> PushBase | None:
        """Read the tree a push writes onto: ``branch``, or its base if new.

        ``resource_filter`` picks the resource files whose contents are read;
        the manifest and package include file are always read. Returns
        ``None`` for a repository with no branch to start from.
        """
        ref: str | None = branch
        if not await transport.branch_exists(url=url, branch=branch):
            ref = (
                base_branch or url.ref or await self._default_branch(transport, url=url)
            )
            if not ref:
                return None
        tree = await transport.read_files(
            url=url,
            ref=ref,
            ref_kind="branch",
            resource_filter=resource_filter,
        )
        return PushBase(ref=ref, tree=tree)

    async def empty_projection(self) -> WorkspaceProjection:
        """Return a projection with no resources, only the manifest."""
        manifest = WorkspaceManifest()
        spec = WorkspaceSpec()
        return WorkspaceProjection(
            manifest=manifest,
            spec=spec,
            files=self._files_from_spec(manifest=manifest, spec=spec),
        )

    def files_from_spec(
        self,
        *,
        manifest: WorkspaceManifest,
        spec: WorkspaceSpec,
        paths: PathsByType | None = None,
    ) -> dict[str, str]:
        """Serialize a manifest and spec into repository files."""
        return self._files_from_spec(manifest=manifest, spec=spec, paths=paths)

    async def entitled_resource_roots(
        self, resources: WorkspaceManifestResources
    ) -> tuple[str, ...]:
        """Return the resource roots of every type this organization may sync."""
        roots = resources.model_dump()
        result: list[str] = []
        for adapter in WORKSPACE_RESOURCE_ADAPTERS:
            if not await self._adapter_entitled(adapter):
                continue
            if cleaned := roots[adapter.spec_attr].strip("/"):
                result.append(cleaned)
        return tuple(result)

    async def preview_export_workspace(
        self,
        params: WorkspaceSyncExportPreviewRequest,
    ) -> WorkspaceSyncExportPreview:
        """Project what an export would push without writing to Git.

        Resolves the same resource selection as ``export_workspace`` and runs
        the projection read-only (``create_missing_mappings=False``) so the
        preview never mutates sync mappings. The returned counts include any
        resources pulled in transitively by the dependency closure.
        """
        self._require_push_scope()
        remote_tree: VcsTreeSnapshot | None = None
        if params.compare_ref:
            url = await self._workspace_git_url()
            transport = self._transport_for_provider()
            remote_tree = await transport.read_files(url=url, ref=params.compare_ref)

        async def remote_include() -> str | None:
            if remote_tree is not None:
                return remote_tree.files.get(PACKAGE_INCLUDE_FILENAME)
            # No branch to compare with: preview the include file the push
            # would read, the one on the default branch.
            return await self._default_branch_include()

        push = await self.project_push(
            resources=params.resources,
            include_schedules=params.include_schedules,
            package_include=params.package_include,
            remote_include=remote_include,
            create_missing_mappings=False,
            base=remote_tree,
        )
        projection = push.projection
        self.logger.info(
            "Projected workspace sync export",
            operation="preview",
            package_export=push.package_include is not None,
            projected_file_count=len(projection.files),
            projected_resource_counts=projection.spec.resource_count_map(),
        )
        resource_diffs: list[PullResourceDiff] = []
        if remote_tree is not None:
            resource_diffs = self._resource_diffs_for_export(
                projection,
                remote_tree,
                delete_missing_paths_under=push.delete_roots,
            )
        return WorkspaceSyncExportPreview(
            resource_counts=projection.spec.resource_count_map(),
            files=sorted(projection.files),
            resources=_preview_resources_from_spec(
                projection.spec, paths=projection.paths
            ),
            resource_diffs=resource_diffs,
        )

    async def export_workflow(
        self,
        *,
        workflow: Workflow,
        dsl: DSLInput,
        params: WorkspaceSyncExportRequest,
    ) -> WorkspaceSyncExportResult:
        """Export a single workflow to a branch and optional PR.

        Uses the same dependency projection as selected workspace exports so
        referenced workflow and non-workflow resources are included, then records
        the resulting branch on ``workflow.git_sync_branch``.
        """
        self._require_workflow_export_scope()
        self._validate_export_params(params)
        if await self.is_package_source():
            raise TracecatValidationError(
                "This workspace publishes the managed resources package. Push "
                "the package from Git sync instead of a single workflow."
            )
        url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        projection = await self.project_workspace(
            workflow_ids=[WorkflowUUID.new(workflow.id)],
            include_schedules=params.include_schedules,
            create_missing_mappings=True,
            workflow_dsl_overrides={workflow.id: dsl},
            validate_export=True,
        )
        self._validate_projected_workspace_dependencies(projection.spec)
        projection = await self._without_managed(projection)
        # Cleanup only concerns the resource types this push writes, so a
        # publish reads only those types' primary files from the branch.
        base = await self._read_push_base(
            transport,
            url=url,
            branch=params.branch,
            base_branch=params.pr_base_branch,
            resource_filter=primary_resource_filter(projection.spec),
        )
        base_tree = base.tree if base else None
        # Own each workflow folder, so a removed action's script file is
        # deleted.
        delete_roots = [
            *_moved_resource_roots(projection, base_tree),
            *_resource_folders(projection, [WORKFLOW_RESOURCE_ADAPTER]),
        ]
        projection = _with_base_bundles(projection, base_tree, delete_roots)
        commit = await _write_push(
            transport,
            url=url,
            params=params,
            files=projection.files,
            base=base,
            delete_roots=delete_roots,
        )
        workflow.git_sync_branch = commit.ref
        self.session.add(workflow)
        await self.session.commit()
        return WorkspaceSyncExportResult(
            commit=commit,
            files=sorted(projection.files),
        )

    async def pull(
        self,
        *,
        options: PullOptions,
        sync_schedules: bool = False,
    ) -> PullResult:
        """Import a workspace spec from the configured repository.

        Schedules are intentionally opt-in so imports do not mutate or activate
        environment-specific schedule configuration unless an admin asks for it.
        """
        self._require_pull_scope()
        # A pull always targets an explicit commit so the import is reproducible.
        if not options.commit_sha:
            return PullResult(
                success=False,
                commit_sha="",
                workflows_found=0,
                workflows_imported=0,
                diagnostics=[
                    PullDiagnostic(
                        workflow_path="",
                        workflow_title=None,
                        error_type="validation",
                        message="commit_sha is required",
                        details={},
                    )
                ],
                message="commit_sha is required",
            )

        # Read the repository tree at that commit and parse it into a spec.
        url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        remote_tree = await transport.read_files(url=url, ref=options.commit_sha)
        snapshot, diagnostics = await self.parse_files(
            remote_tree.files,
            commit_sha=remote_tree.commit_sha,
            tree_sha=remote_tree.tree_sha,
        )
        resource_counts = self._resource_counts_from_spec(snapshot.spec)
        # Parse/manifest problems abort before we touch the database.
        if diagnostics:
            return PullResult(
                success=False,
                commit_sha=snapshot.commit_sha,
                workflows_found=len(snapshot.spec.workflows),
                workflows_imported=0,
                diagnostics=diagnostics,
                message=f"Failed to validate workspace spec: {len(diagnostics)} issue(s)",
                resource_counts=resource_counts,
                files=sorted(snapshot.files),
                resources=_sync_preview_resources_from_spec(
                    snapshot.spec, paths=snapshot.paths
                ),
            )
        # Check what the pull would write: not the resources it skips, which
        # the preview and the import strip again and list.
        written, _ = await self._skip_managed_incoming(snapshot)
        written, _ = await self._skip_unavailable_sources(written)
        await self._require_spec_entitlements(written.spec)
        self._require_pull_scopes(written.spec, dry_run=options.dry_run)
        # A dry run previews the diff and validates workflows but never writes.
        if options.dry_run:
            prepared = await self.prepare_pull_preview(
                snapshot,
                sync_schedules=sync_schedules,
                requested_catalog_mappings=options.catalog_mappings,
                requested_mcp_integration_mappings=options.mcp_integration_mappings,
                requested_secret_store_mappings=options.secret_store_mappings,
            )
            return prepared.preview
        # Real pull: reconcile the snapshot into the database.
        return await self._import_snapshot(
            snapshot,
            sync_schedules=sync_schedules,
            requested_catalog_mappings=options.catalog_mappings,
            requested_mcp_integration_mappings=options.mcp_integration_mappings,
            requested_secret_store_mappings=options.secret_store_mappings,
        )

    async def prepare_pull_preview(
        self,
        snapshot: WorkspaceRemoteSnapshot,
        *,
        sync_schedules: bool,
        requested_catalog_mappings: Mapping[uuid.UUID, uuid.UUID] | None = None,
        requested_mcp_integration_mappings: Mapping[uuid.UUID, uuid.UUID] | None = None,
        requested_secret_store_mappings: Mapping[str, uuid.UUID | None] | None = None,
        parse_diagnostics: list[PullDiagnostic] | None = None,
    ) -> PreparedPullPreview:
        """Correlate, diff, and validate the same plan for all pull entrypoints."""
        if parse_diagnostics:
            return PreparedPullPreview(
                snapshot=snapshot,
                preview=self._failed_pull_result(
                    snapshot,
                    parse_diagnostics,
                    resource_counts=self._resource_counts_from_spec(snapshot.spec),
                ),
            )
        snapshot, skipped_managed = await self._skip_managed_incoming(snapshot)
        snapshot, skipped_sources = await self._skip_unavailable_sources(snapshot)
        await self._require_spec_entitlements(snapshot.spec)
        self._require_pull_scopes(snapshot.spec, dry_run=True)
        resource_counts = self._resource_counts_from_spec(snapshot.spec)
        prepared = await self._prepare_snapshot_for_import(
            snapshot,
            requested_catalog_mappings=requested_catalog_mappings,
            requested_mcp_integration_mappings=requested_mcp_integration_mappings,
            requested_secret_store_mappings=requested_secret_store_mappings,
        )
        resource_diffs: list[PullResourceDiff] = []
        diagnostics = prepared.diagnostics
        if not diagnostics:
            resource_diffs = await self._resource_diffs_for_pull(
                prepared.snapshot,
                sync_schedules=sync_schedules,
            )
            diagnostics = await self._validate_workflow_import(prepared.snapshot)
        if diagnostics:
            preview = self._failed_pull_result(
                snapshot,
                diagnostics,
                resource_counts=resource_counts,
                resource_diffs=resource_diffs,
                catalog_mapping_requirements=(prepared.catalog_mapping_requirements),
                mcp_integration_mapping_requirements=(
                    prepared.mcp_integration_mapping_requirements
                ),
                secret_store_mapping_requirements=prepared.secret_store_mapping_requirements,
            )
            return PreparedPullPreview(snapshot=prepared.snapshot, preview=preview)
        changed_count = len(first_diff_per_resource(resource_diffs))
        preview = PullResult(
            success=True,
            commit_sha=snapshot.commit_sha,
            workflows_found=len(snapshot.spec.workflows),
            workflows_imported=0,
            diagnostics=[],
            message=(
                f"Dry run completed - {changed_count} resource change(s) detected"
            ),
            resource_counts=resource_counts,
            resource_diffs=resource_diffs,
            files=sorted(snapshot.files),
            resources=_sync_preview_resources_from_spec(
                snapshot.spec, paths=snapshot.paths
            ),
            secret_store_mapping_requirements=prepared.secret_store_mapping_requirements,
            skipped_managed=skipped_managed,
            warnings=[*skipped_sources, *prepared.warnings],
        )
        return PreparedPullPreview(snapshot=prepared.snapshot, preview=preview)

    async def project_workspace(
        self,
        *,
        workflow_ids: Sequence[WorkflowUUID] | None = None,
        resource_ids: dict[SyncResourceType, set[uuid.UUID]] | None = None,
        include_schedules: bool = False,
        create_missing_mappings: bool = True,
        workflow_dsl_overrides: Mapping[uuid.UUID, DSLInput] | None = None,
        validate_export: bool = False,
        skip_unpublished: bool = False,
        owns_repository: bool = False,
        fixed_paths: PathsByType | None = None,
    ) -> WorkspaceProjection:
        """Project the workspace into a manifest, spec, and serialized files.

        Walks the projectable workflow closure (resolving child workflows
        referenced by alias or id), then projects non-workflow resources reached
        from the selected workflow/resource dependency graph. When
        ``create_missing_mappings`` is set, sync mappings are minted for any
        newly projected resource and refreshed with the path this projection
        writes; pass ``False`` for read-only previews. A ``None`` selection
        exports the whole workspace. ``owns_repository`` says whether a push
        of this projection deletes every other resource file, as full and
        package pushes do; otherwise other resources' paths stay reserved.
        Resources in ``fixed_paths`` keep those paths as they are.
        """
        # Normalize the two selection inputs into one per-type map (None = all).
        selection = _selection_from_workflow_ids(
            workflow_ids=workflow_ids,
            resource_ids=resource_ids,
        )
        full_workspace_export = selection is None
        if (
            validate_export
            and selection is not None
            and SyncResourceType.RESPONSE_ACTION in selection
        ):
            # A push of response actions carries the workflows they run. Read
            # paths (pull previews) project the response actions alone.
            referenced = await RESPONSE_ACTION_RESOURCE_ADAPTER.referenced_workflow_ids(
                self, selection[SyncResourceType.RESPONSE_ACTION]
            )
            selected_workflows = selection.get(SyncResourceType.WORKFLOW)
            # An empty workflow selection already means every workflow
            if referenced and selected_workflows is None:
                selection[SyncResourceType.WORKFLOW] = referenced
            elif referenced and selected_workflows:
                selected_workflows.update(referenced)
        if (
            validate_export
            and selection is not None
            and SyncResourceType.TRIGGER in selection
        ):
            # A push of triggers carries the tables, workflows and agent
            # presets they reference, so a pull can resolve them.
            for resource_type, local_ids in (
                await TRIGGER_RESOURCE_ADAPTER.referenced_local_ids(
                    self, selection[SyncResourceType.TRIGGER]
                )
            ).items():
                selected = selection.get(resource_type)
                # An empty selection already means every resource of the type
                if selected is None:
                    selection[resource_type] = local_ids
                elif selected:
                    selected.update(local_ids)
        entitled_non_workflow_types = await self._entitled_non_workflow_types(
            full_workspace_export=full_workspace_export,
            selection=selection,
        )
        if (
            validate_export
            and SyncResourceType.TRIGGER in entitled_non_workflow_types
            and (full_workspace_export or SyncResourceType.TRIGGER in selection)
        ):
            await TRIGGER_RESOURCE_ADAPTER.validate_export(
                self, selection.get(SyncResourceType.TRIGGER) if selection else None
            )
        # Resolve the workflows to project, including child workflows they call.
        workflow_closure = await self._projectable_workflow_closure(
            selection,
            dsl_by_id=workflow_dsl_overrides,
            validate_export=validate_export,
            skip_unpublished=skip_unpublished,
        )
        workflows = workflow_closure.workflows
        dsl_by_id = workflow_closure.dsl_by_id
        specs: dict[str, WorkflowResourceSpec] = {}
        source_workflow_ids: dict[WorkflowUUID, str] = {}

        # ``Workflow`` has no form relationship: load the forms in one query.
        forms_by_workflow_id = {
            form.workflow_id: form
            for form in await self.session.scalars(
                select(Form).where(
                    Form.workspace_id == self.workspace_id,
                    Form.workflow_id.in_([workflow.id for workflow in workflows]),
                )
            )
        }

        # Validate every workflow before projection can create any mappings.
        projection_errors: list[WorkflowExportDiagnostic] = []
        diagnostics_service = WorkflowExportDiagnosticsService(
            self.session, role=self.role
        )
        for workflow in workflows:
            await self.session.refresh(
                workflow,
                ["tags", "folder", "schedules", "webhook", "case_trigger"],
            )
            dsl = dsl_by_id.get(workflow.id)
            if dsl is None:
                try:
                    dsl = await self._get_workflow_dsl(workflow)
                except WorkflowExportValidationError:
                    # An empty draft has no definition to export.
                    if skip_unpublished:
                        continue
                    raise
                dsl_by_id[workflow.id] = dsl
            source_id = await self._source_id_for_workflow(
                workflow=workflow,
                reserved_source_ids=set(specs),
            )
            try:
                specs[source_id] = workflow_spec_from_orm(
                    workflow,
                    dsl=dsl,
                    source_id=source_id,
                    include_schedules=include_schedules,
                    form=forms_by_workflow_id.get(workflow.id),
                )
            except (ValidationError, TracecatValidationError) as exc:
                if skip_unpublished:
                    continue
                failure = diagnostics_service.validation_error(
                    workflow,
                    error=exc,
                )
                projection_errors.extend(failure.diagnostics)
                continue
            source_workflow_ids[WorkflowUUID.new(workflow.id)] = source_id
        if projection_errors:
            raise await diagnostics_service.with_mappings(
                WorkflowExportValidationError(projection_errors),
                provider=self._mapping_provider,
            )
        specs = {
            source_id: workflow_spec_with_source_workflow_ids(
                spec,
                source_workflow_ids=source_workflow_ids,
            )
            for source_id, spec in specs.items()
        }
        specs = await self._workflow_specs_with_case_tag_source_ids(specs)

        # Full exports project every resource. Partial exports walk dependencies
        # lazily so the selection defines roots, not the whole candidate graph.
        non_workflow_projection = await self._project_non_workflow_closure(
            full_workspace_export=full_workspace_export,
            workflow_specs=specs,
            resource_ids=selection,
            entitled_resource_types=entitled_non_workflow_types,
        )
        non_workflow_spec = non_workflow_projection.spec
        if non_workflow_spec.triggers:
            # Triggers name workflows by short id: swap in the source id this
            # export gives each one, else the workflow's existing mapping.
            mapped_workflows = await WORKFLOW_RESOURCE_ADAPTER.source_ids_by_local_id(
                self
            )
            short_to_source = {
                WorkflowUUID.new(local_id).short(): source_id
                for local_id, source_id in mapped_workflows.items()
            } | {
                workflow_id.short(): source_id
                for workflow_id, source_id in source_workflow_ids.items()
            }
            non_workflow_spec = non_workflow_spec.model_copy(
                update={
                    "triggers": with_workflow_source_ids(
                        non_workflow_spec.triggers, short_to_source
                    )
                }
            )
        projected_resources = non_workflow_projection.resources
        # Recombine workflow and non-workflow specs and serialize to files.
        manifest = WorkspaceManifest()
        spec = workspace_spec_from_maps(
            {
                WORKFLOW_RESOURCE_ADAPTER.spec_attr: specs,
                **{
                    adapter.spec_attr: adapter.specs(non_workflow_spec)
                    for adapter in NON_WORKFLOW_RESOURCE_ADAPTERS
                },
            }
        )
        # Name each resource's folder after its current name. See
        # ``plan_push_paths``.
        paths = plan_push_paths(
            spec,
            mapped=await self._mapped_source_paths(),
            owns_repository=owns_repository,
            fixed=fixed_paths,
        )
        if validate_export:
            await self._validate_workflow_export_dependencies(
                spec,
                workflows_by_source_id={
                    source_workflow_ids[WorkflowUUID.new(workflow.id)]: workflow
                    for workflow in workflows
                },
                paths=paths,
            )
            self._validate_projected_workspace_dependencies(spec)
        mapping_targets = [
            *(
                SyncMappingTarget(
                    resource_type=SyncResourceType.WORKFLOW.value,
                    source_id=source_id,
                    source_path=WORKFLOW_RESOURCE_ADAPTER.path_in(paths, source_id),
                    local_id=local_id,
                )
                for local_id, source_id in source_workflow_ids.items()
            ),
            *(
                SyncMappingTarget(
                    resource_type=resource.resource_type.value,
                    source_id=resource.source_id,
                    source_path=paths[resource.resource_type][resource.source_id],
                    local_id=resource.local_id,
                )
                for resource in projected_resources
            ),
        ]
        # Persist only after the projection has passed validation. A push's
        # later base-tree conflict check rolls these back with its transaction.
        # Existing mappings are refreshed too, so each one records the path
        # this push writes and a later push can clean it up after a rename.
        if create_missing_mappings:
            await self._upsert_mappings(mapping_targets)

        return WorkspaceProjection(
            manifest=manifest,
            spec=spec,
            files=self._files_from_spec(manifest=manifest, spec=spec, paths=paths),
            paths=paths,
            mapping_targets=mapping_targets,
        )

    async def _mapped_source_paths(self) -> ResourcePathMap:
        """Return the last known repository path of every mapped resource."""
        rows = await self.session.execute(
            select(
                WorkspaceSyncResourceMapping.resource_type,
                WorkspaceSyncResourceMapping.source_id,
                WorkspaceSyncResourceMapping.source_path,
            ).where(
                WorkspaceSyncResourceMapping.workspace_id == self.workspace_id,
                WorkspaceSyncResourceMapping.provider == self._mapping_provider_value,
                WorkspaceSyncResourceMapping.resource_type.in_(
                    [resource_type.value for resource_type in SyncResourceType]
                ),
                # Drops both NULL and empty paths.
                WorkspaceSyncResourceMapping.source_path != "",
            )
        )
        paths: ResourcePathMap = {}
        for resource_type, source_id, source_path in rows.tuples():
            if source_path:  # Always true after the filter; narrows the type.
                by_id = paths.setdefault(SyncResourceType(resource_type), {})
                by_id[source_id] = source_path
        return paths

    async def _workflow_specs_with_case_tag_source_ids(
        self,
        specs: dict[str, WorkflowResourceSpec],
    ) -> dict[str, WorkflowResourceSpec]:
        """Rewrite workflow case-trigger tag filters to case-tag source ids."""
        tag_refs = {
            tag_ref
            for spec in specs.values()
            if spec.case_trigger is not None
            for tag_ref in spec.case_trigger.tag_filters
        }
        if not tag_refs:
            return specs

        stmt = (
            select(CaseTag)
            .where(
                CaseTag.workspace_id == self.workspace_id,
                CaseTag.ref.in_(tag_refs),
            )
            .order_by(CaseTag.ref.asc(), CaseTag.id.asc())
        )
        tags = list((await self.session.scalars(stmt)).all())
        if not tags:
            return specs

        assigner = await CASE_TAG_RESOURCE_ADAPTER.source_id_assigner(self)
        source_ids_by_ref = {tag.ref: assigner.assign(tag.id, tag.ref) for tag in tags}
        updated: dict[str, WorkflowResourceSpec] = {}
        for source_id, spec in specs.items():
            trigger = spec.case_trigger
            if trigger is None:
                updated[source_id] = spec
                continue
            tag_filters = [
                source_ids_by_ref.get(tag_ref, tag_ref)
                for tag_ref in trigger.tag_filters
            ]
            if tag_filters == trigger.tag_filters:
                updated[source_id] = spec
                continue
            updated[source_id] = spec.model_copy(
                update={
                    "case_trigger": trigger.model_copy(
                        update={"tag_filters": tag_filters}
                    )
                }
            )
        return updated

    async def parse_files(
        self,
        files: dict[str, str],
        *,
        commit_sha: str = "",
        tree_sha: str | None = None,
    ) -> tuple[WorkspaceRemoteSnapshot, list[PullDiagnostic]]:
        """Parse repository files into a remote snapshot and any diagnostics.

        Reads the manifest first; a malformed manifest short-circuits with an
        empty spec and a single parse diagnostic. Otherwise the manifest's roots
        drive :func:`parse_workspace_spec_files`, and its diagnostics are merged
        into the returned list.
        """
        diagnostics: list[PullDiagnostic] = []
        manifest = WorkspaceManifest()
        if manifest_content := files.get(MANIFEST_FILENAME):
            try:
                manifest = workspace_manifest_from_json(manifest_content)
            except Exception as e:
                diagnostics.append(
                    PullDiagnostic(
                        workflow_path=MANIFEST_FILENAME,
                        workflow_title=None,
                        error_type="parse",
                        message=f"Invalid workspace manifest: {str(e)}",
                        details={"error": str(e)},
                    )
                )
                return (
                    WorkspaceRemoteSnapshot(
                        commit_sha=commit_sha,
                        tree_sha=tree_sha,
                        files=files,
                        spec=WorkspaceSpec(),
                    ),
                    diagnostics,
                )
        elif files:
            diagnostics.append(
                PullDiagnostic(
                    workflow_path=MANIFEST_FILENAME,
                    workflow_title=None,
                    error_type="parse",
                    message=(
                        "This Git repository uses an outdated workspace format. "
                        "Run a new Push from an updated Tracecat instance before "
                        "Pulling."
                    ),
                    details={"code": "workspace_format_outdated"},
                )
            )
            return (
                WorkspaceRemoteSnapshot(
                    commit_sha=commit_sha,
                    tree_sha=tree_sha,
                    files=files,
                    spec=WorkspaceSpec(),
                ),
                diagnostics,
            )

        parsed = parse_workspace_spec_files(files, manifest=manifest)
        diagnostics.extend(parsed.diagnostics)
        return (
            WorkspaceRemoteSnapshot(
                commit_sha=commit_sha,
                tree_sha=tree_sha,
                files=files,
                spec=parsed.spec,
                paths=parsed.paths,
            ),
            diagnostics,
        )

    async def list_commits(
        self,
        *,
        branch: str = "main",
        limit: int = 10,
    ) -> list[GitCommitInfo]:
        """List recent commits on ``branch`` for the workspace repository."""
        self._require_sync_operation_scope()
        url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        return await transport.list_commits(url=url, branch=branch, limit=limit)

    async def list_branches(
        self,
        *,
        limit: int = 100,
    ) -> list[GitBranchInfo]:
        """List branches for the workspace repository."""
        self._require_sync_operation_scope()
        url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        return await transport.list_branches(url=url, limit=limit)

    async def list_tags(
        self,
        *,
        limit: int = 100,
        cursor: str | None = None,
        url: GitUrl | None = None,
    ) -> tuple[list[GitTagInfo], str | None]:
        """List one page of tags for the workspace repository, newest first.

        ``url`` overrides the repository read from workspace settings. The
        managed resources source passes its pinned URL so the read cannot follow
        a binding changed after the pin was checked.
        """
        self._require_sync_operation_scope()
        if url is None:
            url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        return await transport.list_tags(url=url, limit=limit, cursor=cursor)

    def transport(self) -> VcsSyncTransport:
        """Return the VCS transport this service reads and writes through."""
        return self._transport_for_provider()

    def _transport_for_provider(self) -> VcsSyncTransport:
        """Build the VCS transport for the workspace provider using the factory."""
        factory = self._transport_factory or vcs_transport_for_provider
        return factory(
            self._mapping_provider,
            session=self.session,
            role=self.role,
        )

    def _require_push_scope(self) -> None:
        """Require the scope that writes workspace resources to Git."""
        self._enforce_required_scopes(["workspace_sync:push"])

    def _require_pull_scope(self) -> None:
        """Require the scope that imports Git contents into the workspace."""
        self._enforce_required_scopes(["workspace_sync:pull"])

    def _require_sync_operation_scope(self) -> None:
        """Require either Git sync direction, for reads shared by push and pull."""
        self._enforce_any_required_scope(["workspace_sync:push", "workspace_sync:pull"])

    def _require_workflow_export_scope(self) -> None:
        """Require grants that can publish one workflow to Git."""
        self._enforce_required_scopes(["workflow:update", "workspace_sync:push"])

    def _validate_export_params(self, params: WorkspaceSyncExportRequest) -> None:
        """Validate the export branch names, raising :class:`TracecatValidationError`."""
        try:
            validate_short_branch_name(params.branch, field_name="branch")
            if params.pr_base_branch is not None:
                validate_short_branch_name(
                    params.pr_base_branch,
                    field_name="pr_base_branch",
                )
        except ValueError as e:
            raise TracecatValidationError(str(e)) from e

    def _enforce_required_scopes(self, required_scopes: list[str]) -> None:
        """Raise :class:`ScopeDeniedError` when the role lacks any required scope."""
        if not required_scopes:
            return

        if self.role is None or self.role.scopes is None:
            raise ScopeDeniedError(
                required_scopes=required_scopes,
                missing_scopes=required_scopes,
            )

        missing = sorted(get_missing_scopes(self.role.scopes, set(required_scopes)))
        if missing:
            raise ScopeDeniedError(
                required_scopes=required_scopes,
                missing_scopes=missing,
            )

    def _enforce_any_required_scope(self, required_scopes: list[str]) -> None:
        """Raise :class:`ScopeDeniedError` unless any required scope is granted."""
        if not required_scopes:
            return

        if self.role is None or self.role.scopes is None:
            raise ScopeDeniedError(
                required_scopes=required_scopes,
                missing_scopes=required_scopes,
            )

        if not has_any_scope(self.role.scopes, set(required_scopes)):
            raise ScopeDeniedError(
                required_scopes=required_scopes,
                missing_scopes=required_scopes,
            )

    def _require_projected_export_scopes(self, spec: WorkspaceSpec) -> None:
        """Enforce the read scopes the projected ``spec`` requires.

        Raises :class:`ScopeDeniedError` when the caller's role is missing any
        scope implied by the resource types present in ``spec``.
        """
        self._enforce_required_scopes(sorted(_export_read_scopes_for_spec(spec)))

    def require_import_scopes(self, spec: WorkspaceSpec) -> None:
        """Enforce the scopes a non-dry-run pull of ``spec`` would need."""
        self._require_pull_scopes(spec, dry_run=False)

    def _require_pull_scopes(self, spec: WorkspaceSpec, *, dry_run: bool) -> None:
        """Enforce scopes required by the resources in a parsed pull spec."""
        self._enforce_required_scopes(
            sorted(_pull_scopes_for_spec(spec, dry_run=dry_run))
        )

    async def _entitled_non_workflow_types(
        self,
        *,
        full_workspace_export: bool,
        selection: dict[SyncResourceType, set[uuid.UUID]] | None,
    ) -> set[SyncResourceType]:
        """Return non-workflow resource types this org may sync."""
        entitled: set[SyncResourceType] = set()
        for adapter in NON_WORKFLOW_RESOURCE_ADAPTERS:
            if await self._adapter_entitled(adapter):
                entitled.add(adapter.resource_type)
                continue
            if (
                not full_workspace_export
                and selection
                and adapter.resource_type in selection
            ):
                self._raise_adapter_entitlement_required(adapter)
        return entitled

    async def _require_spec_entitlements(self, spec: WorkspaceSpec) -> None:
        """Require the entitlements a pull of ``spec`` needs (``pull_entitlements``).

        Event sources and object storage triggers need none here: a pull
        without their entitlement skips them (``_skip_unavailable_sources``).
        """
        for adapter in WORKSPACE_RESOURCE_ADAPTERS:
            for entitlement in sorted(adapter.pull_entitlements(spec)):
                if not await self.has_entitlement(entitlement):
                    raise EntitlementRequired(entitlement.value)

    async def _adapter_entitled(self, adapter: ResourceAdapter) -> bool:
        """Return whether the organization may sync the adapter's type.

        That takes every declared entitlement, or any one of them for an
        adapter with ``entitled_by_any``.
        """
        if not adapter.required_entitlements:
            return True
        entitled = [
            await self.has_entitlement(entitlement)
            for entitlement in sorted(adapter.required_entitlements)
        ]
        return any(entitled) if adapter.entitled_by_any else all(entitled)

    async def _owned_trigger_paths(
        self,
        projection: WorkspaceProjection,
        root: str,
        base: VcsTreeSnapshot | None,
    ) -> tuple[list[str], set[str]]:
        """Return what a push of every trigger owns under the trigger root, and
        the read scopes deleting it needs.

        The whole root when the organization may sync every trigger kind.
        Otherwise only the base files of the kinds it may sync: it can't
        project the others, so a file of another kind, which another
        workspace may have pushed, stays.

        Raises:
            PushPathConflictError: The push would write over a file of a kind
                the organization can't sync.
        """
        kinds = [
            kind
            for kind in SYNCED_TRIGGER_KINDS
            if (entitlement := get_handler(kind).entitlement) is None
            or await self.has_entitlement(entitlement)
        ]
        if len(kinds) == len(SYNCED_TRIGGER_KINDS):
            return [root], set()
        if base is None:
            return [], set()
        others = [kind for kind in SYNCED_TRIGGER_KINDS if kind not in kinds]
        kept = {
            path.casefold() for path in trigger_files_of_kinds(base.files, root, others)
        }
        written = projection.paths.get(SyncResourceType.TRIGGER, {}).values()
        if conflicts := sorted(path for path in written if path.casefold() in kept):
            raise PushPathConflictError(conflicts)
        owned = trigger_files_of_kinds(base.files, root, kinds)
        scopes = {scope for kind in kinds if (scope := get_handler(kind).read_scope)}
        return owned, scopes if owned else set()

    def _raise_adapter_entitlement_required(self, adapter: ResourceAdapter) -> None:
        """Raise the first entitlement required by ``adapter``."""
        entitlement = next(iter(sorted(adapter.required_entitlements)), None)
        if entitlement is None:
            raise TracecatValidationError(
                f"Resource type {adapter.resource_type.value!r} is not syncable"
            )
        raise EntitlementRequired(entitlement.value)

    async def _export_delete_roots(
        self,
        projection: WorkspaceProjection,
        *,
        full_workspace_export: bool,
        resource_ids: dict[SyncResourceType, set[uuid.UUID]] | None,
        base: VcsTreeSnapshot | None,
    ) -> tuple[str, ...]:
        """Return remote path roots safe for stale-file deletion during export.

        A full export owns every resource root. A partial export owns only the
        folders of the resources it writes, plus the old locations in
        ``base`` of those resources that moved: a rename, or the switch from
        id-named folders.

        Raises:
            PushPathConflictError: A partial export would overwrite a file that
                holds a different resource in ``base``.
        """
        if full_workspace_export:
            roots: list[str] = []
            scopes: set[str] = set()
            for adapter in WORKSPACE_RESOURCE_ADAPTERS:
                if not await self._adapter_entitled(adapter):
                    continue
                root = str(getattr(projection.manifest.resources, adapter.spec_attr))
                if not (cleaned := root.strip("/")):
                    continue
                if adapter is TRIGGER_RESOURCE_ADAPTER:
                    owned, owned_scopes = await self._owned_trigger_paths(
                        projection, cleaned, base
                    )
                    roots.extend(owned)
                    scopes.update(owned_scopes)
                else:
                    roots.append(cleaned)
            scopes.update(_export_read_scopes_for_projection(projection, roots))
            self._enforce_required_scopes(sorted(scopes))
            return tuple(roots)

        roots = []
        scopes = set()
        for resource_type, local_ids in (resource_ids or {}).items():
            if local_ids:
                continue
            adapter = RESOURCE_ADAPTERS_BY_TYPE[resource_type]
            if resource_type == SyncResourceType.SKILL:
                continue
            root = str(getattr(projection.manifest.resources, adapter.spec_attr))
            if not (cleaned := root.strip("/")):
                continue
            if adapter is TRIGGER_RESOURCE_ADAPTER:
                owned, owned_scopes = await self._owned_trigger_paths(
                    projection, cleaned, base
                )
                roots.extend(owned)
                scopes.update(owned_scopes)
            else:
                roots.append(cleaned)

        roots.extend(_resource_folders(projection, WORKSPACE_RESOURCE_ADAPTERS))
        roots.extend(_moved_resource_roots(projection, base))
        scopes.update(_export_read_scopes_for_projection(projection, roots))
        self._enforce_required_scopes(sorted(scopes))
        return tuple(sorted(set(roots)))

    async def _validate_workflow_export_dependencies(
        self,
        spec: WorkspaceSpec,
        *,
        workflows_by_source_id: Mapping[str, Workflow],
        paths: PathsByType,
    ) -> None:
        """Name workflow dependency failures before any mapping or Git writes."""
        failures: list[WorkflowExportDiagnostic] = []
        diagnostics_service = WorkflowExportDiagnosticsService(
            self.session, role=self.role
        )
        source_ids_by_path = {
            WORKFLOW_RESOURCE_ADAPTER.path_in(paths, source_id): source_id
            for source_id in workflows_by_source_id
        }
        for diagnostic in validate_workspace_dependencies(spec, paths=paths):
            details = diagnostic.details or {}
            source_ids: set[str] = set()
            if isinstance(source_id := details.get("workflow_source_id"), str):
                source_ids.add(source_id)
            duplicate_ids = details.get("workflow_source_ids")
            if isinstance(duplicate_ids, list):
                source_ids.update(
                    source_id
                    for source_id in duplicate_ids
                    if isinstance(source_id, str)
                )
            if source_id := source_ids_by_path.get(diagnostic.workflow_path):
                source_ids.add(source_id)
            for source_id in sorted(source_ids):
                if (workflow := workflows_by_source_id.get(source_id)) is None:
                    continue
                message = (
                    "Use a unique workflow alias before pushing."
                    if isinstance(duplicate_ids, list)
                    else "Check this workflow's child workflow and agent preset references before pushing."
                )
                failures.append(
                    diagnostics_service.diagnostic(
                        workflow,
                        code="invalid_definition",
                        stage="dependency",
                        message=message,
                    )
                )
        if failures:
            raise await diagnostics_service.with_mappings(
                WorkflowExportValidationError(failures),
                provider=self._mapping_provider,
            )

    def _validate_projected_workspace_dependencies(self, spec: WorkspaceSpec) -> None:
        """Reject exported specs whose dependency graph cannot round-trip."""
        diagnostics = validate_workspace_dependencies(spec)
        if not diagnostics:
            return

        messages = "; ".join(diagnostic.message for diagnostic in diagnostics)
        raise TracecatValidationError(
            "Workspace sync export contains unsupported dependencies: " + messages
        )

    async def _remote_workflows(
        self, snapshot: WorkspaceRemoteSnapshot
    ) -> tuple[list[RemoteWorkflowDefinition], dict[str, WorkflowUUID]]:
        """Resolve each workflow source id to a local id and build remote defs.

        Maps every remote source id to a local workflow UUID up front so
        child-workflow references can be rewritten to local ids in one pass.
        Returns the remote definitions and the source-id -> local-id map.
        """
        local_ids: dict[str, WorkflowUUID] = {}
        for source_id, workflow_spec in sorted(snapshot.spec.workflows.items()):
            local_ids[source_id] = await self._resolve_local_workflow_id(
                source_id,
                alias=workflow_spec.alias,
            )
        remote_workflows = [
            workflow_spec_to_remote(
                workflow_spec,
                local_workflow_id=local_ids[source_id],
                local_workflow_ids=local_ids,
            )
            for source_id, workflow_spec in sorted(snapshot.spec.workflows.items())
        ]
        return remote_workflows, local_ids

    async def _prepare_snapshot_for_import(
        self,
        snapshot: WorkspaceRemoteSnapshot,
        *,
        requested_catalog_mappings: Mapping[uuid.UUID, uuid.UUID] | None = None,
        requested_mcp_integration_mappings: Mapping[uuid.UUID, uuid.UUID] | None = None,
        requested_secret_store_mappings: Mapping[str, uuid.UUID | None] | None = None,
    ) -> PreparedSnapshot:
        """Resolve deployment-local references before validating or importing."""
        paths = _snapshot_paths(snapshot)
        correlated = await AGENT_PRESET_RESOURCE_ADAPTER.correlate_catalog_ids(
            self,
            snapshot.spec.agent_presets,
            snapshot.spec.workflows,
            paths=paths,
            requested_catalog_mappings=requested_catalog_mappings,
        )
        correlated_mcp = (
            await AGENT_PRESET_RESOURCE_ADAPTER.correlate_mcp_integration_refs(
                self,
                correlated.presets,
                correlated.workflows,
                paths=paths,
                requested_mcp_integration_mappings=requested_mcp_integration_mappings,
            )
        )
        correlated_stores = (
            await SECRET_METADATA_RESOURCE_ADAPTER.correlate_store_names(
                self,
                snapshot.spec.secret_metadata,
                paths=paths,
                requested_store_mappings=requested_secret_store_mappings,
            )
        )
        response_action_diagnostics = (
            await RESPONSE_ACTION_RESOURCE_ADAPTER.workflow_reference_diagnostics(
                self, snapshot.spec, paths=paths
            )
        )
        case_type_diagnostics = await CASE_TYPE_RESOURCE_ADAPTER.reference_diagnostics(
            self, snapshot.spec, paths=paths
        )
        trigger_references = TRIGGER_RESOURCE_ADAPTER.reference_check(
            snapshot.spec, paths=paths
        )
        event_sources = await EVENT_SOURCE_RESOURCE_ADAPTER.check(
            self, snapshot.spec, paths=paths
        )
        correlated_spec = snapshot.spec.model_copy(
            update={
                "agent_presets": correlated_mcp.presets,
                "workflows": correlated_mcp.workflows,
                "secret_metadata": correlated_stores.secret_metadata,
            }
        )
        return PreparedSnapshot(
            snapshot=snapshot.model_copy(update={"spec": correlated_spec}),
            diagnostics=[
                *correlated.diagnostics,
                *correlated_mcp.diagnostics,
                *correlated_stores.diagnostics,
                *response_action_diagnostics,
                *await RESPONSE_ACTION_RESOURCE_ADAPTER.ref_diagnostics(
                    self, snapshot.spec, paths=paths
                ),
                *case_type_diagnostics,
                *trigger_references.errors,
                *event_sources.errors,
            ],
            catalog_mapping_requirements=correlated.requirements,
            mcp_integration_mapping_requirements=correlated_mcp.requirements,
            secret_store_mapping_requirements=correlated_stores.requirements,
            warnings=[*event_sources.warnings, *trigger_references.warnings],
        )

    async def _import_snapshot(
        self,
        snapshot: WorkspaceRemoteSnapshot,
        *,
        sync_schedules: bool,
        requested_catalog_mappings: Mapping[uuid.UUID, uuid.UUID] | None = None,
        requested_mcp_integration_mappings: Mapping[uuid.UUID, uuid.UUID] | None = None,
        requested_secret_store_mappings: Mapping[str, uuid.UUID | None] | None = None,
        changed_resources: set[tuple[str, str]] | None = None,
        commit: bool = True,
    ) -> PullResult:
        """Reconcile a validated snapshot into the database within one transaction.

        Correlates deployment-local references and validates workflows before
        importing non-workflow resources and workflows inside a nested transaction.
        Any write failure rolls the transaction back and surfaces a transaction
        diagnostic. The returned :class:`PullResult` reports found and imported
        counts per resource type.
        """
        snapshot, skipped_managed = await self._skip_managed_incoming(snapshot)
        snapshot, skipped_sources = await self._skip_unavailable_sources(snapshot)
        prepared = await self._prepare_snapshot_for_import(
            snapshot,
            requested_catalog_mappings=requested_catalog_mappings,
            requested_mcp_integration_mappings=requested_mcp_integration_mappings,
            requested_secret_store_mappings=requested_secret_store_mappings,
        )
        snapshot, resource_diagnostics = prepared.snapshot, prepared.diagnostics
        if resource_diagnostics:
            return self._failed_pull_result(
                snapshot,
                resource_diagnostics,
                resource_counts=self._resource_counts_from_spec(snapshot.spec),
                catalog_mapping_requirements=prepared.catalog_mapping_requirements,
                mcp_integration_mapping_requirements=(
                    prepared.mcp_integration_mapping_requirements
                ),
                secret_store_mapping_requirements=(
                    prepared.secret_store_mapping_requirements
                ),
            )

        try:
            result = await self.import_prepared_snapshot(
                snapshot,
                sync_schedules=sync_schedules,
                changed_resources=changed_resources,
                commit=commit,
            )
            return replace(
                result,
                skipped_managed=skipped_managed,
                warnings=[*skipped_sources, *prepared.warnings],
            )
        except Exception as e:
            await self.session.rollback()
            # The synchronous API reports diagnostics; durable callers retain
            # exception types so Temporal can classify activity retries.
            if isinstance(e, SyncWorkflowImportError):
                diagnostic = e.diagnostic
                message = str(e)
            else:
                diagnostic = PullDiagnostic(
                    workflow_path="",
                    workflow_title=None,
                    error_type="transaction",
                    message="Workspace import transaction failed"
                    + (f": {e}" if isinstance(e, _USER_FACING_IMPORT_ERRORS) else ""),
                    details={},
                )
                message = "Workspace import transaction failed"
            self.logger.opt(exception=e).error(
                "Workspace import transaction failed",
                workspace_id=str(self.workspace_id),
                commit_sha=snapshot.commit_sha,
                workflow_path=diagnostic.workflow_path,
            )
            return PullResult(
                success=False,
                commit_sha=snapshot.commit_sha,
                workflows_found=len(snapshot.spec.workflows),
                workflows_imported=0,
                diagnostics=[diagnostic],
                message=message,
                resource_counts=self._resource_counts_from_spec(snapshot.spec),
            )

    async def import_prepared_snapshot(
        self,
        snapshot: WorkspaceRemoteSnapshot,
        *,
        sync_schedules: bool,
        changed_resources: set[tuple[str, str]] | None = None,
        mapping_targets: Sequence[SyncMappingTarget] | None = None,
        commit: bool = False,
    ) -> PullResult:
        """Apply a correlated snapshot using the canonical import transaction.

        Durable callers retain the transaction to commit their receipt alongside
        resource writes; synchronous callers may request an immediate commit.
        """
        remote_workflows, local_ids = await self._remote_workflows(snapshot)
        # Where the pull read each resource, so a later push can clean it up.
        paths = _snapshot_paths(snapshot)

        # Validate before writing anything; bail out on the first set of errors.
        workflow_importer = WorkflowImportService(
            session=self.session,
            role=self.role,
        )
        workflow_diagnostics = await workflow_importer.validate_workflows(
            remote_workflows, normalize_existing=False
        )
        if workflow_diagnostics:
            return PullResult(
                success=False,
                commit_sha=snapshot.commit_sha,
                workflows_found=len(remote_workflows),
                workflows_imported=0,
                diagnostics=workflow_diagnostics,
                message=(
                    f"Import failed: {len(workflow_diagnostics)} validation "
                    "error(s) found"
                ),
                resource_counts=self._resource_counts_from_spec(snapshot.spec),
            )

        import_spec = snapshot.spec
        workflows_to_import = remote_workflows
        unchanged_mappings: list[SyncMappingTarget] = []
        if changed_resources is not None:
            unchanged_resources = {
                (adapter.resource_type.value, source_id)
                for adapter in NON_WORKFLOW_RESOURCE_ADAPTERS
                for source_id in adapter.specs(snapshot.spec)
            } - changed_resources
            if unchanged_resources:
                # A first pull must adopt exact matches too, so subsequent
                # renames keep their Git identity without re-import side effects.
                # Durable confirmation supplies its live fingerprint projection,
                # avoiding a second scan and repeated skill blob downloads.
                if mapping_targets is None:
                    projection = await self.project_workspace(
                        resource_ids={
                            SyncResourceType(resource_type): set()
                            for resource_type, _ in unchanged_resources
                        },
                        create_missing_mappings=False,
                    )
                    mapping_targets = projection.mapping_targets
                # Record where the pull read each resource, like imports do.
                unchanged_mappings = [
                    replace(
                        target,
                        source_path=paths[SyncResourceType(target.resource_type)][
                            target.source_id
                        ],
                    )
                    for target in mapping_targets
                    if (target.resource_type, target.source_id) in unchanged_resources
                ]
            changed_workflow_ids = {
                local_ids[source_id].short()
                for resource_type, source_id in changed_resources
                if resource_type == SyncResourceType.WORKFLOW.value
                and source_id in local_ids
            }
            workflows_to_import = [
                remote
                for remote in remote_workflows
                if remote.id in changed_workflow_ids
            ]
            import_spec = workspace_spec_from_maps(
                {
                    WORKFLOW_RESOURCE_ADAPTER.spec_attr: snapshot.spec.workflows,
                    **{
                        adapter.spec_attr: {
                            source_id: spec
                            for source_id, spec in adapter.specs(snapshot.spec).items()
                            if (adapter.resource_type.value, source_id)
                            in changed_resources
                            or (
                                adapter.resource_type
                                == SyncResourceType.CASE_CLOSURE_REQUIREMENTS
                                and any(
                                    kind
                                    in (
                                        SyncResourceType.CASE_FIELD.value,
                                        SyncResourceType.CASE_DROPDOWN.value,
                                    )
                                    for kind, _ in changed_resources
                                )
                            )
                        }
                        for adapter in NON_WORKFLOW_RESOURCE_ADAPTERS
                    },
                }
            )
        has_non_workflow_resources = self._has_non_workflow_resources(import_spec)
        if (
            not remote_workflows
            and not has_non_workflow_resources
            and not unchanged_mappings
        ):
            return PullResult(
                success=True,
                commit_sha=snapshot.commit_sha,
                workflows_found=0,
                workflows_imported=0,
                diagnostics=[],
                message="No workflows found to import",
                resource_counts=self._resource_counts_from_spec(snapshot.spec),
            )

        # Reconcile everything inside one nested transaction: non-workflow
        # resources first (workflows may reference them), then workflows, then
        # refresh the sync mappings. Any failure rolls the whole batch back.
        imported_resources: list[ImportedResource] = []
        queue = AfterCommitQueue.of(self.session)
        try:
            with queue.checkpointed():
                with queue.deferred():
                    async with self.session.begin_nested():
                        if (
                            sync_schedules
                            or import_spec.triggers
                            or import_spec.event_sources
                        ) and self.workspace_id is not None:
                            # Before any resource row lock (presets, workflows):
                            # trigger and event source writes take it first
                            # too, so they serialize with a sync that replaces
                            # schedules or writes them instead of deadlocking.
                            await lock_trigger_config(self.session, self.workspace_id)
                        if has_non_workflow_resources:
                            imported_resources = await WorkspaceResourceImportService(
                                session=self.session,
                                role=self.role,
                                mapping_provider=self._mapping_provider,
                                mapping_namespace=self._mapping_namespace,
                                commit_spec=snapshot.spec,
                            ).import_non_workflow_resources(import_spec)
                        await workflow_importer.import_workflows(
                            workflows_to_import,
                            sync_schedules=sync_schedules,
                        )
                        await self._upsert_mappings(
                            [
                                *unchanged_mappings,
                                *(
                                    SyncMappingTarget(
                                        resource_type=SyncResourceType.WORKFLOW.value,
                                        source_id=source_id,
                                        source_path=WORKFLOW_RESOURCE_ADAPTER.path_in(
                                            paths, source_id
                                        ),
                                        local_id=local_ids[source_id],
                                    )
                                    for source_id in sorted(snapshot.spec.workflows)
                                ),
                                *(
                                    SyncMappingTarget(
                                        resource_type=imported.resource_type.value,
                                        source_id=imported.source_id,
                                        source_path=paths[imported.resource_type][
                                            imported.source_id
                                        ],
                                        local_id=imported.local_id,
                                    )
                                    for imported in imported_resources
                                ),
                            ]
                        )
                        if has_non_workflow_resources:
                            # Response actions and triggers reference workflows,
                            # and case types reference response actions: import
                            # each once the mappings before it exist, checking
                            # references against the whole commit.
                            importer = WorkspaceResourceImportService(
                                session=self.session,
                                role=self.role,
                                mapping_provider=self._mapping_provider,
                                mapping_namespace=self._mapping_namespace,
                                commit_spec=snapshot.spec,
                            )
                            for adapter in POST_WORKFLOW_IMPORT_ADAPTERS:
                                imported_after = (
                                    await importer.import_post_workflow_resources(
                                        import_spec, adapter
                                    )
                                )
                                imported_resources.extend(imported_after)
                                await self._upsert_mappings(
                                    [
                                        SyncMappingTarget(
                                            resource_type=imported.resource_type.value,
                                            source_id=imported.source_id,
                                            source_path=paths[imported.resource_type][
                                                imported.source_id
                                            ],
                                            local_id=imported.local_id,
                                        )
                                        for imported in imported_after
                                    ]
                                )
                if commit:
                    await self.session.commit()
        except WorkflowImportError as e:
            source_ids = {
                local_id: source_id for source_id, local_id in local_ids.items()
            }
            title = e.workflow_title
            suffix = (
                f": {e.cause}"
                if isinstance(e.cause, _USER_FACING_IMPORT_ERRORS)
                else ""
            )
            diagnostic = PullDiagnostic(
                workflow_path=WORKFLOW_RESOURCE_ADAPTER.path_in(
                    paths, source_ids[e.workflow_id]
                ),
                workflow_title=title,
                error_type="transaction",
                message=f"Failed to import workflow {title!r}{suffix}",
                details={},
            )
            message = f"Workspace import failed on workflow {title!r}"
            await self.session.rollback()
            raise SyncWorkflowImportError(diagnostic, message) from e
        except Exception:
            await self.session.rollback()
            raise

        return PullResult(
            success=True,
            commit_sha=snapshot.commit_sha,
            workflows_found=len(remote_workflows),
            workflows_imported=len(workflows_to_import),
            diagnostics=[],
            message=(
                "Successfully imported workspace resources"
                if imported_resources
                else f"Successfully imported {len(workflows_to_import)} workflows"
            ),
            resource_counts=self._resource_counts_from_imported(
                snapshot.spec,
                imported_resources,
                imported_workflows=len(workflows_to_import),
            ),
        )

    async def _resource_diffs_for_pull(
        self,
        snapshot: WorkspaceRemoteSnapshot,
        *,
        sync_schedules: bool,
    ) -> list[PullResourceDiff]:
        """Compute per-resource diffs between local state and the incoming snapshot.

        Projects the current workspace read-only and serializes the target spec
        at the incoming paths. Diffs each bundle entry, then every file either
        side writes for a resource in Git; local-only resources are skipped.
        """
        target_spec = _spec_for_pull_options(
            snapshot.spec,
            sync_schedules=sync_schedules,
        )
        current_projection = await self.project_workspace(
            resource_ids=_resource_type_selection_from_spec(target_spec),
            include_schedules=sync_schedules,
            create_missing_mappings=False,
            # A managed target's own unpublished workflows are not part of
            # the package and must not block its preview.
            skip_unpublished=self.is_managed_writer,
        )
        current_spec = current_projection.spec
        legacy_requirements = not target_spec.case_closure_requirements
        if target_spec.case_fields or target_spec.case_dropdowns:
            if legacy_requirements:
                policy = (
                    await CASE_CLOSURE_REQUIREMENTS_RESOURCE_ADAPTER.project(self)
                ).specs.get("settings")
                if isinstance(policy, CaseClosureRequirementsResourceSpec):
                    current_spec = _with_legacy_closure_flags(
                        current_spec,
                        fields=set(policy.fields),
                        dropdowns=set(policy.dropdowns),
                    )
            target_spec = _with_legacy_closure_flags(
                target_spec,
                fields={
                    source_id
                    for source_id, spec in target_spec.case_fields.items()
                    if legacy_requirements and spec.required_on_closure
                },
                dropdowns={
                    source_id
                    for source_id, spec in target_spec.case_dropdowns.items()
                    if legacy_requirements and spec.required_on_closure
                },
            )
        current_spec = _rekey_adopted_resources(current_spec, target_spec)
        target_presets = dict(target_spec.agent_presets)
        for source_id, preset in target_presets.items():
            current_preset = current_spec.agent_presets.get(source_id)
            if current_preset is None:
                continue
            target_presets[source_id] = preset.model_copy(
                update={
                    "use_in_chat": (
                        current_preset.use_in_chat
                        if preset.use_in_chat is None
                        else preset.use_in_chat
                    ),
                    "is_workspace_default": (
                        current_preset.is_workspace_default
                        if preset.is_workspace_default is None
                        else preset.is_workspace_default
                    ),
                }
            )
        target_spec = target_spec.model_copy(update={"agent_presets": target_presets})
        # Compare each incoming spec as importing it would store it.
        target_spec = target_spec.model_copy(
            update={
                adapter.spec_attr: await adapter.normalize_for_pull(
                    self, adapter.specs(target_spec)
                )
                for adapter in WORKSPACE_RESOURCE_ADAPTERS
            }
        )
        target_paths = plan_resource_paths(target_spec, fixed=snapshot.paths)
        target_files = self._files_from_spec(
            manifest=WorkspaceManifest(),
            spec=target_spec,
            paths=target_paths,
        )
        # Serialize local state at the incoming paths, so a resource renamed
        # on either side diffs as one changed file, not an add.
        current_files = self._files_from_spec(
            manifest=WorkspaceManifest(),
            spec=current_spec,
            paths=target_paths,
        )
        index = ResourcePathIndex(target_paths)
        # Bundles are diffed one entry at a time, and only incoming entries
        # count: a pull never deletes local-only resources.
        diffs = [
            diff
            for diff in _bundle_diffs(
                _bundle_files(target_paths),
                before_files=current_files,
                after_files=target_files,
                spec=target_spec,
            )
            if diff.change_type != "deleted"
        ]
        # Compare local files too: a script file deleted in Git leaves
        # ``definition.yml`` unchanged, yet the pull removes that script.
        for path in sorted(target_files.keys() | current_files.keys()):
            owner = index.owner(path)
            # Skips the manifest, bundles (diffed above), and local resources
            # absent from Git, whose paths are planned around incoming ones.
            if owner is None:
                continue

            target_content = target_files.get(path)
            current_content = current_files.get(path)
            if current_content == target_content:
                continue

            adapter, source_id = owner.adapter, owner.source_id
            is_new = adapter.path_in(target_paths, source_id) not in current_files
            diff, truncated = _unified_resource_diff(
                path=path,
                before=current_content,
                after=target_content,
            )
            diffs.append(
                PullResourceDiff(
                    resource_type=adapter.resource_type.value,
                    source_id=source_id,
                    source_path=path,
                    change_type="added" if is_new else "modified",
                    title=_resource_title(
                        target_spec,
                        adapter=adapter,
                        source_id=source_id,
                    ),
                    diff=diff,
                    truncated=truncated,
                )
            )
        return diffs

    def _resource_diffs_for_export(
        self,
        projection: WorkspaceProjection,
        remote_tree: VcsTreeSnapshot,
        *,
        delete_missing_paths_under: Sequence[str],
    ) -> list[PullResourceDiff]:
        """Compute per-resource diffs from a repository ref to an export projection."""
        # Label deleted remote files by the id inside them, so a moved
        # resource's old folder shows under its real source id.
        index = ResourcePathIndex(projection.paths, locate_resources(remote_tree.files))
        deletion_roots = normalized_path_roots(delete_missing_paths_under)
        remote_paths = remote_tree.blob_paths or frozenset(remote_tree.files)

        # Bundles are diffed one entry at a time: each bundle the push writes,
        # and each one it deletes. The loops below skip them.
        bundles = {
            adapter.bundle_path: adapter
            for adapter in BUNDLED_RESOURCE_ADAPTERS
            if adapter.bundle_path in projection.files
            or (
                adapter.bundle_path in remote_tree.files
                and path_is_under_roots(adapter.bundle_path, deletion_roots)
            )
        }
        diffs = _bundle_diffs(
            bundles,
            before_files=remote_tree.files,
            after_files=projection.files,
            spec=projection.spec,
        )

        for path, projected_content in sorted(projection.files.items()):
            # Every projected resource file has an owner; the manifest,
            # include file, and bundles do not.
            if (owner := index.owner(path)) is None:
                continue
            remote_content = remote_tree.files.get(path)
            if remote_content == projected_content:
                continue

            diff, truncated = _unified_resource_diff(
                path=path,
                before=remote_content,
                after=projected_content,
            )
            if remote_content is None and path in remote_paths:
                diff = (
                    "Existing file will be replaced; previous content is unavailable.\n"
                    + diff
                )
            diffs.append(
                PullResourceDiff(
                    resource_type=owner.adapter.resource_type.value,
                    source_id=owner.source_id,
                    source_path=path,
                    change_type="modified" if path in remote_paths else "added",
                    title=_resource_title(
                        projection.spec,
                        adapter=owner.adapter,
                        source_id=owner.source_id,
                    ),
                    diff=diff,
                    truncated=truncated,
                )
            )

        if deletion_roots:
            for path in sorted(remote_paths):
                if path in projection.files:
                    continue
                if not path_is_under_roots(path, deletion_roots):
                    continue
                if path in bundles:
                    continue
                # A file no resource claims is labelled by its path.
                owner = index.owner(path)
                if path in remote_tree.files:
                    diff, truncated = _unified_resource_diff(
                        path=path,
                        before=remote_tree.files[path],
                        after=None,
                    )
                else:
                    diff = "Existing file will be deleted; previous content is unavailable."
                    truncated = False
                diffs.append(
                    PullResourceDiff(
                        resource_type=(
                            owner.adapter.resource_type.value if owner else "file"
                        ),
                        source_id=owner.source_id if owner else path,
                        source_path=path,
                        change_type="deleted",
                        title=None,
                        diff=diff,
                        truncated=truncated,
                    )
                )

        return sorted(diffs, key=lambda resource_diff: resource_diff.source_path)

    async def _validate_workflow_import(
        self,
        snapshot: WorkspaceRemoteSnapshot,
    ) -> list[PullDiagnostic]:
        """Validate the snapshot's workflows without importing them.

        Used during dry runs to surface workflow validation errors alongside the
        computed resource diffs.
        """
        remote_workflows, _ = await self._remote_workflows(snapshot)
        workflow_importer = WorkflowImportService(
            session=self.session,
            role=self.role,
        )
        return await workflow_importer.validate_workflows(
            remote_workflows,
            normalize_existing=False,
        )

    async def _list_projectable_workflows(
        self,
        *,
        workflow_ids: Sequence[WorkflowUUID] | None,
    ) -> list[Workflow]:
        """Load the workspace's workflows, optionally filtered to ``workflow_ids``.

        Ordered by creation time then id for a stable projection.
        """
        stmt = (
            select(Workflow)
            .where(Workflow.workspace_id == self.workspace_id)
            .order_by(Workflow.created_at, Workflow.id)
        )
        if workflow_ids:
            stmt = stmt.where(Workflow.id.in_(list(workflow_ids)))
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def _projectable_workflow_closure(
        self,
        selection: dict[SyncResourceType, set[uuid.UUID]] | None,
        *,
        dsl_by_id: Mapping[uuid.UUID, DSLInput] | None = None,
        validate_export: bool = True,
        skip_unpublished: bool = False,
    ) -> ProjectableWorkflowClosure:
        """Resolve the workflows to project, expanding child-workflow references.

        ``skip_unpublished`` leaves out workflows with no exportable definition
        instead of failing; managed rollouts read customer workspaces this way.

        A ``None`` selection projects every workflow. Otherwise the selected
        workflows are expanded transitively over their ``execute`` references
        (by alias or id) so child workflows are pulled into the export closure.
        The result preserves the global creation order and includes any DSLs
        read while resolving selected workflow dependencies.
        """
        # Resolve every definition before projection can create any mappings.
        if selection is not None and SyncResourceType.WORKFLOW not in selection:
            return ProjectableWorkflowClosure(workflows=[], dsl_by_id={})
        selected_workflow_ids = (
            selection.get(SyncResourceType.WORKFLOW, set()) if selection else set()
        )
        # Build lookup tables once so closure expansion is pure in-memory work.
        all_workflows = await self._list_projectable_workflows(workflow_ids=None)
        workflows_by_id = {workflow.id: workflow for workflow in all_workflows}
        aliases = {
            workflow.alias: workflow.id
            for workflow in all_workflows
            if workflow.alias is not None
        }
        workflow_dsls: dict[uuid.UUID, DSLInput] = dict(dsl_by_id or {})

        diagnostics: list[WorkflowExportDiagnostic] = []
        diagnostics_service = WorkflowExportDiagnosticsService(
            self.session, role=self.role
        )
        missing_ids = selected_workflow_ids - workflows_by_id.keys()
        if missing_ids:
            raise TracecatNotFoundError("Workflow not found")

        # Breadth-first walk over child-workflow references, adding each newly
        # discovered child once so cycles terminate.
        included = set(selected_workflow_ids or workflows_by_id)
        queue = deque(sorted(included, key=str))
        while queue:
            workflow_id = queue.popleft()
            workflow = workflows_by_id.get(workflow_id)
            if workflow is None:
                continue
            try:
                if workflow.id not in workflow_dsls:
                    workflow_dsls[workflow.id] = await self._get_workflow_dsl(workflow)
                dsl = workflow_dsls[workflow.id]
            except WorkflowExportValidationError as exc:
                if skip_unpublished:
                    included.discard(workflow_id)
                    continue
                diagnostics.extend(exc.diagnostics)
                continue
            references = workflow_references(dsl)
            # Children referenced by alias must resolve to a known workflow.
            for alias in sorted(references.execute_aliases):
                child_id = aliases.get(alias)
                if child_id is None:
                    if not validate_export:
                        continue
                    diagnostics.append(
                        diagnostics_service.diagnostic(
                            workflow,
                            code="missing_child_workflow",
                            stage="dependency",
                            message="A referenced child workflow alias could not be found. Check the child workflow reference.",
                        )
                    )
                    continue
                if child_id in included:
                    continue
                included.add(child_id)
                queue.append(child_id)
            # Children referenced directly by id.
            for child_id in sorted(references.execute_ids, key=str):
                if child_id not in workflows_by_id:
                    if not validate_export:
                        continue
                    diagnostics.append(
                        diagnostics_service.diagnostic(
                            workflow,
                            code="missing_child_workflow",
                            stage="dependency",
                            message="A referenced child workflow could not be found. Check the child workflow reference.",
                        )
                    )
                    continue
                if child_id in included:
                    continue
                included.add(child_id)
                queue.append(child_id)

        if diagnostics:
            raise await diagnostics_service.with_mappings(
                WorkflowExportValidationError(diagnostics),
                provider=self._mapping_provider,
            )

        # Return the closure in the original global creation order.
        return ProjectableWorkflowClosure(
            workflows=[
                workflow for workflow in all_workflows if workflow.id in included
            ],
            dsl_by_id=workflow_dsls,
        )

    async def _get_workflow_dsl(self, workflow: Workflow) -> DSLInput:
        """Keep workspace Push's saved-version preference and draft fallback."""
        definition = await WorkflowDefinitionsService(
            session=self.session, role=self.role
        ).get_definition_by_workflow_id(WorkflowUUID.new(workflow.id))
        diagnostics = WorkflowExportDiagnosticsService(self.session, role=self.role)
        failure: WorkflowExportValidationError
        try:
            if definition and definition.content:
                return DSLInput.model_validate(definition.content)
            await self.session.refresh(workflow, ["actions"])
            if not workflow.actions:
                failure = diagnostics.validation_error(workflow, code="no_actions")
            else:
                return await WorkflowsManagementService(
                    session=self.session, role=self.role
                ).build_dsl_from_workflow(workflow)
        except (ValidationError, TracecatValidationError) as exc:
            failure = diagnostics.validation_error(workflow, error=exc)
        # Do not attach the original exception, which may contain secret inputs.
        raise failure

    async def _local_ids_from_resource_refs(
        self,
        resources: list[ResourceRef] | None,
    ) -> dict[SyncResourceType, set[uuid.UUID]] | None:
        """Resolve resource references into a per-type set of local UUIDs.

        Direct ``local_id`` refs pass through; ``source_id`` refs are resolved
        via their sync mapping and raise :class:`TracecatValidationError` when no
        mapping exists. A ref with neither id selects the whole resource type.
        Returns ``None`` when ``resources`` is empty (a full-workspace export).
        """
        if not resources:
            return None
        source_ids_by_resource_type: dict[str, set[str]] = {}
        for resource in resources:
            if resource.source_id is None:
                continue
            source_ids_by_resource_type.setdefault(
                resource.resource_type.value, set()
            ).add(resource.source_id)
        mappings_by_source_id = await self._mappings_by_source_ids(
            source_ids_by_resource_type=source_ids_by_resource_type
        )
        resource_ids: dict[SyncResourceType, set[uuid.UUID]] = {}
        for resource in resources:
            if resource.local_id is not None:
                resource_ids.setdefault(resource.resource_type, set()).add(
                    resource.local_id
                )
                continue
            if resource.source_id is None:
                resource_ids.setdefault(resource.resource_type, set())
                continue
            mapping = mappings_by_source_id.get(
                (resource.resource_type.value, resource.source_id)
            )
            if mapping is None:
                raise TracecatValidationError(
                    "No sync resource mapping found for "
                    f"{resource.resource_type.value} source id "
                    f"{resource.source_id!r}"
                )
            resource_ids.setdefault(resource.resource_type, set()).add(mapping.local_id)
        return resource_ids

    async def _project_non_workflow_closure(
        self,
        *,
        full_workspace_export: bool,
        workflow_specs: dict[str, WorkflowResourceSpec],
        resource_ids: dict[SyncResourceType, set[uuid.UUID]] | None,
        entitled_resource_types: set[SyncResourceType],
    ) -> WorkspaceResourceProjection:
        """Project non-workflow resources reached by the export dependency graph."""
        if full_workspace_export:
            return await WorkspaceResourceProjector(
                session=self.session,
                role=self.role,
                mapping_provider=self._mapping_provider,
                mapping_namespace=self._mapping_namespace,
            ).project_non_workflow_resources(resource_types=entitled_resource_types)

        specs_by_attr: dict[str, dict[str, BaseModel]] = {
            adapter.spec_attr: {} for adapter in NON_WORKFLOW_RESOURCE_ADAPTERS
        }
        resources_by_key: dict[tuple[SyncResourceType, str], ProjectedResource] = {}
        seen: set[tuple[SyncResourceType, str]] = set()
        queue: deque[tuple[SyncResourceType, ResourceDependencyRefs]] = deque()

        def enqueue(
            resource_type: SyncResourceType,
            refs: ResourceDependencyRefs,
        ) -> None:
            if resource_type == SyncResourceType.WORKFLOW:
                return
            if not _has_dependency_refs(refs):
                return
            queue.append((resource_type, refs))

        # Seed roots chosen directly by the export request.
        for resource_type, local_ids in (resource_ids or {}).items():
            if resource_type == SyncResourceType.WORKFLOW:
                continue
            enqueue(
                resource_type,
                ResourceDependencyRefs(
                    select_all=not local_ids,
                    local_ids=set(local_ids),
                ),
            )

        # Seed non-workflow resources referenced by selected workflow specs.
        self._enqueue_payload_dependency_refs(
            queue,
            list(workflow_specs.values()),
        )
        enqueue(
            SyncResourceType.AGENT_PRESET,
            ResourceDependencyRefs(
                slugs={
                    slug
                    for workflow in workflow_specs.values()
                    for slug in workflow_references(workflow.definition).preset_slugs
                },
                versioned_slugs={
                    ref
                    for workflow in workflow_specs.values()
                    for ref in workflow_references(
                        workflow.definition
                    ).versioned_preset_slugs
                },
            ),
        )
        enqueue(
            SyncResourceType.CASE_TAG,
            ResourceDependencyRefs(
                source_ids={
                    source_id
                    for workflow in workflow_specs.values()
                    if workflow.case_trigger is not None
                    for source_id in workflow.case_trigger.tag_filters
                },
            ),
        )

        while queue:
            resource_type, refs = queue.popleft()
            adapter = RESOURCE_ADAPTERS_BY_TYPE[resource_type]
            if resource_type not in entitled_resource_types:
                self._raise_adapter_entitlement_required(adapter)
            projection = await adapter.project_dependency_refs(self, refs)
            resources_by_source_id = {
                resource.source_id: resource for resource in projection.resources
            }
            new_presets: list[AgentPresetResourceSpec] = []

            for source_id, spec in projection.specs.items():
                key = (resource_type, source_id)
                if resource := resources_by_source_id.get(source_id):
                    resources_by_key[key] = resource
                if key in seen:
                    continue
                seen.add(key)
                specs_by_attr[adapter.spec_attr][source_id] = spec
                if resource_type == SyncResourceType.AGENT_PRESET:
                    new_presets.append(cast(AgentPresetResourceSpec, spec))
                if isinstance(spec, CaseClosureRequirementsResourceSpec):
                    enqueue(
                        SyncResourceType.CASE_FIELD,
                        ResourceDependencyRefs(source_ids=set(spec.fields)),
                    )
                    enqueue(
                        SyncResourceType.CASE_DROPDOWN,
                        ResourceDependencyRefs(source_ids=set(spec.dropdowns)),
                    )

            if not new_presets:
                continue

            # Newly reached presets can introduce more preset, skill, and
            # metadata dependencies. Only scan each preset once, when first seen.
            enqueue(
                SyncResourceType.AGENT_PRESET,
                ResourceDependencyRefs(
                    slugs={
                        subagent.slug
                        for preset in new_presets
                        for subagent in _agent_preset_subagent_refs(preset)
                    },
                ),
            )
            enqueue(
                SyncResourceType.SKILL,
                ResourceDependencyRefs(
                    slugs={
                        binding.slug
                        for preset in new_presets
                        for binding in _agent_preset_skill_refs(preset)
                    },
                ),
            )
            self._enqueue_payload_dependency_refs(
                queue,
                list(new_presets),
            )

        return WorkspaceResourceProjection(
            spec=workspace_spec_from_maps(specs_by_attr),
            resources=[
                resources_by_key[key]
                for key in sorted(
                    resources_by_key,
                    key=lambda item: (item[0].value, item[1]),
                )
            ],
        )

    def _enqueue_payload_dependency_refs(
        self,
        queue: deque[tuple[SyncResourceType, ResourceDependencyRefs]],
        payloads: list[Any],
    ) -> None:
        """Queue variable, secret, and table refs discovered in payload content."""
        if variable_names := _variable_names(payloads):
            queue.append(
                (
                    SyncResourceType.VARIABLE,
                    ResourceDependencyRefs(names=variable_names),
                )
            )
        if secret_names := _secret_names(payloads):
            queue.append(
                (
                    SyncResourceType.SECRET_METADATA,
                    ResourceDependencyRefs(names=secret_names),
                )
            )
        if table_names := _table_names(payloads):
            queue.append(
                (
                    SyncResourceType.TABLE,
                    ResourceDependencyRefs(names=table_names),
                )
            )

    async def _source_id_for_workflow(
        self,
        *,
        workflow: Workflow,
        reserved_source_ids: set[str],
    ) -> str:
        """Return the source id for a workflow, minting one when none is mapped.

        Reuses the existing sync mapping if present. Otherwise derives a unique
        id from the workflow's short UUID, avoiding ``reserved_source_ids`` and
        existing mappings. Projection persists new mappings after validation.
        """
        mapping = await self._mapping_by_local_id(
            resource_type=SyncResourceType.WORKFLOW.value,
            local_id=WorkflowUUID.new(workflow.id),
        )
        if mapping is not None:
            return mapping.source_id
        preferred_source_id = WorkflowUUID.new(workflow.id).short()
        source_id = await self._unique_source_id(
            resource_type=SyncResourceType.WORKFLOW.value,
            preferred_source_id=preferred_source_id,
            reserved_source_ids=reserved_source_ids,
        )
        return source_id

    async def _unique_source_id(
        self,
        *,
        resource_type: str,
        preferred_source_id: str,
        reserved_source_ids: set[str],
    ) -> str:
        """Return ``preferred_source_id`` or a ``-N`` suffixed variant that is free.

        Suffixes are appended until the candidate is neither in
        ``reserved_source_ids`` nor already mapped for ``resource_type``.
        """
        base = preferred_source_id
        counter = 2
        candidate = base
        while candidate in reserved_source_ids or await self._source_id_exists(
            resource_type=resource_type,
            source_id=candidate,
        ):
            candidate = f"{base}-{counter}"
            counter += 1
        return candidate

    async def _source_id_exists(self, *, resource_type: str, source_id: str) -> bool:
        """Return whether a sync mapping already claims ``source_id``."""
        return (
            await self._mapping_by_source_id(
                resource_type=resource_type,
                source_id=source_id,
            )
            is not None
        )

    async def _resolve_local_workflow_id(
        self,
        source_id: str,
        *,
        alias: str | None = None,
    ) -> WorkflowUUID:
        """Resolve a workflow ``source_id`` to its local workflow UUID.

        Prefers the sync mapping. Falls back to adopting an existing workflow
        with the incoming alias, then treats ``source_id`` as a legacy workflow
        id. When none resolves, a fresh UUID is minted for a brand-new import.
        """
        mapping = await self._mapping_by_source_id(
            resource_type=SyncResourceType.WORKFLOW.value,
            source_id=source_id,
        )
        if mapping is not None:
            return WorkflowUUID.new(mapping.local_id)

        if alias:
            workflow = await self.session.scalar(
                select(Workflow).where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.alias == alias,
                )
            )
            if workflow is not None:
                return WorkflowUUID.new(workflow.id)

        try:
            legacy_id = WorkflowUUID.new(source_id)
        except ValueError:
            return WorkflowUUID.new_uuid4()

        workflow = await self.session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id == legacy_id,
            )
        )
        return WorkflowUUID.new(workflow.id) if workflow else WorkflowUUID.new_uuid4()

    async def _mapping_by_source_id(
        self,
        *,
        resource_type: str,
        source_id: str,
    ) -> WorkspaceSyncResourceMapping | None:
        """Return the sync mapping for ``(resource_type, source_id)``, if any."""
        stmt = select(WorkspaceSyncResourceMapping).where(
            WorkspaceSyncResourceMapping.workspace_id == self.workspace_id,
            WorkspaceSyncResourceMapping.provider == self._mapping_provider_value,
            WorkspaceSyncResourceMapping.resource_type == resource_type,
            WorkspaceSyncResourceMapping.source_id == source_id,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def _mappings_by_source_ids(
        self,
        *,
        source_ids_by_resource_type: dict[str, set[str]],
    ) -> dict[tuple[str, str], WorkspaceSyncResourceMapping]:
        """Return sync mappings keyed by ``(resource_type, source_id)``."""
        mappings: dict[tuple[str, str], WorkspaceSyncResourceMapping] = {}
        for resource_type, source_ids in source_ids_by_resource_type.items():
            if not source_ids:
                continue
            stmt = select(WorkspaceSyncResourceMapping).where(
                WorkspaceSyncResourceMapping.workspace_id == self.workspace_id,
                WorkspaceSyncResourceMapping.provider == self._mapping_provider_value,
                WorkspaceSyncResourceMapping.resource_type == resource_type,
                WorkspaceSyncResourceMapping.source_id.in_(source_ids),
            )
            for mapping in (await self.session.execute(stmt)).scalars().all():
                mappings[(resource_type, mapping.source_id)] = mapping
        return mappings

    async def _mappings_by_local_ids(
        self,
        *,
        local_ids_by_resource_type: dict[str, set[uuid.UUID]],
    ) -> dict[tuple[str, uuid.UUID], WorkspaceSyncResourceMapping]:
        """Return sync mappings keyed by ``(resource_type, local_id)``."""
        mappings: dict[tuple[str, uuid.UUID], WorkspaceSyncResourceMapping] = {}
        for resource_type, local_ids in local_ids_by_resource_type.items():
            if not local_ids:
                continue
            stmt = select(WorkspaceSyncResourceMapping).where(
                WorkspaceSyncResourceMapping.workspace_id == self.workspace_id,
                WorkspaceSyncResourceMapping.provider == self._mapping_provider_value,
                WorkspaceSyncResourceMapping.resource_type == resource_type,
                WorkspaceSyncResourceMapping.local_id.in_(local_ids),
            )
            for mapping in (await self.session.execute(stmt)).scalars().all():
                mappings[(resource_type, mapping.local_id)] = mapping
        return mappings

    async def _mapping_by_local_id(
        self,
        *,
        resource_type: str,
        local_id: uuid.UUID,
    ) -> WorkspaceSyncResourceMapping | None:
        """Return the sync mapping for ``(resource_type, local_id)``, if any."""
        stmt = select(WorkspaceSyncResourceMapping).where(
            WorkspaceSyncResourceMapping.workspace_id == self.workspace_id,
            WorkspaceSyncResourceMapping.provider == self._mapping_provider_value,
            WorkspaceSyncResourceMapping.resource_type == resource_type,
            WorkspaceSyncResourceMapping.local_id == local_id,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def _upsert_mappings(
        self,
        targets: Sequence[SyncMappingTarget],
    ) -> list[WorkspaceSyncResourceMapping]:
        """Create or update sync mappings for ``targets``, flushing once.

        A target re-points an existing mapping found by source id or local
        row, and sets the path the projection writes. The durable push writes
        mappings with ``DurableSyncService._write_mapping_targets`` instead,
        which never re-points: a reviewed apply must not move an identity that
        changed after its preview.
        """
        if not targets:
            return []
        source_ids_by_resource_type: dict[str, set[str]] = {}
        local_ids_by_resource_type: dict[str, set[uuid.UUID]] = {}
        for target in targets:
            source_ids_by_resource_type.setdefault(target.resource_type, set()).add(
                target.source_id
            )
            local_ids_by_resource_type.setdefault(target.resource_type, set()).add(
                target.local_id
            )
        existing_mappings = await self._mappings_by_source_ids(
            source_ids_by_resource_type=source_ids_by_resource_type
        )
        mappings_by_local_id = await self._mappings_by_local_ids(
            local_ids_by_resource_type=local_ids_by_resource_type
        )
        mappings: list[WorkspaceSyncResourceMapping] = []
        for target in targets:
            key = (target.resource_type, target.source_id)
            mapping = existing_mappings.get(key)
            if mapping is None:
                local_key = (target.resource_type, target.local_id)
                mapping = mappings_by_local_id.get(local_key)
                if mapping is None:
                    mapping = WorkspaceSyncResourceMapping(
                        workspace_id=self.workspace_id,
                        provider=self._mapping_provider_value,
                        resource_type=target.resource_type,
                        source_id=target.source_id,
                        local_id=target.local_id,
                    )
                    mappings_by_local_id[local_key] = mapping
                existing_mappings[key] = mapping
            mapping.source_id = target.source_id
            mapping.source_path = target.source_path
            mapping.local_id = target.local_id
            self.session.add(mapping)
            mappings.append(mapping)
        await self.session.flush()
        return mappings

    def _files_from_spec(
        self,
        *,
        manifest: WorkspaceManifest,
        spec: WorkspaceSpec,
        paths: PathsByType | None = None,
    ) -> dict[str, str]:
        """Serialize a manifest and spec into the repository's path-to-content map.

        Resources in ``paths`` are written there; the rest get readable paths.
        """
        return serialize_workspace_spec_files(
            manifest=manifest,
            spec=spec,
            manifest_filename=MANIFEST_FILENAME,
            manifest_serializer=canonical_json_text,
            paths=paths,
        )

    def _resource_counts_from_spec(
        self,
        spec: WorkspaceSpec,
        *,
        imported_workflows: int = 0,
    ) -> dict[str, ResourcePullCount]:
        """Build per-type found/imported counts from a spec.

        Only workflows report a non-zero ``imported`` value here; other resource
        types are filled in later by :meth:`_resource_counts_from_imported`.
        """
        return {
            resource_type: ResourcePullCount(
                found=found,
                imported=imported_workflows
                if resource_type == SyncResourceType.WORKFLOW.value
                else 0,
            )
            for resource_type, found in spec.resource_count_map().items()
        }

    def _failed_pull_result(
        self,
        snapshot: WorkspaceRemoteSnapshot,
        diagnostics: list[PullDiagnostic],
        *,
        resource_counts: dict[str, ResourcePullCount],
        resource_diffs: list[PullResourceDiff] | None = None,
        catalog_mapping_requirements: list[CatalogMappingRequirement] | None = None,
        mcp_integration_mapping_requirements: (
            list[McpIntegrationMappingRequirement] | None
        ) = None,
        secret_store_mapping_requirements: (
            list[SecretStoreMappingRequirement] | None
        ) = None,
    ) -> PullResult:
        """Build a failed pull result for a validated workspace snapshot."""
        return PullResult(
            success=False,
            commit_sha=snapshot.commit_sha,
            workflows_found=len(snapshot.spec.workflows),
            workflows_imported=0,
            diagnostics=diagnostics,
            message=(f"Import failed: {len(diagnostics)} validation error(s) found"),
            resource_counts=resource_counts,
            resource_diffs=resource_diffs,
            files=sorted(snapshot.files),
            resources=_sync_preview_resources_from_spec(
                snapshot.spec, paths=snapshot.paths
            ),
            catalog_mapping_requirements=catalog_mapping_requirements,
            mcp_integration_mapping_requirements=(mcp_integration_mapping_requirements),
            secret_store_mapping_requirements=secret_store_mapping_requirements,
        )

    def _resource_counts_from_imported(
        self,
        spec: WorkspaceSpec,
        imported_resources: list[ImportedResource],
        *,
        imported_workflows: int,
    ) -> dict[str, ResourcePullCount]:
        """Overlay actual import counts for non-workflow resources onto the spec counts."""
        counts = self._resource_counts_from_spec(
            spec,
            imported_workflows=imported_workflows,
        )
        imported_by_type = Counter(
            imported.resource_type.value for imported in imported_resources
        )
        for resource_type, imported_count in imported_by_type.items():
            if resource_type in counts:
                counts[resource_type] = replace(
                    counts[resource_type],
                    imported=imported_count,
                )
        return counts

    def _has_non_workflow_resources(self, spec: WorkspaceSpec) -> bool:
        """Return whether ``spec`` carries any non-workflow resource."""
        return any(adapter.specs(spec) for adapter in NON_WORKFLOW_RESOURCE_ADAPTERS)

    async def _workspace_git_url(self) -> GitUrl:
        """Resolve the workspace's configured Git repository URL.

        Raises :class:`TracecatSettingsError` when no URL is configured or it is
        invalid, and :class:`TracecatValidationError` for unsupported providers.
        """
        workspace = await self._workspace()
        repo_url = (
            workspace.settings.get("git_repo_url") if workspace.settings else None
        )
        if not repo_url:
            raise TracecatSettingsError(
                "Git repository URL not configured for this workspace."
            )
        return parse_workspace_git_url(self._mapping_provider, repo_url)

    async def _workspace(self) -> Workspace:
        """Load the current workspace, raising :class:`TracecatNotFoundError` if absent."""
        workspace = await WorkspaceService(
            session=self.session,
            role=self.role,
        ).get_workspace(self.workspace_id)
        if workspace is None:
            raise TracecatNotFoundError("Workspace not found")
        return workspace


def parse_workspace_git_url(provider: VcsProvider, repo_url: str) -> GitUrl:
    """Parse a workspace Git repository URL the way workspace sync does.

    Raises:
        TracecatSettingsError: The URL is invalid for ``provider``.
    """
    try:
        match provider:
            case VcsProvider.GITHUB:
                return parse_git_url(repo_url, allowed_domains={"github.com"})
            case VcsProvider.GITLAB | VcsProvider.BITBUCKET_DATA_CENTER:
                return parse_git_url(repo_url)
            case VcsProvider.BITBUCKET:
                return parse_git_url(repo_url, allowed_domains={"bitbucket.org"})
    except ValueError as e:
        raise TracecatSettingsError(
            f"Invalid Git repository URL configured for this workspace: {e}"
        ) from e


_VAR_REF_RE = re.compile(r"\bVARS\.([A-Za-z_][A-Za-z0-9_-]*)")
"""Capture the ``<name>`` in a ``VARS.<name>`` expression reference."""
_SECRET_REF_RE = re.compile(r"\bSECRETS\.([A-Za-z_][A-Za-z0-9_-]*)")
"""Capture the ``<name>`` in a ``SECRETS.<name>`` expression reference."""


def _natural_identity(
    adapter: ResourceAdapter, spec: BaseModel
) -> tuple[str, ...] | None:
    """Return the key an import would adopt an existing resource by."""
    if isinstance(spec, WorkflowResourceSpec):
        return (spec.alias,) if spec.alias else None
    if identity := adapter.import_identity(spec):
        return identity
    name = adapter.display_name(spec)
    return (name,) if name else None


def _with_legacy_closure_flags(
    spec: WorkspaceSpec, *, fields: set[str], dropdowns: set[str]
) -> WorkspaceSpec:
    """Normalize legacy flags for pull diffs without putting them in Git exports."""
    return spec.model_copy(
        update={
            "case_fields": {
                source_id: definition.model_copy(
                    update={
                        "required_on_closure": True if source_id in fields else None
                    }
                )
                for source_id, definition in spec.case_fields.items()
            },
            "case_dropdowns": {
                source_id: definition.model_copy(
                    update={
                        "required_on_closure": True if source_id in dropdowns else None
                    }
                )
                for source_id, definition in spec.case_dropdowns.items()
            },
        }
    )


def _rekey_adopted_resources(
    current: WorkspaceSpec, incoming: WorkspaceSpec
) -> WorkspaceSpec:
    """Return ``current`` with adopted resources keyed by their incoming source id.

    Some imports adopt an unmapped local resource whose import identity equals
    an incoming one, even under a different source id. Keying it the same way
    makes the pull preview show that resource as modified, not added.
    """
    rekeyed: dict[WorkspaceSpecField, dict[str, BaseModel]] = {}
    for adapter in WORKSPACE_RESOURCE_ADAPTERS:
        if not adapter.adopts_by_import_identity:
            continue
        local = dict(adapter.specs(current))
        target = adapter.specs(incoming)
        local_ids_by_identity = {
            identity: source_id
            for source_id, spec in local.items()
            if source_id not in target
            and (identity := adapter.import_identity(spec)) is not None
        }
        for source_id, spec in target.items():
            if source_id in local:
                continue
            if (identity := adapter.import_identity(spec)) is None:
                continue
            if (local_id := local_ids_by_identity.get(identity)) is None:
                continue
            local[source_id] = local.pop(local_id).model_copy(update={"id": source_id})
            rekeyed[adapter.spec_attr] = local
    if not rekeyed:
        return current
    return current.model_copy(
        update={str(field): specs for field, specs in rekeyed.items()}
    )


def _has_dependency_refs(refs: ResourceDependencyRefs) -> bool:
    """Return whether ``refs`` can address at least one resource."""
    return (
        refs.select_all
        or bool(refs.local_ids)
        or bool(refs.source_ids)
        or bool(refs.slugs)
        or bool(refs.versioned_slugs)
        or bool(refs.names)
    )


def _agent_preset_skill_refs(
    preset: AgentPresetResourceSpec,
) -> list[AgentPresetSkillBinding]:
    """Return skill-head refs from a preset's desired head topology."""
    return list(preset.skills)


def _agent_preset_subagent_refs(
    preset: AgentPresetResourceSpec,
) -> list[AgentPresetSubagentRef]:
    """Return child-head refs from a preset's desired head topology."""
    return list(preset.subagents)


def _preview_resources_from_spec(
    spec: WorkspaceSpec,
    *,
    paths: PathsByType | None = None,
) -> list[WorkspaceSyncPreviewResource]:
    """Return displayable resources included in an export preview.

    Each resource shows its path in ``paths``, or its planned readable path.
    """
    planned = plan_resource_paths(spec, fixed=paths)
    resources: list[WorkspaceSyncPreviewResource] = []
    for adapter in WORKSPACE_RESOURCE_ADAPTERS:
        specs = cast(Mapping[str, BaseModel], getattr(spec, adapter.spec_attr))
        for source_id, resource_spec in specs.items():
            resources.append(
                WorkspaceSyncPreviewResource(
                    resource_type=adapter.resource_type,
                    source_id=source_id,
                    name=_preview_resource_name(resource_spec, fallback=source_id),
                    path=adapter.path_in(planned, source_id),
                )
            )
    return sorted(
        resources,
        key=lambda resource: (resource.resource_type.value, resource.path),
    )


def _sync_preview_resources_from_spec(
    spec: WorkspaceSpec,
    *,
    paths: PathsByType | None = None,
) -> list[SyncPreviewResource]:
    """Return displayable resources included in a pull preview."""
    return [
        SyncPreviewResource(
            resource_type=resource.resource_type.value,
            source_id=resource.source_id,
            name=resource.name,
            path=resource.path,
        )
        for resource in _preview_resources_from_spec(spec, paths=paths)
    ]


def _preview_resource_name(spec: BaseModel, *, fallback: str) -> str:
    """Best-effort human-readable name for a projected resource spec."""
    for attr in ("name", "alias"):
        value = getattr(spec, attr, None)
        if isinstance(value, str) and value.strip():
            return value

    definition = getattr(spec, "definition", None)
    if isinstance(definition, Mapping):
        title = definition.get("title")
        if isinstance(title, str) and title.strip():
            return title

    return fallback


def _selection_from_workflow_ids(
    *,
    workflow_ids: Sequence[WorkflowUUID] | None,
    resource_ids: dict[SyncResourceType, set[uuid.UUID]] | None,
) -> dict[SyncResourceType, set[uuid.UUID]] | None:
    """Merge explicit ``workflow_ids`` into a per-type resource selection.

    Returns ``None`` (the full-workspace sentinel) only when both inputs are
    ``None``. Provided ``workflow_ids`` always set the
    :attr:`SyncResourceType.WORKFLOW` entry, overriding any in ``resource_ids``.
    """
    if workflow_ids is None:
        if resource_ids is None:
            return None
        return {
            resource_type: set(local_ids)
            for resource_type, local_ids in resource_ids.items()
        }

    selection = (
        {
            resource_type: set(local_ids)
            for resource_type, local_ids in resource_ids.items()
        }
        if resource_ids is not None
        else {}
    )
    selection[SyncResourceType.WORKFLOW] = {
        uuid.UUID(str(workflow_id)) for workflow_id in workflow_ids
    }
    return selection


def _resource_type_selection_from_spec(
    spec: WorkspaceSpec,
) -> dict[SyncResourceType, set[uuid.UUID]]:
    """Return a type-level selection for every resource type present in ``spec``.

    An empty id set means "select all resources of this type" to
    :meth:`WorkspaceSyncService.project_workspace`.
    """
    return {
        adapter.resource_type: set()
        for adapter in WORKSPACE_RESOURCE_ADAPTERS
        if adapter.specs(spec)
    }


def _export_read_scopes_for_spec(spec: WorkspaceSpec) -> set[str]:
    """Collect the read scopes implied by the resource types present in ``spec``."""
    scopes: set[str] = set()
    for adapter in WORKSPACE_RESOURCE_ADAPTERS:
        if not adapter.specs(spec):
            continue
        if scope := adapter.read_scope:
            scopes.add(scope)
        scopes.update(adapter.spec_read_scopes(spec))
    return scopes


def _export_read_scopes_for_projection(
    projection: WorkspaceProjection, delete_roots: Sequence[str]
) -> set[str]:
    """Authorize exported data and every resource root the push can delete."""
    scopes = _export_read_scopes_for_spec(projection.spec)
    roots = projection.manifest.resources.model_dump()
    for adapter in WORKSPACE_RESOURCE_ADAPTERS:
        root = roots[adapter.spec_attr].strip("/")
        if root in delete_roots:
            # The whole root: every file under it, whatever it holds.
            if adapter.read_scope:
                scopes.add(adapter.read_scope)
            scopes.update(adapter.root_read_scopes)
        elif any(path.startswith(root + "/") for path in delete_roots):
            # Files of resources this push writes; a full push adds the
            # scopes of the other files it owns.
            if adapter.read_scope:
                scopes.add(adapter.read_scope)
            scopes.update(adapter.spec_read_scopes(projection.spec))
    return scopes


def _pull_scopes_for_spec(spec: WorkspaceSpec, *, dry_run: bool) -> set[str]:
    """Collect resource scopes required by a pull spec."""
    scopes: set[str] = set()
    if not dry_run and spec.case_closure_requirements:
        scopes.add("case:update")
    if not dry_run and any(
        preset.is_workspace_default is not None
        for preset in spec.agent_presets.values()
    ):
        scopes.add("workspace:update")
    # A workflow's ``form:`` block creates or replaces its form.
    if not dry_run and any(
        workflow.form is not None for workflow in spec.workflows.values()
    ):
        scopes.update(("form:create", "form:update"))
    for adapter in WORKSPACE_RESOURCE_ADAPTERS:
        if not adapter.specs(spec):
            continue
        # A preview shows the files' text; an apply reads them too.
        scopes.update(adapter.spec_read_scopes(spec))
        if dry_run:
            if adapter.read_scope:
                scopes.add(adapter.read_scope)
            continue
        for scope in (adapter.create_scope, adapter.update_scope):
            if scope:
                scopes.add(scope)
    return scopes


def _variable_names(payloads: list[Any]) -> set[str]:
    """Return the ``VARS.<name>`` variable names referenced anywhere in ``payloads``."""
    return {
        match
        for text in _payload_strings(payloads)
        for match in _VAR_REF_RE.findall(text)
    }


def _secret_names(payloads: list[Any]) -> set[str]:
    """Return the ``SECRETS.<name>`` secret names referenced anywhere in ``payloads``."""
    return {
        match
        for text in _payload_strings(payloads)
        for match in _SECRET_REF_RE.findall(text)
    }


def _table_names(payloads: list[Any]) -> set[str]:
    """Return table names from explicit table reference fields in ``payloads``."""
    names: set[str] = set()
    for key, value in _payload_key_values(payloads):
        if (
            key in {"table", "table_name", "table_slug"}
            and isinstance(value, str)
            and value
        ):
            names.add(value)
    return names


def _payload_strings(payloads: list[Any]) -> list[str]:
    """Return every string value found while walking ``payloads``."""
    return [
        value for _key, value in _payload_key_values(payloads) if isinstance(value, str)
    ]


def _payload_key_values(payloads: list[Any]) -> list[tuple[str | None, Any]]:
    """Flatten ``payloads`` into ``(key, value)`` pairs over their JSON form."""
    values: list[tuple[str | None, Any]] = []
    for payload in payloads:
        values.extend(_walk_payload(_json_payload(payload), key=None))
    return values


def _walk_payload(value: Any, *, key: str | None) -> list[tuple[str | None, Any]]:
    """Recursively collect ``(key, value)`` pairs from a nested JSON structure.

    Dict children carry their own key; list items inherit the parent's key.
    """
    values = [(key, value)]
    if isinstance(value, dict):
        for child_key, child_value in value.items():
            values.extend(_walk_payload(child_value, key=str(child_key)))
    elif isinstance(value, list):
        for child_value in value:
            values.extend(_walk_payload(child_value, key=key))
    return values


def _json_payload(payload: Any) -> Any:
    """Return a JSON-compatible view of ``payload``, dumping Pydantic models."""
    if isinstance(payload, BaseModel):
        return payload.model_dump(mode="json", exclude_none=True)
    return payload


def _spec_for_pull_options(
    spec: WorkspaceSpec,
    *,
    sync_schedules: bool,
) -> WorkspaceSpec:
    """Project the pull target spec, stripping workflow schedules unless opted in.

    When ``sync_schedules`` is ``False`` the spec is copied with every
    workflow's ``schedules`` cleared so a diff or import never touches schedule
    configuration.
    """
    if sync_schedules:
        return spec
    return spec.model_copy(
        update={
            "workflows": {
                source_id: workflow.model_copy(update={"schedules": None})
                for source_id, workflow in spec.workflows.items()
            }
        }
    )


def _snapshot_paths(snapshot: WorkspaceRemoteSnapshot) -> ResourcePathMap:
    """Return where each snapshot resource was read, planning any it lacks.

    A snapshot parsed from a commit records every path. One built from a spec,
    such as a managed rollout's, gets the paths a push would write.
    """
    return plan_resource_paths(snapshot.spec, fixed=snapshot.paths)


async def _write_push(
    transport: VcsSyncTransport,
    *,
    url: GitUrl,
    params: WorkspaceSyncExportRequest,
    files: dict[str, str],
    base: PushBase | None,
    delete_roots: Sequence[str],
) -> CommitInfo:
    """Write a push onto the base tree its cleanup was planned against.

    Pinning the base commit means a branch that moved in the meantime fails
    the push instead of receiving deletions planned for another tree.

    Raises:
        SyncCommitConflictError: The branch moved, or was deleted, while the
            push ran.
    """
    if (
        base is not None
        and base.ref == params.branch
        and not await transport.branch_exists(url=url, branch=params.branch)
    ):
        raise SyncCommitConflictError(
            "The target branch was deleted while this push ran. Push again."
        )
    try:
        return await transport.write_files(
            url=url,
            files=files,
            message=params.message,
            branch=params.branch,
            create_pr=params.create_pr,
            pr_base_branch=params.pr_base_branch,
            delete_missing_paths_under=delete_roots,
            branch_start_ref=base.ref if base else None,
            expected_commit_sha=base.tree.commit_sha if base else None,
        )
    except SyncCommitConflictError as e:
        raise SyncCommitConflictError(
            "The target branch changed while this push ran. Push again."
        ) from e


def _moved_resource_roots(
    projection: WorkspaceProjection, base: VcsTreeSnapshot | None
) -> list[str]:
    """Return the old locations a partial push deletes from its base tree.

    Raises:
        PushPathConflictError: The push would write over a different resource.
    """
    if base is None:
        return []
    return partial_push_delete_roots(projection.paths, locate_resources(base.files))


def _with_base_bundles(
    projection: WorkspaceProjection,
    base: VcsTreeSnapshot | None,
    delete_roots: Sequence[str],
) -> WorkspaceProjection:
    """Return ``projection`` writing bundles that keep the base's other entries.

    Raises:
        PushBundleUnreadableError: A base bundle the push writes is unreadable.
    """
    if base is None:
        return projection
    files = merge_base_bundles(
        projection.files,
        base.files,
        owned_roots=delete_roots,
        base_paths=base.blob_paths,
    )
    return projection.model_copy(update={"files": files})


def _resource_folders(
    projection: WorkspaceProjection, adapters: Iterable[ResourceAdapter]
) -> list[str]:
    """Return the folder of each written resource whose type owns a folder.

    The push owns these folders, so it deletes the files it no longer writes
    there, such as the script of a removed workflow action.
    """
    return [
        adapter.location(adapter.path_in(projection.paths, source_id))
        for adapter in adapters
        if adapter.owns_directory
        for source_id in adapter.specs(projection.spec)
    ]


def _trigger_files(path: str) -> bool:
    """Read only trigger files: a full push deletes stale ones by kind."""
    return path.startswith(f"{TRIGGER_ROOT}/")


def _unified_resource_diff(
    *,
    path: str,
    before: str | None,
    after: str | None,
) -> tuple[str, bool]:
    """Build a unified diff of ``before`` versus ``after`` for ``path``.

    Returns the diff text and whether it was truncated to
    :data:`MAX_PULL_RESOURCE_DIFF_LINES`.
    """
    lines = list(
        unified_diff(
            (before or "").splitlines(),
            (after or "").splitlines(),
            fromfile=f"current/{path}",
            tofile=f"incoming/{path}",
            lineterm="",
        )
    )
    truncated = len(lines) > MAX_PULL_RESOURCE_DIFF_LINES
    if truncated:
        lines = [
            *lines[:MAX_PULL_RESOURCE_DIFF_LINES],
            "... diff truncated ...",
        ]
    return "\n".join(lines), truncated


def _bundle_files(paths: PathsByType) -> dict[str, BundledManifestAdapter]:
    """Return each bundle file in ``paths``, under whatever root it was read."""
    return {
        path: adapter
        for adapter in BUNDLED_RESOURCE_ADAPTERS
        for path in paths.get(adapter.resource_type, {}).values()
        if adapter.is_bundle_file(path)
    }


def _bundle_diffs(
    bundles: Mapping[str, BundledManifestAdapter],
    *,
    before_files: Mapping[str, str],
    after_files: Mapping[str, str],
    spec: WorkspaceSpec,
) -> list[PullResourceDiff]:
    """Diff each bundle file one entry at a time, so each resource is listed.

    ``bundles`` maps each bundle path to diff to its type. A bundle missing
    from ``after_files`` is deleted, so all its entries are reported deleted.
    """
    diffs: list[PullResourceDiff] = []
    for path, adapter in bundles.items():
        before_entries = adapter.entry_texts(before_files.get(path))
        after_entries = adapter.entry_texts(after_files.get(path))
        for source_id in sorted(before_entries.keys() | after_entries.keys()):
            old = before_entries.get(source_id)
            new = after_entries.get(source_id)
            if old == new:
                continue
            change_type: Literal["added", "modified", "deleted"]
            title: str | None = None
            if new is None:
                change_type = "deleted"
            else:
                change_type = "added" if old is None else "modified"
                title = _resource_title(spec, adapter=adapter, source_id=source_id)
            diff, truncated = _unified_resource_diff(path=path, before=old, after=new)
            diffs.append(
                PullResourceDiff(
                    resource_type=adapter.resource_type.value,
                    source_id=source_id,
                    source_path=path,
                    change_type=change_type,
                    title=title,
                    diff=diff,
                    truncated=truncated,
                )
            )
    return diffs


def _resource_title(
    spec: WorkspaceSpec,
    *,
    adapter: ResourceAdapter,
    source_id: str,
) -> str | None:
    """Return a human-readable title for a resource, falling back to ``source_id``."""
    resource = adapter.specs(spec).get(source_id)
    if resource is None:
        return source_id
    return adapter.display_name(resource) or source_id
