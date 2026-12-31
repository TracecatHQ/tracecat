"""Prepare immutable Git sync inputs using the existing adapters and transports."""

import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import replace

import orjson
from pydantic import JsonValue, TypeAdapter
from sqlalchemy import String, Uuid, column, func, select, update, values
from sqlalchemy.dialects.postgresql import insert
from temporalio.exceptions import ApplicationError
from tracecat_ee.secrets.references.service import SecretReferencesService

from tracecat.db.locks import try_pg_advisory_xact_lock
from tracecat.db.models import (
    Action,
    MCPIntegration,
    Workflow,
    Workspace,
    WorkspaceSyncResourceMapping,
)
from tracecat.dsl.enums import PlatformAction
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.managed_resources.include import PACKAGE_INCLUDE_FILENAME
from tracecat.secrets.enums import is_external_source
from tracecat.sync import (
    PullDiagnostic,
    PullResult,
    PushStatus,
    first_diff_per_resource,
)
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.operations.catalog import catalog_target_state
from tracecat.workspace_sync.operations.mappings import surviving_mapping_targets
from tracecat.workspace_sync.operations.schemas import (
    PreparedSync,
    SyncOperationCreate,
    SyncPushApplyOverrides,
    SyncPushResult,
)
from tracecat.workspace_sync.operations.types import (
    FetchedSync,
    StaleSyncPreviewError,
    SyncPreviewSummary,
    lock_key,
)
from tracecat.workspace_sync.package import include_reader
from tracecat.workspace_sync.schemas import (
    WorkspaceProjection,
    WorkspaceRemoteSnapshot,
    WorkspaceSyncExportPreview,
)
from tracecat.workspace_sync.service import (
    WorkspaceSyncService,
    _export_read_scopes_for_projection,
    _export_read_scopes_for_spec,
    _preview_resources_from_spec,
    _pull_scopes_for_spec,
)
from tracecat.workspace_sync.transport import (
    BaseWorkspaceSyncTransport,
    sync_commit_message,
)
from tracecat.workspace_sync.types import SyncMappingTarget


def fingerprint(value: object) -> str:
    """Hash a canonical JSON snapshot for optimistic concurrency checks."""
    return hashlib.sha256(orjson.dumps(value, option=orjson.OPT_SORT_KEYS)).hexdigest()


