"""Compute the content pack's status and deliver it as managed resources."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import Any, Literal

import httpx
from pydantic import ValidationError
from sqlalchemy import delete, exists, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from temporalio.service import RPCError, RPCStatusCode

from tracecat import config
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.default_model import resolve_org_default_model
from tracecat.agent.preset.types import SkillBindingSpec
from tracecat.agent.provider_key import resolution
from tracecat.agent.provider_key.types import CredentialChecks
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes
from tracecat.content_pack.connection_test import run_connection_test
from tracecat.content_pack.evaluate import evaluate_content_pack
from tracecat.content_pack.facts import ContentPackFactsService
from tracecat.content_pack.flag import content_pack_enabled
from tracecat.content_pack.manifest import (
    load_knowledge_entry_spec,
    load_manifest,
    load_response_action_spec,
)
from tracecat.content_pack.schemas import (
    ConnectionTestOutcome,
    ConnectionTestRead,
    ConnectionTestRequest,
    ContentPackRead,
    InstallStatusRead,
    ModelStatusRead,
    StoredConnectionTest,
    WorkflowScheduleStatusRead,
)
from tracecat.content_pack.snapshot import (
    build_content_pack_snapshot,
    content_pack_writer_role,
)
from tracecat.content_pack.types import (
    CONTENT_PACK_SOURCE_ID_PREFIX,
    ConnectionStatus,
    ContentPackErrorCode,
    ContentPackManifest,
    ModelUnavailableReason,
    OAuthAuth,
    PackVersion,
    WorkflowScheduleStatus,
    content_pack_identity_from_source_id,
    content_pack_source_id,
    is_newer_version,
    parse_pack_version,
)
from tracecat.db.engine import (
    get_async_session_bypass_rls_context_manager,
    get_async_session_tenant_context_manager,
)
from tracecat.db.models import (
    AgentPreset,
    AgentPresetSkill,
    KnowledgeEntry,
    ManagedPresetSkillBinding,
    ManagedResource,
    ManagedTarget,
    ResponseAction,
    Schedule,
    Skill,
    SkillVersion,
    Table,
    Workflow,
    Workspace,
    WorkspaceSyncResourceMapping,
)
from tracecat.db.session_events import AfterCommitQueue
from tracecat.db.soft_delete import with_deleted
from tracecat.db.tenant_rls import RLS_BYPASS_ON, RLS_BYPASS_VAR
from tracecat.exceptions import (
    AgentProviderCredentialsNotFoundError,
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.knowledge.enums import KnowledgeSource, KnowledgeStatus
from tracecat.logger import logger
from tracecat.managed_resources.audit import audit_managed_event
from tracecat.managed_resources.guard import (
    hold_ownership_lock,
    managed_write_bypass,
)
from tracecat.managed_resources.identities import workspace_identities
from tracecat.managed_resources.presets import preserve_customer_skill_bindings
from tracecat.service import BaseWorkspaceService
from tracecat.workflow.schedules import bridge as schedules_bridge
from tracecat.workflow.schedules.schemas import ScheduleCreate
from tracecat.workflow.schedules.service import WorkflowSchedulesService
from tracecat.workspace_sync.adapters.base import CONTENT_PACK_MAPPING_NAMESPACE
from tracecat.workspace_sync.enums import SyncResourceType, VcsProvider
from tracecat.workspace_sync.schemas import (
    WorkflowResourceSpec,
    WorkspaceRemoteSnapshot,
)
from tracecat.workspace_sync.service import WorkspaceSyncService

_PACK_RESOURCE_TYPES: tuple[SyncResourceType, ...] = (
    SyncResourceType.SKILL,
    SyncResourceType.AGENT_PRESET,
    SyncResourceType.WORKFLOW,
    SyncResourceType.RESPONSE_ACTION,
    SyncResourceType.TABLE,
)
_LAST_TESTS_SETTINGS_KEY = "content_pack_last_tests"

_IS_PACK_ROW = ManagedResource.source_id.startswith(CONTENT_PACK_SOURCE_ID_PREFIX)
"""Selects ``managed_resource`` rows owned by the content pack."""

type _ApplyTrigger = Literal["startup", "install"]


class ContentPackDisabledError(TracecatAuthorizationError):
    """The content pack is unavailable because it is not shipped in this deployment."""


class ContentPackService(BaseWorkspaceService):
    """Compute and install the content pack for one workspace."""

    service_name = "content_pack"

    @property
    def manifest(self) -> ContentPackManifest:
        return load_manifest()

    # === Status ===

    async def get_status(self) -> ContentPackRead:
        """Compute every status in the content pack for this workspace.

        Raises:
            ContentPackDisabledError: When the pack is unavailable on this deployment.
        """
        if not content_pack_enabled():
            raise ContentPackDisabledError(
                "The built-in content pack is not available on this deployment.",
                detail={"code": ContentPackErrorCode.DISABLED.value},
            )
        facts = await ContentPackFactsService(
            self.session, role=self.role
        ).connection_facts()
        install = await self.install_status()
        agent_bound_skills = await self._existing_agent_skill_names(install.agent_ids)
        workflow_schedules = await self._workflow_schedules_by_alias(
            install.workflow_ids
        )
        pack = evaluate_content_pack(
            self.manifest,
            facts,
            model=await self.model_status(),
            install=install,
            agent_bound_skills=agent_bound_skills,
            workflow_schedules=workflow_schedules,
        )
        last_tests = await self._load_last_tests()
        fingerprints = await self._connection_fingerprints()
        for connection in pack.connections:
            if connection.status == ConnectionStatus.NOT_CONNECTED:
                continue
            stored = last_tests.get(connection.id)
            # A test only describes the credentials it ran against.
            if stored is not None and stored.fingerprint == fingerprints.get(
                connection.id
            ):
                connection.last_test = stored.result
        return pack

    async def test_connection(
        self,
        connection_id: str,
        request: ConnectionTestRequest | None = None,
        *,
        client_factory: Callable[[str], httpx.AsyncClient] | None = None,
    ) -> ConnectionTestRead:
        """Run one advisory read probe for ``connection_id`` and optionally record it."""
        if not content_pack_enabled():
            raise ContentPackDisabledError(
                "Built-in content pack connection testing is not available on "
                "this deployment."
            )
        connection = next(
            (c for c in self.manifest.connections if c.id == connection_id),
            None,
        )
        if connection is None:
            raise TracecatNotFoundError(
                f"Unknown content pack connection: {connection_id}"
            )
        if (
            request is not None
            and request.auth_id is not None
            and any(
                isinstance(auth, OAuthAuth) and auth.id == request.auth_id
                for auth in connection.auth
            )
        ):
            check_scopes(self.role, "integration:update")
        should_persist = request is None or request.persist
        fingerprint = None
        if should_persist and self.session is not None:
            fingerprint = (await self._connection_fingerprints()).get(connection_id)
        result = await run_connection_test(
            self.session,
            role=self.role,
            connection=connection,
            request=request,
            client_factory=client_factory,
        )
        if (
            should_persist
            and result.outcome != ConnectionTestOutcome.NOT_CONFIGURED
            and self.session is not None
            and fingerprint is not None
        ):
            await self._save_last_test(connection_id, result, fingerprint)
        return result

    async def _connection_fingerprints(self) -> dict[str, str]:
        return await ContentPackFactsService(
            self.session, role=self.role
        ).connection_fingerprints()

    async def _load_last_tests(self) -> dict[str, StoredConnectionTest]:
        """Return each stored test with the connection fingerprint it ran against."""
        if self.session is None:
            return {}
        workspace = await self._load_workspace()
        if workspace is None or not isinstance(workspace.settings, dict):
            return {}
        raw = workspace.settings.get(_LAST_TESTS_SETTINGS_KEY)
        if not isinstance(raw, dict):
            return {}
        parsed: dict[str, StoredConnectionTest] = {}
        for connection_id, entry in raw.items():
            try:
                parsed[str(connection_id)] = StoredConnectionTest.model_validate(entry)
            except ValidationError:
                continue
        return parsed

    async def _save_last_test(
        self, connection_id: str, result: ConnectionTestRead, fingerprint: str
    ) -> None:
        workspace = await self.session.scalar(
            select(Workspace)
            .where(Workspace.id == self.workspace_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if workspace is None:
            return
        settings: dict[str, Any] = dict(workspace.settings or {})
        existing = settings.get(_LAST_TESTS_SETTINGS_KEY)
        last_tests: dict[str, Any] = (
            dict(existing) if isinstance(existing, dict) else {}
        )
        last_tests[connection_id] = StoredConnectionTest(
            result=result, fingerprint=fingerprint
        ).model_dump(mode="json")
        settings[_LAST_TESTS_SETTINGS_KEY] = last_tests
        await self.session.execute(
            update(Workspace)
            .where(Workspace.id == self.workspace_id)
            .values(settings=settings)
        )
        await self.session.commit()

    async def model_status(self) -> ModelStatusRead:
        """Check that builtin agents can use the organization's default model.

        Three checks: the organization has a default, it is enabled for this
        workspace, and its provider has credentials.
        """
        org_default = await resolve_org_default_model(
            self.session, self.organization_id
        )
        if org_default is None:
            return ModelStatusRead(
                ready=False, reason=ModelUnavailableReason.NO_DEFAULT
            )
        models = await AgentModelAccessService(
            self.session, role=self.role
        ).list_workspace_models(self.workspace_id)
        reason: ModelUnavailableReason | None = None
        if models.default_catalog_id is None:
            reason = ModelUnavailableReason.NOT_ENABLED
        else:
            try:
                # Builtin agents bind no preset key.
                await resolution.resolve_provider_credentials(
                    self.session,
                    role=self.role,
                    provider=None,
                    preset_id=None,
                    catalog_id=models.default_catalog_id,
                    checks=CredentialChecks(),
                )
            except AgentProviderCredentialsNotFoundError:
                reason = ModelUnavailableReason.NO_CREDENTIALS
        return ModelStatusRead(
            ready=reason is None,
            reason=reason,
            model_name=org_default.model_name,
            model_provider=org_default.model_provider,
        )

    async def install_status(self) -> InstallStatusRead:
        """Report installed managed content-pack rows and version."""
        manifest = self.manifest
        managed_rows = await self._content_pack_managed_rows()
        live_identities = await workspace_identities(
            self.session,
            self.workspace_id,
            resource_types=_PACK_RESOURCE_TYPES,
        )
        live_ids_by_type: dict[str, set[uuid.UUID]] = {}
        for (resource_type, _identity), local_id in live_identities.items():
            live_ids_by_type.setdefault(resource_type, set()).add(local_id)

        manifest_skills = {skill.slug for skill in manifest.skills}
        manifest_agents = {agent.slug for agent in manifest.agents}
        manifest_workflows = {workflow.alias for workflow in manifest.workflows}
        manifest_response_actions = {
            response_action.ref for response_action in manifest.response_actions
        }
        manifest_tables = {table.name for table in manifest.tables}

        skill_ids: dict[str, uuid.UUID] = {}
        agent_ids: dict[str, uuid.UUID] = {}
        workflow_ids: dict[str, uuid.UUID] = {}
        response_action_ids: dict[str, uuid.UUID] = {}
        table_ids: dict[str, uuid.UUID] = {}
        for row in managed_rows:
            identity = content_pack_identity_from_source_id(row.source_id)
            if identity is None:
                continue
            if row.local_id not in live_ids_by_type.get(row.resource_type, ()):
                continue
            if (
                row.resource_type == SyncResourceType.SKILL.value
                and identity in manifest_skills
            ):
                skill_ids[identity] = row.local_id
            elif (
                row.resource_type == SyncResourceType.AGENT_PRESET.value
                and identity in manifest_agents
            ):
                agent_ids[identity] = row.local_id
            elif (
                row.resource_type == SyncResourceType.WORKFLOW.value
                and identity in manifest_workflows
            ):
                workflow_ids[identity] = row.local_id
            elif (
                row.resource_type == SyncResourceType.RESPONSE_ACTION.value
                and identity in manifest_response_actions
            ):
                response_action_ids[identity] = row.local_id
            elif (
                row.resource_type == SyncResourceType.TABLE.value
                and identity in manifest_tables
            ):
                table_ids[identity] = row.local_id

        knowledge_entry_ids = await self._builtin_knowledge_entry_ids(manifest)
        installed = (
            len(skill_ids) == len(manifest.skills)
            and len(agent_ids) == len(manifest.agents)
            and len(workflow_ids) == len(manifest.workflows)
            and len(response_action_ids) == len(manifest.response_actions)
            and len(knowledge_entry_ids) == len(manifest.knowledge)
            and len(table_ids) == len(manifest.tables)
        )
        return InstallStatusRead(
            installed=installed,
            installed_version=_min_deployed_version(managed_rows),
            available_version=manifest.version,
            has_managed_target=await self._has_managed_rollout_owner(),
            agent_ids=agent_ids,
            skill_ids=skill_ids,
            workflow_ids=workflow_ids,
            response_action_ids=response_action_ids,
            knowledge_entry_ids=knowledge_entry_ids,
            table_ids=table_ids,
        )

    async def _workflow_schedules_by_alias(
        self, workflow_ids: Mapping[str, uuid.UUID]
    ) -> dict[str, list[WorkflowScheduleStatusRead]]:
        if not workflow_ids:
            return {}
        alias_by_id = {wf_id: alias for alias, wf_id in workflow_ids.items()}
        rows = (
            await self.session.scalars(
                select(Schedule)
                .where(
                    Schedule.workspace_id == self.workspace_id,
                    Schedule.workflow_id.in_(list(alias_by_id)),
                )
                .order_by(Schedule.created_at.asc(), Schedule.id.asc())
            )
        ).all()
        grouped: dict[str, list[WorkflowScheduleStatusRead]] = {
            alias: [] for alias in workflow_ids
        }
        for schedule in rows:
            if (alias := alias_by_id.get(schedule.workflow_id)) is None:
                continue
            status = (
                WorkflowScheduleStatus.ONLINE
                if schedule.status == WorkflowScheduleStatus.ONLINE
                else WorkflowScheduleStatus.OFFLINE
            )
            grouped[alias].append(
                WorkflowScheduleStatusRead(
                    id=schedule.id,
                    status=status,
                    cron=schedule.cron,
                    every_seconds=(
                        schedule.every.total_seconds()
                        if schedule.every is not None
                        else None
                    ),
                )
            )
        return grouped

    async def _existing_agent_skill_names(
        self, agent_ids: Mapping[str, uuid.UUID]
    ) -> dict[str, frozenset[str]]:
        if not agent_ids:
            return {}
        slug_by_id = {preset_id: slug for slug, preset_id in agent_ids.items()}
        rows = (
            await self.session.execute(
                select(AgentPresetSkill.preset_id, SkillVersion.name)
                .join(Skill, Skill.id == AgentPresetSkill.skill_id)
                .join(SkillVersion, SkillVersion.id == Skill.current_version_id)
                .where(
                    AgentPresetSkill.workspace_id == self.workspace_id,
                    AgentPresetSkill.preset_id.in_(list(slug_by_id)),
                    Skill.deleted_at.is_(None),
                )
            )
        ).tuples()
        bound: dict[str, set[str]] = {slug: set() for slug in agent_ids}
        for preset_id, skill_name in rows:
            if (agent_slug := slug_by_id.get(preset_id)) is not None:
                bound[agent_slug].add(skill_name)
        return {slug: frozenset(names) for slug, names in bound.items()}

    # === Install & Upgrade Reconcile ===

    async def _load_workspace(self) -> Workspace | None:
        return await self.session.scalar(
            select(Workspace)
            .where(Workspace.id == self.workspace_id)
            .execution_options(populate_existing=True)
        )

    async def _content_pack_managed_rows(self) -> list[ManagedResource]:
        return list(
            await self.session.scalars(
                select(ManagedResource)
                .where(
                    ManagedResource.workspace_id == self.workspace_id,
                    _IS_PACK_ROW,
                )
                .execution_options(populate_existing=True)
            )
        )

    async def _has_managed_rollout_owner(self) -> bool:
        """Return True when Cloud/managed rollouts own this workspace (spec 13a)."""
        target = await self.session.scalar(
            select(ManagedTarget.id)
            .where(ManagedTarget.workspace_id == self.workspace_id)
            .limit(1)
        )
        if target is not None:
            return True
        rollout_row = await self.session.scalar(
            select(ManagedResource.id)
            .where(
                ManagedResource.workspace_id == self.workspace_id,
                ~_IS_PACK_ROW,
            )
            .limit(1)
        )
        return rollout_row is not None

    async def _has_any_workspace_resources(self) -> bool:
        """Return True if any resource exists in the workspace.

        Includes soft-deleted skills and presets so an untouched-workspace
        check never auto-installs over a workspace that already had resources.
        """
        for stmt in (
            with_deleted(
                select(Skill.id).where(Skill.workspace_id == self.workspace_id).limit(1)
            ),
            with_deleted(
                select(AgentPreset.id)
                .where(AgentPreset.workspace_id == self.workspace_id)
                .limit(1)
            ),
            select(Table.id).where(Table.workspace_id == self.workspace_id).limit(1),
            select(Workflow.id)
            .where(Workflow.workspace_id == self.workspace_id)
            .limit(1),
            select(ResponseAction.id)
            .where(ResponseAction.workspace_id == self.workspace_id)
            .limit(1),
        ):
            if (await self.session.execute(stmt)).scalar_one_or_none() is not None:
                return True
        return False

    async def _find_response_action_ref_collisions(
        self,
        manifest: ContentPackManifest,
        managed_rows: Sequence[ManagedResource],
    ) -> list[str]:
        """Find requested refs already used by non-pack response actions."""
        refs = [str(item.ref) for item in manifest.response_actions]
        if not refs:
            return []
        owned_ids = [
            row.local_id
            for row in managed_rows
            if row.resource_type == SyncResourceType.RESPONSE_ACTION.value
        ]
        stmt = select(ResponseAction.ref).where(
            ResponseAction.workspace_id == self.workspace_id,
            ResponseAction.ref.in_(refs),
        )
        if owned_ids:
            stmt = stmt.where(ResponseAction.id.not_in(owned_ids))
        return list(await self.session.scalars(stmt))

    async def auto_apply(self) -> bool:
        """Startup path: install into an untouched workspace or upgrade the pack.

        Skips workspaces owned by managed rollouts and workspaces that hold
        customer resources but no pack rows; the Install button covers those.
        """
        if await self._has_managed_rollout_owner():
            return False
        if (
            not await self._content_pack_managed_rows()
            and await self._has_any_workspace_resources()
        ):
            return False
        return await self.apply_pack(trigger="startup")

    async def install(self) -> ContentPackRead:
        """Install or upgrade the built-in content pack (the Install button)."""
        await self.apply_pack(trigger="install")
        return await self.get_status()

    async def apply_pack(self, *, trigger: _ApplyTrigger) -> bool:
        """Install or upgrade the content pack in this workspace. Idempotent.

        Holds the workspace's exclusive ownership lock until the commit, so
        concurrent applies serialize and the later one is a no-op. Never
        downgrades a newer deployed version.

        Returns:
            True when it wrote the pack, False when it was already current.

        Raises:
            ContentPackDisabledError: When the pack is unavailable on this deployment.
            TracecatConflictError: When managed rollouts own the workspace
                (spec 13a) or non-pack resources use the pack's reserved names.
            TracecatValidationError: When the pack's import fails.
        """
        if not content_pack_enabled():
            raise ContentPackDisabledError(
                "Built-in content pack installation is not available on "
                "this deployment.",
                detail={"code": ContentPackErrorCode.DISABLED.value},
            )
        await hold_ownership_lock(self.session, self.workspace_id, shared=False)
        workspace = await self._load_workspace()
        if workspace is None:
            raise TracecatNotFoundError("Workspace not found")
        if await self._has_managed_rollout_owner():
            raise TracecatConflictError(
                "This workspace is managed by Tracecat rollouts and cannot "
                "install the built-in content pack.",
                detail={"code": ContentPackErrorCode.MANAGED_WORKSPACE_CONFLICT.value},
            )
        manifest = self.manifest
        managed_rows = await self._content_pack_managed_rows()
        if _has_newer_deployed_version(managed_rows, manifest.version):
            return False
        live_identities = await workspace_identities(
            self.session,
            workspace.id,
            resource_types=_PACK_RESOURCE_TYPES,
        )
        knowledge_installed = len(
            await self._builtin_knowledge_entry_ids(manifest)
        ) == len(manifest.knowledge)
        if knowledge_installed and _is_complete_and_current_or_newer(
            manifest,
            managed_rows,
            live_identities,
            require_live_resources=trigger == "install",
        ):
            return False

        collisions = _find_collisions(manifest, managed_rows, live_identities)
        collisions.extend(
            await self._find_response_action_ref_collisions(manifest, managed_rows)
        )
        collisions.extend(await self._find_knowledge_entry_slug_collisions(manifest))
        if collisions:
            collisions = sorted(set(collisions))
            raise TracecatConflictError(
                "Cannot install built-in content pack because existing workspace "
                f"resources use reserved names: {', '.join(collisions)}. Rename or "
                "remove them (a skill's slug does not change on rename), then retry.",
                detail={"code": ContentPackErrorCode.NAME_COLLISION.value},
            )

        snapshot, content_sha = build_content_pack_snapshot(manifest)
        incoming_keys = (
            {
                (SyncResourceType.SKILL.value, source_id)
                for source_id in snapshot.spec.skills
            }
            | {
                (SyncResourceType.AGENT_PRESET.value, source_id)
                for source_id in snapshot.spec.agent_presets
            }
            | {
                (SyncResourceType.WORKFLOW.value, source_id)
                for source_id in snapshot.spec.workflows
            }
            | {
                (SyncResourceType.RESPONSE_ACTION.value, source_id)
                for source_id in snapshot.spec.response_actions
            }
            | {
                (SyncResourceType.TABLE.value, source_id)
                for source_id in snapshot.spec.tables
            }
        )
        existing_workflow_source_ids = {
            row.source_id
            for row in managed_rows
            if row.resource_type == SyncResourceType.WORKFLOW.value
        }

        await self._sync_content_pack_mappings(workspace.id, managed_rows)
        customer_bindings = await self._customer_skill_bindings(
            workspace.id, managed_rows
        )
        writer_role = content_pack_writer_role(workspace, snapshot.spec)
        sync = WorkspaceSyncService(
            self.session,
            writer_role,
            provider=VcsProvider.GITHUB,
            mapping_namespace=CONTENT_PACK_MAPPING_NAMESPACE,
        )

        with (
            managed_write_bypass(),
            preserve_customer_skill_bindings(customer_bindings),
        ):
            prepared = await sync.prepare_pull_preview(snapshot, sync_schedules=False)
            if not prepared.preview.success:
                message = (
                    "; ".join(d.message for d in prepared.preview.diagnostics)
                    or "Content pack preview failed"
                )
                raise TracecatValidationError(message)
            result = await sync.import_prepared_snapshot(
                prepared.snapshot, sync_schedules=False, commit=False
            )
            if not result.success:
                message = (
                    "; ".join(d.message for d in result.diagnostics)
                    or result.message
                    or "Content pack import failed"
                )
                raise TracecatValidationError(message)

            async with self._managed_table_rls_bypass():
                await self._record_managed(
                    workspace.id,
                    manifest.version,
                    content_sha,
                    incoming_keys,
                )
            await self._apply_knowledge(workspace.id, manifest)
            await self._sync_preset_descriptions(workspace.id, manifest)
            async with self._managed_table_rls_bypass():
                await self._record_package_skills(workspace.id, prepared.snapshot)
            # Schedule sync queues Temporal calls on AfterCommitQueue. Releasing a
            # SAVEPOINT fires after_commit, so no savepoint may close after this.
            await self._sync_workflow_schedules(
                workspace.id,
                prepared.snapshot,
                existing_workflow_source_ids=existing_workflow_source_ids,
            )
            await self.session.commit()

        await audit_managed_event(
            self.session,
            actor=None,
            resource_type="content_pack",
            action="apply",
            data={
                "version": manifest.version,
                "content_sha": content_sha,
                "trigger": trigger,
            },
            target_organization_id=workspace.organization_id,
            target_workspace_id=workspace.id,
        )
        return True

    async def _builtin_knowledge_entry_ids(
        self, manifest: ContentPackManifest
    ) -> dict[str, uuid.UUID]:
        """Return the manifest's knowledge entries that exist as built-in entries."""
        slugs = [entry.slug for entry in manifest.knowledge]
        if not slugs:
            return {}
        rows = await self.session.execute(
            select(KnowledgeEntry.slug, KnowledgeEntry.id).where(
                KnowledgeEntry.workspace_id == self.workspace_id,
                KnowledgeEntry.source == KnowledgeSource.BUILTIN.value,
                KnowledgeEntry.slug.in_(slugs),
            )
        )
        return dict(rows.tuples().all())

    async def _find_knowledge_entry_slug_collisions(
        self, manifest: ContentPackManifest
    ) -> list[str]:
        """Return manifest entry slugs that custom entries already use."""
        slugs = [entry.slug for entry in manifest.knowledge]
        if not slugs:
            return []
        rows = await self.session.scalars(
            select(KnowledgeEntry.slug).where(
                KnowledgeEntry.workspace_id == self.workspace_id,
                KnowledgeEntry.source != KnowledgeSource.BUILTIN.value,
                KnowledgeEntry.slug.in_(slugs),
            )
        )
        return list(rows.all())

    async def _apply_knowledge(
        self, workspace_id: uuid.UUID, manifest: ContentPackManifest
    ) -> None:
        """Upsert the pack's knowledge entries and archive any it dropped.

        Entries are owned through ``source=builtin`` and their slug rather than
        a ``managed_resource`` row. Built-in entries are read-only, so an
        upgrade rewrites every content field from the pack. An entry dropped
        from the manifest stays built-in and read-only, and is archived so no
        agent is shown it; putting it back in the pack makes it active again.
        """
        rows = [
            {
                "workspace_id": workspace_id,
                "slug": spec.slug,
                "title": spec.title,
                "body": spec.body,
                "kind": spec.kind.value,
                "signal": spec.signal.value,
                "entities": [
                    entity.model_dump(mode="json") for entity in spec.entities
                ],
                "alternatives": spec.alternatives,
                "classification": spec.classification.model_dump(mode="json"),
                "log_source": spec.log_source,
                "level": spec.level.value if spec.level else None,
                "valid_until": spec.valid_until,
                "source": KnowledgeSource.BUILTIN.value,
                "status": KnowledgeStatus.ACTIVE.value,
                "reference": spec.reference,
                "icon": spec.icon,
                "icon_color": spec.icon_color,
            }
            for spec in (
                load_knowledge_entry_spec(entry) for entry in manifest.knowledge
            )
        ]
        if rows:
            stmt = insert(KnowledgeEntry).values(rows)
            content_fields = [
                name
                for name in rows[0]
                if name not in ("workspace_id", "slug", "source")
            ]
            await self.session.execute(
                stmt.on_conflict_do_update(
                    constraint="uq_knowledge_entry_slug",
                    set_={
                        **{name: stmt.excluded[name] for name in content_fields},
                        "updated_at": func.now(),
                    },
                    where=KnowledgeEntry.source == KnowledgeSource.BUILTIN.value,
                )
            )
        await self.session.execute(
            update(KnowledgeEntry)
            .where(
                KnowledgeEntry.workspace_id == workspace_id,
                KnowledgeEntry.source == KnowledgeSource.BUILTIN.value,
                KnowledgeEntry.status == KnowledgeStatus.ACTIVE.value,
                KnowledgeEntry.slug.not_in([row["slug"] for row in rows]),
            )
            .values(status=KnowledgeStatus.ARCHIVED.value)
        )
        await self.session.flush()

    async def _sync_content_pack_mappings(
        self,
        workspace_id: uuid.UUID,
        managed_rows: Sequence[ManagedResource],
    ) -> None:
        """Rebuild the ``content-pack`` sync mapping namespace from ``managed_resource``."""
        await self.session.execute(
            delete(WorkspaceSyncResourceMapping).where(
                WorkspaceSyncResourceMapping.workspace_id == workspace_id,
                WorkspaceSyncResourceMapping.provider == CONTENT_PACK_MAPPING_NAMESPACE,
            )
        )
        rows = [
            {
                "workspace_id": workspace_id,
                "provider": CONTENT_PACK_MAPPING_NAMESPACE,
                "resource_type": row.resource_type,
                "source_id": row.source_id,
                "source_path": row.source_path,
                "local_id": row.local_id,
            }
            for row in managed_rows
        ]
        if rows:
            await self.session.execute(
                insert(WorkspaceSyncResourceMapping).values(rows)
            )
        await self.session.flush()

    async def _customer_skill_bindings(
        self,
        workspace_id: uuid.UUID,
        managed_rows: Sequence[ManagedResource],
    ) -> dict[uuid.UUID, list[SkillBindingSpec]]:
        """Return, per managed content-pack preset, skill bindings added by the customer."""
        preset_ids = [
            row.local_id
            for row in managed_rows
            if row.resource_type == SyncResourceType.AGENT_PRESET.value
        ]
        if not preset_ids:
            return {}
        package = set(
            (
                await self.session.execute(
                    select(
                        ManagedPresetSkillBinding.preset_id,
                        ManagedPresetSkillBinding.skill_id,
                    ).where(
                        ManagedPresetSkillBinding.workspace_id == workspace_id,
                        ManagedPresetSkillBinding.preset_id.in_(preset_ids),
                    )
                )
            )
            .tuples()
            .all()
        )
        bindings: dict[uuid.UUID, list[SkillBindingSpec]] = {}
        rows = (
            await self.session.execute(
                select(
                    AgentPresetSkill.preset_id,
                    AgentPresetSkill.skill_id,
                    AgentPresetSkill.skill_version_id,
                ).where(
                    AgentPresetSkill.workspace_id == workspace_id,
                    AgentPresetSkill.preset_id.in_(preset_ids),
                )
            )
        ).tuples()
        for preset_id, skill_id, version_id in rows:
            if (preset_id, skill_id) in package:
                continue
            bindings.setdefault(preset_id, []).append(
                SkillBindingSpec(skill_id=skill_id, skill_version_id=version_id)
            )
        return bindings

    async def _record_managed(
        self,
        workspace_id: uuid.UUID,
        version: str,
        content_sha: str,
        incoming_keys: set[tuple[str, str]],
    ) -> None:
        """Upsert content-pack ``managed_resource`` rows for imported items."""
        mappings = (
            await self.session.scalars(
                select(WorkspaceSyncResourceMapping).where(
                    WorkspaceSyncResourceMapping.workspace_id == workspace_id,
                    WorkspaceSyncResourceMapping.provider
                    == CONTENT_PACK_MAPPING_NAMESPACE,
                )
            )
        ).all()
        rows = [
            {
                "workspace_id": workspace_id,
                "resource_type": mapping.resource_type,
                "local_id": mapping.local_id,
                "source_id": mapping.source_id,
                "source_path": mapping.source_path or mapping.source_id,
                "deployed_tag": version,
                "deployed_commit_sha": content_sha,
                "deployed_at": func.now(),
                "rollout_id": None,
            }
            for mapping in mappings
            if (mapping.resource_type, mapping.source_id) in incoming_keys
        ]
        for row in rows:
            await self.session.execute(
                delete(ManagedResource).where(
                    ManagedResource.workspace_id == workspace_id,
                    _IS_PACK_ROW,
                    ManagedResource.resource_type == row["resource_type"],
                    ManagedResource.source_id == row["source_id"],
                    ManagedResource.local_id != row["local_id"],
                )
            )
        for offset in range(0, len(rows), 500):
            stmt = insert(ManagedResource).values(rows[offset : offset + 500])
            await self.session.execute(
                stmt.on_conflict_do_update(
                    constraint="uq_managed_resource_local",
                    set_={
                        "source_id": stmt.excluded.source_id,
                        "source_path": stmt.excluded.source_path,
                        "deployed_tag": stmt.excluded.deployed_tag,
                        "deployed_commit_sha": stmt.excluded.deployed_commit_sha,
                        "deployed_at": stmt.excluded.deployed_at,
                        "rollout_id": None,
                    },
                    where=_IS_PACK_ROW,
                )
            )
        # Retire items dropped from the manifest (spec item 9): never hard-delete
        # the underlying Skill/AgentPreset/Table or any detached copies, but drop
        # their ``managed_resource`` ownership row and ``content-pack`` sync
        # mapping so retired items unlock cleanly and reconcile converges in one
        # pass (no stale ``deployed_tag`` left behind to re-trigger upgrades).
        existing_rows = await self._content_pack_managed_rows()
        retired = [
            row
            for row in existing_rows
            if (row.resource_type, row.source_id) not in incoming_keys
        ]
        if retired:
            await self.session.execute(
                delete(ManagedResource).where(
                    ManagedResource.id.in_([row.id for row in retired])
                )
            )
            retired_preset_ids = [
                row.local_id
                for row in retired
                if row.resource_type == SyncResourceType.AGENT_PRESET.value
            ]
            if retired_preset_ids:
                await self.session.execute(
                    delete(ManagedPresetSkillBinding).where(
                        ManagedPresetSkillBinding.workspace_id == workspace_id,
                        ManagedPresetSkillBinding.preset_id.in_(retired_preset_ids),
                    )
                )
            for row in retired:
                await self.session.execute(
                    delete(WorkspaceSyncResourceMapping).where(
                        WorkspaceSyncResourceMapping.workspace_id == workspace_id,
                        WorkspaceSyncResourceMapping.provider
                        == CONTENT_PACK_MAPPING_NAMESPACE,
                        WorkspaceSyncResourceMapping.resource_type == row.resource_type,
                        WorkspaceSyncResourceMapping.source_id == row.source_id,
                    )
                )
        await self.session.flush()

    @contextlib.asynccontextmanager
    async def _managed_table_rls_bypass(self) -> AsyncIterator[None]:
        """Temporarily enable transaction-local RLS bypass for managed_resource writes.

        ``managed_resource`` and ``managed_preset_skill_binding`` use read-only
        tenant RLS policies so ordinary workspace requests cannot mutate them.
        This helper toggles ``app.rls_bypass`` locally for the single write
        step inside ``apply_pack`` and restores the previous value on exit.
        """
        prev = (
            await self.session.scalar(
                text("SELECT current_setting(:name, true)"),
                {"name": RLS_BYPASS_VAR},
            )
            or "off"
        )
        async with self.session.begin_nested():
            await self.session.execute(
                text("SELECT set_config(:name, :value, true)"),
                {"name": RLS_BYPASS_VAR, "value": RLS_BYPASS_ON},
            )
            yield
            await self.session.execute(
                text("SELECT set_config(:name, :value, true)"),
                {"name": RLS_BYPASS_VAR, "value": prev},
            )

    def _build_pack_schedule_role(
        self, workspace_id: uuid.UUID, spec: WorkflowResourceSpec
    ) -> Role:
        """Build the schedule-runner role with the scopes the executor checks for this workflow."""
        action_scopes = {
            f"action:{act.action}:execute" for act in spec.definition.actions
        }
        return Role(
            type="service",
            service_id="tracecat-schedule-runner",
            workspace_id=workspace_id,
            organization_id=self.organization_id,
            scopes=frozenset(
                {
                    "schedule:create",
                    "workflow:read",
                    "workflow:execute",
                    "secret:read",
                    "variable:read",
                    "integration:read",
                    # Matches the scope core.table.insert_rows needs.
                    "table:create",
                    "action:core.*:execute",
                    *action_scopes,
                }
            ),
        )

    async def _sync_workflow_schedules(
        self,
        workspace_id: uuid.UUID,
        snapshot: WorkspaceRemoteSnapshot,
        *,
        existing_workflow_source_ids: set[str],
    ) -> None:
        """Seed offline schedules for new workflows and refresh schedule roles on upgrade.

        Existing schedules keep their customer-configured status (``online``/``offline``),
        cadence, timeout, and inputs across pack upgrades; only the embedded
        ``tracecat-schedule-runner`` role is refreshed from the current workflow
        definition so newly added actions do not fail with ``ScopeDeniedError``.
        """
        if not snapshot.spec.workflows:
            return
        rows = (
            (
                await self.session.execute(
                    select(ManagedResource.source_id, ManagedResource.local_id).where(
                        ManagedResource.workspace_id == workspace_id,
                        _IS_PACK_ROW,
                        ManagedResource.resource_type
                        == SyncResourceType.WORKFLOW.value,
                        ManagedResource.source_id.in_(list(snapshot.spec.workflows)),
                    )
                )
            )
            .tuples()
            .all()
        )
        for source_id, workflow_id in rows:
            spec = snapshot.spec.workflows[source_id]
            schedule_runner_role = self._build_pack_schedule_role(workspace_id, spec)
            existing_schedule_ids = list(
                (
                    await self.session.scalars(
                        select(Schedule.id).where(
                            Schedule.workspace_id == workspace_id,
                            Schedule.workflow_id == workflow_id,
                        )
                    )
                ).all()
            )
            if source_id not in existing_workflow_source_ids:
                if existing_schedule_ids or not spec.schedules:
                    continue
                schedule_service = WorkflowSchedulesService(
                    self.session, role=schedule_runner_role
                )
                for schedule_spec in spec.schedules:
                    await schedule_service.create_schedule(
                        ScheduleCreate(
                            workflow_id=WorkflowUUID.new(workflow_id),
                            cron=schedule_spec.cron,
                            every=schedule_spec.every,
                            offset=schedule_spec.offset,
                            start_at=schedule_spec.start_at,
                            end_at=schedule_spec.end_at,
                            timeout=schedule_spec.timeout or 0,
                            status="offline",
                        ),
                        commit=False,
                    )
                continue

            for schedule_id in existing_schedule_ids:

                async def _refresh_schedule_role(
                    sid: uuid.UUID = schedule_id,
                    role_to_apply: Role = schedule_runner_role,
                ) -> None:
                    try:
                        await schedules_bridge.update_schedule_role(sid, role_to_apply)
                    except RPCError as exc:
                        if exc.status == RPCStatusCode.NOT_FOUND:
                            self.logger.warning(
                                "Temporal schedule missing while refreshing role on content-pack upgrade",
                                schedule_id=sid,
                            )
                        else:
                            self.logger.error(
                                "Could not refresh Temporal schedule role on content-pack upgrade",
                                error=str(exc),
                                schedule_id=sid,
                            )
                    except Exception as exc:
                        self.logger.error(
                            "Could not refresh Temporal schedule role on content-pack upgrade",
                            error=str(exc),
                            schedule_id=sid,
                        )

                AfterCommitQueue.of(self.session).add(_refresh_schedule_role)
        await self.session.flush()

    async def _sync_preset_descriptions(
        self, workspace_id: uuid.UUID, manifest: ContentPackManifest
    ) -> None:
        """Populate manifest descriptions on content-pack presets."""
        descriptions_by_source_id = {
            content_pack_source_id(agent.slug): agent.description
            for agent in manifest.agents
        }
        if not descriptions_by_source_id:
            return
        rows = (
            await self.session.execute(
                select(ManagedResource.source_id, AgentPreset)
                .join(
                    AgentPreset,
                    (AgentPreset.workspace_id == ManagedResource.workspace_id)
                    & (AgentPreset.id == ManagedResource.local_id),
                )
                .where(
                    ManagedResource.workspace_id == workspace_id,
                    _IS_PACK_ROW,
                    ManagedResource.resource_type
                    == SyncResourceType.AGENT_PRESET.value,
                    ManagedResource.source_id.in_(list(descriptions_by_source_id)),
                )
            )
        ).tuples()
        for source_id, preset in rows:
            preset.description = descriptions_by_source_id[source_id]
        await self.session.flush()

    async def _record_package_skills(
        self, workspace_id: uuid.UUID, snapshot: WorkspaceRemoteSnapshot
    ) -> None:
        """Record which skill bindings on content-pack presets belong to the pack."""
        slugs = {
            binding.slug
            for preset in snapshot.spec.agent_presets.values()
            for binding in preset.skills
        }
        skill_ids = (
            dict(
                (
                    await self.session.execute(
                        select(Skill.slug, Skill.id).where(
                            Skill.workspace_id == workspace_id,
                            Skill.slug.in_(slugs),
                            Skill.deleted_at.is_(None),
                            Skill.archived_at.is_(None),
                        )
                    )
                )
                .tuples()
                .all()
            )
            if slugs
            else {}
        )
        preset_ids = dict(
            (
                await self.session.execute(
                    select(AgentPreset.slug, AgentPreset.id)
                    .join(
                        ManagedResource,
                        (ManagedResource.workspace_id == AgentPreset.workspace_id)
                        & (ManagedResource.local_id == AgentPreset.id)
                        & (
                            ManagedResource.resource_type
                            == SyncResourceType.AGENT_PRESET.value
                        )
                        & _IS_PACK_ROW,
                    )
                    .where(
                        AgentPreset.workspace_id == workspace_id,
                        AgentPreset.slug.in_(
                            [p.slug for p in snapshot.spec.agent_presets.values()]
                        ),
                    )
                )
            )
            .tuples()
            .all()
        )
        if preset_ids:
            await self.session.execute(
                delete(ManagedPresetSkillBinding).where(
                    ManagedPresetSkillBinding.workspace_id == workspace_id,
                    ManagedPresetSkillBinding.preset_id.in_(list(preset_ids.values())),
                )
            )
        for preset in snapshot.spec.agent_presets.values():
            if (preset_id := preset_ids.get(preset.slug)) is None:
                continue
            for binding in preset.skills:
                if (skill_id := skill_ids.get(binding.slug)) is not None:
                    self.session.add(
                        ManagedPresetSkillBinding(
                            workspace_id=workspace_id,
                            preset_id=preset_id,
                            skill_id=skill_id,
                        )
                    )
        await self.session.flush()