class DurableSyncService(WorkspaceSyncService):
    """Adapt the sync domain service to a durable prepare/apply lifecycle."""

    async def repository_fingerprint(self, *, lock: bool = False) -> str:
        if lock:
            # Keep repository disconnect/replacement ordered after confirmation.
            # Refresh any previously loaded ORM instance under the same lock.
            workspace = await self.session.scalar(
                select(Workspace)
                .where(Workspace.id == self.workspace_id)
                # NO KEY UPDATE fences settings without blocking child inserts.
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
            if workspace is None:
                raise TracecatNotFoundError("Workspace not found")
        else:
            workspace = await self._workspace()
        settings = workspace.settings or {}
        return fingerprint(
            {
                "provider": settings.get("git_provider")
                or self._mapping_provider.value,
                "url": settings.get("git_repo_url"),
            }
        )

    async def secret_store_fingerprint(
        self, snapshot: WorkspaceRemoteSnapshot
    ) -> str | None:
        """Bind reviewed external secret references to their effective stores."""
        names = {
            spec.store
            for spec in snapshot.spec.secret_metadata.values()
            if is_external_source(spec.source) and spec.store
        }
        if not names:
            return None
        stores = await SecretReferencesService(
            session=self.session, role=self.role
        ).list_all_authorized_stores()
        # Only referenced stores matter. Hash configuration privately; neither
        # credentials nor organization-wide store metadata belong in previews.
        return fingerprint(
            {
                store.name: {
                    "id": str(store.id),
                    "provider": store.provider,
                    "enabled": store.enabled,
                    "config": store.config,
                }
                for store in stores
                if store.name in names
            }
        )

    async def catalog_target_fingerprint(
        self, snapshot: WorkspaceRemoteSnapshot, *, lock: bool = False
    ) -> str | None:
        """Bind selected models to their effective workspace access and identity."""
        state = await catalog_target_state(self, snapshot, lock=lock)
        return fingerprint(state) if state is not None else None

    async def mcp_target_fingerprint(
        self, snapshot: WorkspaceRemoteSnapshot, *, lock: bool = False
    ) -> str | None:
        """Bind resolved preset/action references to the reviewed local servers."""
        references = [
            ref
            for preset in snapshot.spec.agent_presets.values()
            for ref in preset.mcp_integrations
        ]
        for workflow in snapshot.spec.workflows.values():
            for action in workflow.definition.actions:
                if action.action not in {
                    PlatformAction.AI_AGENT,
                    PlatformAction.AI_ACTION,
                }:
                    continue
                refs = action.args.get("mcp_integrations")
                if isinstance(refs, list):
                    references.extend(ref for ref in refs if isinstance(ref, str))
        ids: set[uuid.UUID] = set()
        for ref in references:
            try:
                ids.add(uuid.UUID(ref))
            except ValueError:
                # Correlation leaves expressions/dynamic references unchanged.
                continue
        if not ids:
            return None
        # Select no credential columns or OAuth relationship. The resulting hash
        # is private artifact metadata, not part of the public preview.
        stmt = (
            select(
                MCPIntegration.id.cast(String),
                MCPIntegration.slug,
                MCPIntegration.name,
                MCPIntegration.server_type,
                MCPIntegration.auth_type,
                MCPIntegration.server_uri,
                MCPIntegration.stdio_command,
                MCPIntegration.stdio_args,
                MCPIntegration.oauth_integration_id.cast(String),
            )
            .where(
                MCPIntegration.workspace_id == self.workspace_id,
                MCPIntegration.id.in_(ids),
            )
            .order_by(MCPIntegration.id)
        )
        if lock:
            # Hold selected rows through import so a concurrent delete/update
            # cannot invalidate them between this check and the resource commit.
            stmt = stmt.with_for_update(of=MCPIntegration)
        rows = (await self.session.execute(stmt)).tuples().all()
        return fingerprint([list(row) for row in rows])

    async def _write_mapping_targets(
        self, targets: Sequence[SyncMappingTarget]
    ) -> None:
        """Insert new mappings and record this push's path on existing ones.

        An existing mapping is never re-pointed: one whose source id or local
        row is already claimed by another identity keeps its identity. Only a
        row with the same source id and local row gets its path refreshed.

        This takes two statements because the table has two unique
        constraints (source id, and local row). ``ON CONFLICT DO UPDATE`` can
        target only one of them, so a conflict on the other would fail.

        Synchronous pushes use ``WorkspaceSyncService._upsert_mappings``,
        which does re-point, because they project and write in one step.
        """
        for offset in range(0, len(targets), 500):
            batch = targets[offset : offset + 500]
            await self.session.execute(
                insert(WorkspaceSyncResourceMapping)
                .values(
                    [
                        {
                            "workspace_id": self.workspace_id,
                            "provider": self._mapping_provider_value,
                            "resource_type": target.resource_type,
                            "source_id": target.source_id,
                            "source_path": target.source_path,
                            "local_id": target.local_id,
                        }
                        for target in batch
                    ]
                )
                .on_conflict_do_nothing()
            )
            # Refresh the path of rows whose whole identity matches a target.
            rows = values(
                column("resource_type", String),
                column("source_id", String),
                column("local_id", Uuid),
                column("source_path", String),
                name="refreshed",
            ).data(
                [
                    (
                        target.resource_type,
                        target.source_id,
                        target.local_id,
                        target.source_path,
                    )
                    for target in batch
                ]
            )
            await self.session.execute(
                update(WorkspaceSyncResourceMapping)
                .where(
                    WorkspaceSyncResourceMapping.workspace_id == self.workspace_id,
                    WorkspaceSyncResourceMapping.provider
                    == self._mapping_provider_value,
                    WorkspaceSyncResourceMapping.resource_type == rows.c.resource_type,
                    WorkspaceSyncResourceMapping.source_id == rows.c.source_id,
                    WorkspaceSyncResourceMapping.local_id == rows.c.local_id,
                    WorkspaceSyncResourceMapping.source_path.is_distinct_from(
                        rows.c.source_path
                    ),
                )
                .values(source_path=rows.c.source_path)
                .execution_options(synchronize_session=False)
            )

    async def local_fingerprint(
        self,
        inputs: SyncOperationCreate,
        *,
        projection: WorkspaceProjection | None = None,
        package_include: str | None = None,
    ) -> str:
        """Hash the local state a reviewed operation depends on.

        ``package_include`` is the include file a package-mode push was
        prepared with, so the recomputed projection selects the same package.
        """
        if projection is None and inputs.push:
            push = await self.project_push(
                resources=inputs.push.resources,
                include_schedules=inputs.push.include_schedules,
                package_include=inputs.push.package_include,
                remote_include=include_reader(package_include),
                create_missing_mappings=False,
            )
            projection = push.projection
        elif projection is None:
            projection = await self.project_workspace(
                include_schedules=bool(inputs.pull and inputs.pull.sync_schedules),
                create_missing_mappings=False,
            )
        mapping_identities = sorted(
            (
                target.resource_type,
                target.source_id,
                target.source_path,
                str(target.local_id),
            )
            for target in projection.mapping_targets
        )
        if inputs.push:
            return fingerprint(
                {"files": projection.files, "mappings": mapping_identities}
            )
        # Exported workflows prefer published definitions. Pull also replaces the
        # editable graph, including drafts that cannot yet be compiled as DSL.
        workflows: list[JsonValue] = list(
            await self.session.scalars(
                select(
                    func.jsonb_build_object(
                        "id",
                        Workflow.id,
                        "title",
                        Workflow.title,
                        "description",
                        Workflow.description,
                        "expects",
                        Workflow.expects,
                        "expects_order",
                        Workflow.expects_order,
                        "returns",
                        Workflow.returns,
                        "config",
                        Workflow.config,
                        "error_handler",
                        Workflow.error_handler,
                        "alias",
                        Workflow.alias,
                        "version",
                        Workflow.version,
                        "folder_id",
                        Workflow.folder_id,
                    )
                )
                .where(Workflow.workspace_id == self.workspace_id)
                .order_by(Workflow.id)
            )
        )
        actions: list[JsonValue] = list(
            await self.session.scalars(
                select(
                    func.jsonb_build_object(
                        "id",
                        Action.id,
                        "workflow_id",
                        Action.workflow_id,
                        "type",
                        Action.type,
                        "title",
                        Action.title,
                        "description",
                        Action.description,
                        "status",
                        Action.status,
                        "inputs",
                        Action.inputs,
                        "control_flow",
                        Action.control_flow,
                        "is_interactive",
                        Action.is_interactive,
                        "interaction",
                        Action.interaction,
                        "environment",
                        Action.environment,
                        "upstream_edges",
                        Action.upstream_edges,
                        "locked_execution_id",
                        Action.locked_execution_id,
                        "position_x",
                        Action.position_x,
                        "position_y",
                        Action.position_y,
                    )
                )
                .where(Action.workspace_id == self.workspace_id)
                .order_by(Action.id)
            )
        )
        # Viewport, trigger position, graph version, and audit timestamps are
        # editor metadata preserved by import, not part of the reviewed draft.
        return fingerprint(
            {
                "files": projection.files,
                "mappings": mapping_identities,
                "workflows": workflows,
                "actions": actions,
            }
        )

    async def fetch_remote(
        self, inputs: SyncOperationCreate, *, release_read_session: bool = False
    ) -> FetchedSync:
        """Fetch immutable Git contents before taking a local database snapshot."""
        await self.require_entitlement(Entitlement.GIT_SYNC)
        self._require_sync_operation_scope()
        repository_fingerprint = await self.repository_fingerprint()
        url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        if isinstance(transport, BaseWorkspaceSyncTransport):
            transport.release_read_session = release_read_session
        target_exists = True
        if params := inputs.push:
            self._require_push_scope()
            self._validate_export_params(params)
            target_exists = await transport.branch_exists(url=url, branch=params.branch)
            compare_ref = (
                params.branch
                if target_exists
                else params.pr_base_branch or inputs.compare_ref or url.ref
            )
            if not compare_ref:
                branches = await transport.list_branches(url=url, limit=10000)
                compare_ref = next(
                    (branch.name for branch in branches if branch.is_default), None
                )
            if not compare_ref:
                raise TracecatValidationError("Select a base branch before previewing")
            remote = await transport.read_files(
                url=url, ref=compare_ref, ref_kind="branch"
            )
        else:
            if inputs.pull is None:
                raise TracecatValidationError("Missing pull inputs")
            self._require_pull_scope()
            remote = await transport.read_files(
                url=url, ref=inputs.pull.commit_sha, ref_kind="commit"
            )
            compare_ref = inputs.compare_ref or inputs.pull.commit_sha
        return FetchedSync(remote, repository_fingerprint, compare_ref, target_exists)

    async def prepare(
        self, inputs: SyncOperationCreate, *, fetched: FetchedSync | None = None
    ) -> PreparedSync:
        """Validate remote bytes against one coherent local database snapshot."""
        fetched = fetched or await self.fetch_remote(inputs)
        await self.require_entitlement(Entitlement.GIT_SYNC)
        self._require_sync_operation_scope()
        repository_fingerprint = await self.repository_fingerprint()
        if repository_fingerprint != fetched.repository_fingerprint:
            raise StaleSyncPreviewError("Repository settings changed during fetch")
        remote = fetched.remote
        if params := inputs.push:
            self._require_push_scope()
            self._validate_export_params(params)
            push = await self.project_push(
                resources=params.resources,
                include_schedules=params.include_schedules,
                package_include=params.package_include,
                remote_include=include_reader(
                    remote.files.get(PACKAGE_INCLUDE_FILENAME)
                ),
                create_missing_mappings=False,
                base=remote,
            )
            projection = push.projection
            roots = list(push.delete_roots)
            preview = WorkspaceSyncExportPreview(
                resource_counts=projection.spec.resource_count_map(),
                files=sorted(projection.files),
                resources=_preview_resources_from_spec(
                    projection.spec, paths=projection.paths
                ),
                resource_diffs=self._resource_diffs_for_export(
                    projection, remote, delete_missing_paths_under=roots
                ),
            )
            return PreparedSync(
                projection=projection,
                preview=preview,
                # Fingerprint local state only: the bundle entries the push
                # keeps from the branch are guarded by ``compare_sha``.
                workspace_fingerprint=await self.local_fingerprint(
                    inputs, projection=push.local_projection
                ),
                repository_fingerprint=repository_fingerprint,
                compare_ref=fetched.compare_ref,
                compare_sha=remote.commit_sha,
                target_exists=fetched.target_exists,
                delete_roots=roots,
                package_include=push.package_include,
            )
        params = inputs.pull
        if params is None:
            raise TracecatValidationError("Missing pull inputs")
        self._require_pull_scope()
        snapshot, diagnostics = await self.parse_files(
            remote.files,
            commit_sha=remote.commit_sha,
            tree_sha=remote.tree_sha,
            blob_paths=remote.blob_paths,
        )
        prepared = await self.prepare_pull_preview(
            snapshot,
            sync_schedules=params.sync_schedules,
            parse_diagnostics=diagnostics,
            requested_catalog_mappings={
                mapping.source_catalog_id: mapping.target_catalog_id
                for mapping in params.catalog_mappings
            },
            requested_mcp_integration_mappings={
                mapping.source_mcp_integration_id: mapping.target_mcp_integration_id
                for mapping in params.mcp_integration_mappings
            },
            requested_secret_store_mappings={
                mapping.source_store: mapping.target_store_id
                for mapping in params.secret_store_mappings
            },
        )
        preview = prepared.preview
        if isinstance(preview, PullResult):
            preview = durable_pull_preview(preview)
        return PreparedSync(
            snapshot=prepared.snapshot,
            catalog_target_fingerprint=await self.catalog_target_fingerprint(
                prepared.snapshot
            ),
            mcp_target_fingerprint=await self.mcp_target_fingerprint(prepared.snapshot),
            secret_store_fingerprint=await self.secret_store_fingerprint(
                prepared.snapshot
            ),
            preview=preview,
            workspace_fingerprint=await self.local_fingerprint(inputs),
            repository_fingerprint=repository_fingerprint,
            compare_ref=fetched.compare_ref,
            compare_sha=remote.commit_sha,
        )

    async def apply(
        self,
        inputs: SyncOperationCreate,
        prepared: PreparedSync,
        operation_id: uuid.UUID,
        *,
        push_overrides: SyncPushApplyOverrides | None = None,
    ) -> SyncPushResult | PullResult:
        """Apply exactly the reviewed state within the caller's transaction."""
        await self.require_entitlement(Entitlement.GIT_SYNC)
        effective_inputs = inputs
        if push_overrides is not None:
            if inputs.push is None:
                raise TracecatValidationError(
                    "Push overrides are only valid for push operations"
                )
            updates = push_overrides.model_dump(exclude_none=True)
            if updates:
                effective_inputs = inputs.model_copy(
                    update={"push": inputs.push.model_copy(update=updates)}
                )
        if effective_inputs.pull and (
            not isinstance(prepared.preview, PullResult) or not prepared.preview.success
        ):
            raise TracecatValidationError("Pull preview failed; create a new preview")
        if (
            await self.repository_fingerprint(lock=True)
            != prepared.repository_fingerprint
        ):
            raise StaleSyncPreviewError("Repository settings changed; preview again")
        if params := effective_inputs.push:
            if (
                inputs.push is not None
                and prepared.target_exists
                and params.branch != inputs.push.branch
            ):
                raise StaleSyncPreviewError("Target branch changed; preview again")
            self._validate_export_params(params)
        url = await self._workspace_git_url()
        transport = self._transport_for_provider()
        # Never wait on a repository lock inside an established snapshot.
        # A contended repository gets a fresh transaction on the activity retry.
        if not await try_pg_advisory_xact_lock(
            self.session,
            lock_key(
                f"git-sync/{url.host}/{url.org}/{url.repo}/{effective_inputs.push.branch if effective_inputs.push else prepared.compare_ref}"
            ),
        ):
            raise RuntimeError("Repository sync is already in progress")
        if params := effective_inputs.push:
            projection = prepared.projection
            if projection is None:
                raise StaleSyncPreviewError("Missing prepared projection")
            self._require_push_scope()
            self._enforce_required_scopes(
                sorted(
                    _export_read_scopes_for_projection(
                        projection, prepared.delete_roots
                    )
                )
            )
            await self._require_spec_entitlements(projection.spec)
            target_exists = await transport.branch_exists(url=url, branch=params.branch)
            if prepared.target_exists and not target_exists:
                raise StaleSyncPreviewError(
                    "Target branch was deleted; create a new preview"
                )
            remote = await transport.read_files(
                url=url,
                ref=params.branch if target_exists else prepared.compare_ref,
                ref_kind="branch",
            )
            remote_paths = remote.blob_paths or frozenset(remote.files)
            changed_files = any(
                remote.files.get(path) != content
                for path, content in projection.files.items()
            )
            stale_files = any(
                path not in projection.files
                and any(
                    path == root.rstrip("/") or path.startswith(root.rstrip("/") + "/")
                    for root in prepared.delete_roots
                )
                for path in remote_paths
            )
            # A matching tree alone is insufficient: an unrelated writer
            # may have changed other files. Recover only this operation's
            # marked commit, with the exact expected managed contents.
            recovered_sha: str | None = None
            if remote.commit_sha != prepared.compare_sha or (
                target_exists and not prepared.target_exists
            ):
                if changed_files or stale_files or not target_exists:
                    raise StaleSyncPreviewError("Target branch changed; preview again")
                commits = await transport.list_commits(
                    url=url, branch=params.branch, limit=100
                )
                expected_message = sync_commit_message(
                    params.message.strip(), operation_id
                )
                if not commits or commits[0].sha != remote.commit_sha:
                    raise StaleSyncPreviewError("Target branch changed; preview again")
                # A later unrelated commit may follow a write whose response
                # was lost. Bound the search and retain the operation's own SHA.
                recovered_sha = next(
                    (
                        commit.sha
                        for commit in commits
                        if commit.message.rstrip() == expected_message
                    ),
                    None,
                )
                if recovered_sha is None:
                    raise StaleSyncPreviewError("Target branch changed; preview again")
            else:
                # The source guard applies only before a new Git write. A
                # verified operation-marked commit already contains the reviewed
                # bytes; recovery only needs to finish its PR and receipt.
                if (
                    await self.local_fingerprint(
                        inputs, package_include=prepared.package_include
                    )
                    != prepared.workspace_fingerprint
                ):
                    raise StaleSyncPreviewError("Workspace changed; preview again")
            # Retain reviewed identities across renames, but never resurrect a
            # deleted resource's mapping while recovering a committed write.
            mapping_targets = projection.mapping_targets
            if recovered_sha is not None:
                mapping_targets = await surviving_mapping_targets(self, mapping_targets)
            await self._write_mapping_targets(mapping_targets)
            commit = await transport.write_files(
                url=url,
                files=projection.files,
                message=params.message,
                branch=params.branch,
                create_pr=params.create_pr,
                pr_base_branch=params.pr_base_branch,
                branch_start_ref=prepared.compare_ref,
                expected_commit_sha=remote.commit_sha,
                operation_id=operation_id,
                delete_missing_paths_under=prepared.delete_roots,
            )
            if recovered_sha is not None:
                # The transport may report a no-op while recovering the PR.
                # This operation already committed the reviewed contents.
                commit = replace(
                    commit,
                    status=PushStatus.COMMITTED,
                    sha=recovered_sha,
                    message=params.message,
                )
            result = SyncPushResult(commit=commit)
            return result
        else:
            snapshot = prepared.snapshot
            params = inputs.pull
            if snapshot is None or params is None:
                raise StaleSyncPreviewError("Missing prepared snapshot")
            # The preview filtered out managed resources in another
            # transaction. Check again under the ownership lock, held until
            # this import commits, so a rollout cannot claim one in between.
            if (await self._skip_managed_incoming(snapshot))[1]:
                raise StaleSyncPreviewError("Managed resources changed; preview again")
            # The preview left out event sources this workspace couldn't
            # create; one it kept may have become uncreatable since.
            if (await self._skip_unavailable_sources(snapshot))[1]:
                raise StaleSyncPreviewError(
                    "Object storage triggers are no longer available; preview again"
                )
            if (
                await self.secret_store_fingerprint(snapshot)
                != prepared.secret_store_fingerprint
            ):
                raise StaleSyncPreviewError("Secret stores changed; preview again")
            if (
                await self.catalog_target_fingerprint(snapshot, lock=True)
                != prepared.catalog_target_fingerprint
            ):
                raise StaleSyncPreviewError(
                    "Selected catalog models changed; preview again"
                )
            if (
                await self.mcp_target_fingerprint(snapshot, lock=True)
                != prepared.mcp_target_fingerprint
            ):
                raise StaleSyncPreviewError(
                    "Selected MCP integrations changed; preview again"
                )
            projection = await self.project_workspace(
                include_schedules=params.sync_schedules,
                create_missing_mappings=False,
            )
            if (
                await self.local_fingerprint(inputs, projection=projection)
                != prepared.workspace_fingerprint
            ):
                raise StaleSyncPreviewError("Workspace changed; preview again")
            # Immutable commit selections need no second download. For
            # a branch selection, resolve its head without loading blobs.
            if prepared.compare_ref != prepared.compare_sha:
                commits = await transport.list_commits(
                    url=url, branch=prepared.compare_ref, limit=1
                )
                if not commits or commits[0].sha != prepared.compare_sha:
                    raise StaleSyncPreviewError("Source branch changed; preview again")
            self._require_pull_scope()
            self._require_pull_scopes(snapshot.spec, dry_run=False)
            await self._require_spec_entitlements(snapshot.spec)
            result = await self.import_prepared_snapshot(
                snapshot,
                sync_schedules=params.sync_schedules,
                mapping_targets=projection.mapping_targets,
                changed_resources=set(
                    first_diff_per_resource(prepared.preview.resource_diffs or [])
                )
                | {("workflow", source_id) for source_id in snapshot.spec.workflows},
            )
            if not result.success:
                raise ApplicationError(
                    "Database import failed and was rolled back",
                    non_retryable=True,
                )
            # Non-blocking problems (skipped trigger bindings) come from the
            # reviewed preview; the apply does not recompute them.
            if isinstance(prepared.preview, PullResult) and prepared.preview.warnings:
                result = replace(result, warnings=prepared.preview.warnings)
            return result


def durable_pull_preview(preview: PullResult) -> PullResult:
    """Keep only the warnings the durable apply acts on.

    The durable apply writes only changed resources: a skipped binding on an
    unchanged trigger, or the AWS step of an unchanged event source, changes
    nothing, so it is not listed. Resources the pull skips entirely are
    always listed.
    """
    if not preview.warnings:
        return preview
    changed = first_diff_per_resource(preview.resource_diffs or [])
    return replace(
        preview,
        warnings=[
            warning
            for warning in preview.warnings
            if (key := _written_resource(warning)) is None or key in changed
        ],
    )


def _written_resource(warning: PullDiagnostic) -> tuple[str, str] | None:
    """The resource whose write a warning is about, or ``None`` if the
    warning holds whether or not anything is written."""
    match warning.details:
        case {"code": "trigger_binding_target_not_found", "trigger": str(trigger)}:
            return (SyncResourceType.TRIGGER.value, trigger)
        case {"code": "event_source_setup_required", "event_source": str(source)}:
            return (SyncResourceType.EVENT_SOURCE.value, source)
        case _:
            return None


def preview_summary(prepared: PreparedSync) -> SyncPreviewSummary:
    """Keep polling responses small; pages and file diffs have separate endpoints."""
    preview = prepared.preview
    diff_count = len(preview.resource_diffs or [])
    if isinstance(preview, WorkspaceSyncExportPreview):
        data = preview.model_copy(
            update={"files": [], "resources": [], "resource_diffs": []}
        ).model_dump(mode="json")
    else:
        data = TypeAdapter(PullResult).dump_python(
            replace(preview, files=None, resources=None, resource_diffs=None),
            mode="json",
        )
    spec = (
        prepared.projection.spec
        if prepared.projection
        else prepared.snapshot.spec
        if prepared.snapshot
        else None
    )
    read_scopes = _export_read_scopes_for_spec(spec) if spec else set()
    if prepared.projection:
        read_scopes = _export_read_scopes_for_projection(
            prepared.projection, prepared.delete_roots
        )
    return {
        "preview": data,
        "diff_count": diff_count,
        "read_scopes": sorted(read_scopes),
        "write_scopes": sorted(_pull_scopes_for_spec(spec, dry_run=False))
        if prepared.snapshot is not None and spec is not None
        else [],
    }