def _needs_upgrade(deployed_tags: Sequence[str], target_version: str) -> bool:
    """Return True iff any deployed pack row is strictly older than target."""
    for tag in deployed_tags:
        try:
            if is_newer_version(target_version, tag):
                return True
        except ValueError:
            # Unparseable legacy tag cannot safely order; skip rather than flip-flop.
            continue
    return False


def _has_newer_deployed_version(
    managed_rows: Sequence[ManagedResource], target_version: str
) -> bool:
    """Return True when any managed row was deployed by a newer pack version."""
    for row in managed_rows:
        try:
            if is_newer_version(row.deployed_tag, target_version):
                return True
        except ValueError:
            continue
    return False


def _min_deployed_version(managed_rows: Sequence[ManagedResource]) -> str | None:
    """Return the lowest ``deployed_tag`` across ``managed_rows``, or None."""
    parsed: list[tuple[PackVersion, str]] = []
    for row in managed_rows:
        try:
            parsed.append((parse_pack_version(row.deployed_tag), row.deployed_tag))
        except ValueError:
            continue
    if not parsed:
        return None
    return min(parsed, key=lambda item: item[0])[1]


def _is_complete_and_current_or_newer(
    manifest: ContentPackManifest,
    managed_rows: Sequence[ManagedResource],
    live_identities: Mapping[tuple[str, tuple[str, ...]], uuid.UUID],
    *,
    require_live_resources: bool,
) -> bool:
    """Return True when every manifest item is owned and no row is older than manifest."""
    expected = (
        {
            (SyncResourceType.SKILL.value, content_pack_source_id(skill.slug)): (
                skill.slug,
            )
            for skill in manifest.skills
        }
        | {
            (SyncResourceType.AGENT_PRESET.value, content_pack_source_id(agent.slug)): (
                agent.slug,
            )
            for agent in manifest.agents
        }
        | {
            (SyncResourceType.WORKFLOW.value, content_pack_source_id(workflow.alias)): (
                workflow.alias,
            )
            for workflow in manifest.workflows
        }
        | {
            (
                SyncResourceType.RESPONSE_ACTION.value,
                content_pack_source_id(response_action.ref),
            ): (
                "workflow_alias",
                load_response_action_spec(response_action).workflow_alias,
            )
            for response_action in manifest.response_actions
        }
        | {
            (SyncResourceType.TABLE.value, content_pack_source_id(table.name)): (
                table.name,
            )
            for table in manifest.tables
        }
    )
    owned = {(row.resource_type, row.source_id): row.local_id for row in managed_rows}
    if not expected.keys() <= owned.keys():
        return False
    if require_live_resources and any(
        live_identities.get((resource_type, identity))
        != owned[(resource_type, source_id)]
        for (resource_type, source_id), identity in expected.items()
    ):
        return False
    return not _needs_upgrade(
        [row.deployed_tag for row in managed_rows], manifest.version
    )


def _find_collisions(
    manifest: ContentPackManifest,
    managed_rows: Sequence[ManagedResource],
    live_identities: Mapping[tuple[str, tuple[str, ...]], uuid.UUID],
) -> list[str]:
    """Return pack identities that non-pack live workspace resources already use."""
    owned_ids_by_type: dict[str, set[uuid.UUID]] = {}
    for row in managed_rows:
        owned_ids_by_type.setdefault(row.resource_type, set()).add(row.local_id)

    collisions: list[str] = []
    checks: list[tuple[SyncResourceType, str]] = [
        *((SyncResourceType.SKILL, s.slug) for s in manifest.skills),
        *((SyncResourceType.AGENT_PRESET, a.slug) for a in manifest.agents),
        *((SyncResourceType.WORKFLOW, w.alias) for w in manifest.workflows),
        *((SyncResourceType.TABLE, t.name) for t in manifest.tables),
    ]
    for resource_type, identity in checks:
        local_id = live_identities.get((resource_type.value, (identity,)))
        if local_id is None:
            continue
        if local_id in owned_ids_by_type.get(resource_type.value, ()):
            continue
        collisions.append(identity)
    for response_action in manifest.response_actions:
        spec = load_response_action_spec(response_action)
        if spec.workflow_alias is None:
            continue
        local_id = live_identities.get(
            (
                SyncResourceType.RESPONSE_ACTION.value,
                ("workflow_alias", spec.workflow_alias),
            )
        )
        if local_id is None:
            continue
        if local_id in owned_ids_by_type.get(
            SyncResourceType.RESPONSE_ACTION.value, ()
        ):
            continue
        collisions.append(str(response_action.ref))
    return collisions


async def apply_content_pack_on_startup() -> None:
    """Apply the content pack to every eligible workspace after registry sync.

    Single-tenant deployments apply it to every workspace. Multi-tenant
    deployments only upgrade workspaces that already contain pack resources.
    Each workspace applies in its own session; a failure is logged and leaves
    the Install button as the fallback.
    """
    if not content_pack_enabled():
        return
    async with get_async_session_bypass_rls_context_manager() as session:
        workspace_stmt = select(Workspace.id, Workspace.organization_id)
        if config.TRACECAT__EE_MULTI_TENANT:
            workspace_stmt = workspace_stmt.where(
                exists(
                    select(1)
                    .select_from(ManagedResource)
                    .where(
                        ManagedResource.workspace_id == Workspace.id,
                        _IS_PACK_ROW,
                    )
                )
            )
        workspaces = (await session.execute(workspace_stmt)).tuples().all()
    for workspace_id, organization_id in workspaces:
        role = Role(
            type="service",
            service_id="tracecat-service",
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
        try:
            async with get_async_session_tenant_context_manager(
                workspace_id=workspace_id
            ) as session:
                await ContentPackService(session, role=role).auto_apply()
        except Exception as exc:
            logger.warning(
                "Skipped content pack apply on startup",
                workspace_id=str(workspace_id),
                error=str(exc),
            )
