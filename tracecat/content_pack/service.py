"""Compute the content pack's status and deliver it as managed resources."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import Any, Literal

import httpx
from pydantic import ValidationError
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.service import RPCError, RPCStatusCode

from tracecat import config
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.default_model import resolve_org_default_model
from tracecat.agent.preset.types import SkillBindingSpec
from tracecat.agent.service import AgentManagementService
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope
from tracecat.content_pack.connection_test import run_connection_test
from tracecat.content_pack.evaluate import evaluate_content_pack
from tracecat.content_pack.facts import ContentPackFactsService
from tracecat.content_pack.manifest import load_manifest
from tracecat.content_pack.schemas import (
    ConnectionTestOutcome,
    ConnectionTestRead,
    ConnectionTestRequest,
    ContentPackRead,
    InstallStatusRead,
    ModelStatusRead,
    ResourceCollisionRead,
    WorkflowScheduleStatusRead,
)
from tracecat.content_pack.snapshot import (
    build_content_pack_snapshot,
    content_pack_identity_from_source_id,
    content_pack_source_id,
    content_pack_writer_role,
)
from tracecat.content_pack.types import (
    ConnectionStatus,
    ContentPackManifest,
    ModelUnavailableReason,
    SemVer,
    is_newer_version,
    parse_pack_version,
)
from tracecat.db.engine import (
    get_async_engine,
    get_async_session_tenant_context_manager,
)
from tracecat.db.exceptions import AdvisoryLockLostError
from tracecat.db.locks import (
    derive_lock_key_from_parts,
    hold_lock_holder_on_commit,
    hold_pg_advisory_xact_lock,
)
from tracecat.db.models import (
    AgentPreset,
    AgentPresetSkill,
    ManagedPresetSkillBinding,
    ManagedResource,
    ManagedTarget,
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
    BuiltinRegistryHasNoSelectionError,
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.managed_resources.audit import audit_managed_event
from tracecat.managed_resources.enums import ManagedResourcePackage
from tracecat.managed_resources.guard import (
    hold_ownership_lock,
    managed_write_bypass,
    try_hold_ownership_lock,
)
from tracecat.managed_resources.identities import workspace_identities
from tracecat.managed_resources.presets import preserve_customer_skill_bindings
from tracecat.registry.actions.service import RegistryActionsService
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
    SyncResourceType.TABLE,
)
_LAST_TESTS_SETTINGS_KEY = "content_pack_last_tests"

type _ApplyTrigger = Literal[
    "auto_install",
    "explicit_install",
    "upgrade_get",
    "upgrade_runtime",
]


class ContentPackDisabledError(TracecatAuthorizationError):
    """Installing the content pack is disabled on multi-tenant deployments."""


class ContentPackService(BaseWorkspaceService):
    """Compute and install the content pack for one workspace."""

    service_name = "content_pack"

    @property
    def manifest(self) -> ContentPackManifest:
        return load_manifest()

    # === Status ===

    async def get_status(self) -> ContentPackRead:
        """Compute every status in the content pack for this workspace."""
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
        counts = await self._action_counts([c.namespace for c in pack.connections])
        last_tests = await self._load_last_tests()
        for connection in pack.connections:
            connection.action_count = counts.get(connection.namespace)
            if connection.status != ConnectionStatus.NOT_CONNECTED:
                connection.last_test = last_tests.get(connection.id)
        return pack

    async def test_connection(
        self,
        connection_id: str,
        request: ConnectionTestRequest | None = None,
        *,
        client_factory: Callable[[str], httpx.AsyncClient] | None = None,
    ) -> ConnectionTestRead:
        """Run one advisory read probe for ``connection_id`` and optionally record it."""
        if config.TRACECAT__EE_MULTI_TENANT:
            raise ContentPackDisabledError(
                "Built-in content pack connection testing is only available on "
                "single-tenant (OSS) deployments."
            )
        connection = next(
            (c for c in self.manifest.connections if c.id == connection_id),
            None,
        )
        if connection is None:
            raise TracecatNotFoundError(
                f"Unknown content pack connection: {connection_id}"
            )
        result = await run_connection_test(
            self.session,
            role=self.role,
            connection=connection,
            request=request,
            client_factory=client_factory,
        )
        should_persist = request is None or request.persist
        if (
            should_persist
            and result.outcome != ConnectionTestOutcome.NOT_CONFIGURED
            and self.session is not None
        ):
            await self._save_last_test(connection_id, result)
        return result

    async def _load_last_tests(self) -> dict[str, ConnectionTestRead]:
        if self.session is None:
            return {}
        workspace = await self._load_workspace()
        if workspace is None or not isinstance(workspace.settings, dict):
            return {}
        raw = workspace.settings.get(_LAST_TESTS_SETTINGS_KEY)
        if not isinstance(raw, dict):
            return {}
        parsed: dict[str, ConnectionTestRead] = {}
        for connection_id, payload in raw.items():
            if not isinstance(connection_id, str) or not isinstance(payload, dict):
                continue
            try:
                parsed[connection_id] = ConnectionTestRead.model_validate(payload)
            except ValidationError:
                continue
        return parsed

    async def _save_last_test(
        self, connection_id: str, result: ConnectionTestRead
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
        last_tests[connection_id] = result.model_dump(mode="json")
        settings[_LAST_TESTS_SETTINGS_KEY] = last_tests
        workspace.settings = settings  # type: ignore[assignment]
        await self.session.commit()

    async def _action_counts(self, namespaces: Sequence[str]) -> dict[str, int]:
        """Count the registry actions in each vendor namespace."""
        entries = await RegistryActionsService(
            self.session, role=self.role
        ).list_actions_from_index()
        counts = dict.fromkeys(namespaces, 0)
        for entry, _origin in entries:
            if entry.namespace in counts:
                counts[entry.namespace] += 1
        return counts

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
        elif not await AgentManagementService(
            self.session, role=self.role
        ).get_catalog_credentials(models.default_catalog_id):
            reason = ModelUnavailableReason.NO_CREDENTIALS
        return ModelStatusRead(
            ready=reason is None,
            reason=reason,
            model_name=org_default.model_name,
            model_provider=org_default.model_provider,
        )

    async def install_status(self) -> InstallStatusRead:
        """Report installed managed content-pack rows, version, and any collisions."""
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
        manifest_tables = {table.name for table in manifest.tables}

        skill_ids: dict[str, uuid.UUID] = {}
        agent_ids: dict[str, uuid.UUID] = {}
        workflow_ids: dict[str, uuid.UUID] = {}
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
                row.resource_type == SyncResourceType.TABLE.value
                and identity in manifest_tables
            ):
                table_ids[identity] = row.local_id

        installed = (
            len(skill_ids) == len(manifest.skills)
            and len(agent_ids) == len(manifest.agents)
            and len(workflow_ids) == len(manifest.workflows)
            and len(table_ids) == len(manifest.tables)
        )
        installed_version = _min_deployed_version(managed_rows)
        has_managed_target = await self._has_managed_rollout_owner()
        collisions = _find_collisions(manifest, managed_rows, live_identities)
        workspace = await self._load_workspace()
        can_auto_install = (
            not config.TRACECAT__EE_MULTI_TENANT
            and not has_managed_target
            and not managed_rows
            and workspace is not None
            and workspace.content_pack_auto_install_eligible
            and not await self._has_any_workspace_resources()
        )
        return InstallStatusRead(
            installed=installed,
            installed_version=installed_version,
            available_version=manifest.version,
            can_auto_install=can_auto_install,
            has_managed_target=has_managed_target,
            collisions=collisions,
            agent_ids=agent_ids,
            skill_ids=skill_ids,
            workflow_ids=workflow_ids,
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
            status: Literal["online", "offline"] = (
                "online" if schedule.status == "online" else "offline"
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

    def _can_auto_install(self) -> bool:
        scopes = self.role.scopes
        if scopes is None:
            return False
        return (
            has_scope(scopes, "agent:create")
            and has_scope(scopes, "agent:update")
            and has_scope(scopes, "table:create")
            and has_scope(scopes, "workflow:create")
        )

    @contextlib.asynccontextmanager
    async def _install_lock(self, *, wait: bool) -> AsyncIterator[bool]:
        """Serialize content-pack installs per workspace and guard commits."""
        if self.session is None:
            yield True
            return
        key = derive_lock_key_from_parts("content_pack_install", str(self.workspace_id))
        async with hold_pg_advisory_xact_lock(
            get_async_engine(), key, wait=wait
        ) as holder:
            if holder is None:
                yield False
                return
            with hold_lock_holder_on_commit(self.session, holder, key):
                yield True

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
                    ManagedResource.package
                    == ManagedResourcePackage.CONTENT_PACK.value,
                )
                .execution_options(populate_existing=True)
            )
        )

    async def _content_pack_deployed_tags(self) -> list[str]:
        return list(
            await self.session.scalars(
                select(ManagedResource.deployed_tag).where(
                    ManagedResource.workspace_id == self.workspace_id,
                    ManagedResource.package
                    == ManagedResourcePackage.CONTENT_PACK.value,
                )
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
                ManagedResource.package == ManagedResourcePackage.MANAGED_ROLLOUT.value,
            )
            .limit(1)
        )
        return rollout_row is not None

    async def _has_any_workspace_resources(self) -> bool:
        """Return True if any skill, agent preset, table, or workflow exists.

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
        ):
            if (await self.session.execute(stmt)).scalar_one_or_none() is not None:
                return True
        return False

    async def ensure_auto_installed_or_reconciled(self) -> bool:
        """Auto-install on a fresh OSS workspace or reconcile a newer pack version.

        GET-triggered writes are intentionally bounded here:
        - Disabled on multi-tenant deployments (single-tenant OSS only).
        - Writes only image-fixed content packaged in the container image,
          never caller-supplied payloads.
        - Auto-install runs at most once on an untouched fresh workspace when
          the caller holds create scopes; upgrade reconcile runs strictly when
          the image's SemVer exceeds the deployed tag.
        - Every write runs under the narrow system writer role and is audited
          in the organization audit log under the system actor ("Tracecat").

        Takes the per-workspace advisory lock (``wait=False``) *before* any
        ``get_status()`` ownership lock so concurrent reconcilers cannot
        deadlock upgrading shared -> exclusive ownership locks.
        """
        if config.TRACECAT__EE_MULTI_TENANT or self.session is None:
            return False
        manifest = self.manifest
        workspace = await self._load_workspace()
        if workspace is None:
            return False
        if workspace.content_pack_blocked_version == manifest.version:
            return False
        deployed_tags = await self._content_pack_deployed_tags()
        if deployed_tags:
            if not (
                self._can_auto_install()
                and _needs_upgrade(deployed_tags, manifest.version)
            ):
                return False
        elif not (
            workspace.content_pack_auto_install_eligible and self._can_auto_install()
        ):
            return False

        async with self._install_lock(wait=False) as acquired:
            if not acquired:
                return False
            workspace = await self._load_workspace()
            if workspace is None:
                return False
            if workspace.content_pack_blocked_version == manifest.version:
                return False
            if await self._has_managed_rollout_owner():
                if workspace.content_pack_auto_install_eligible:
                    workspace.content_pack_auto_install_eligible = False
                    await self.session.commit()
                return False

            managed_rows = await self._content_pack_managed_rows()
            trigger: _ApplyTrigger
            if managed_rows:
                if not (
                    self._can_auto_install()
                    and _needs_upgrade(
                        [row.deployed_tag for row in managed_rows], manifest.version
                    )
                ):
                    return False
                trigger = "upgrade_get"
            else:
                if not (
                    workspace.content_pack_auto_install_eligible
                    and self._can_auto_install()
                ):
                    return False
                if await self._has_any_workspace_resources():
                    workspace.content_pack_auto_install_eligible = False
                    await self.session.commit()
                    return False
                trigger = "auto_install"

            return await self._apply_safely(
                workspace,
                manifest,
                managed_rows,
                trigger=trigger,
            )

    def _open_reconcile_session(
        self,
    ) -> contextlib.AbstractAsyncContextManager[AsyncSession]:
        """Open a dedicated tenant-scoped session for out-of-band runtime reconcile."""
        return get_async_session_tenant_context_manager(workspace_id=self.workspace_id)

    async def ensure_reconciled(self) -> bool:
        """Upgrade an already-installed content pack on the runtime agent gate.

        Never auto-installs into an uninstalled workspace, and never commits or
        rolls back the caller's ``self.session`` (which may hold row locks such
        as ``AgentSession ... FOR UPDATE`` in ``run_turn``). Performs a cheap
        read-only version pre-check on ``self.session``; only when an upgrade is
        needed does it open an isolated tenant-scoped session and take a
        non-blocking ownership lock so it skips cleanly if the caller's
        transaction holds a conflicting lock.
        """
        if config.TRACECAT__EE_MULTI_TENANT or self.session is None:
            return False
        manifest = self.manifest
        deployed_tags = await self._content_pack_deployed_tags()
        if not deployed_tags or not _needs_upgrade(deployed_tags, manifest.version):
            return False
        workspace = await self._load_workspace()
        if workspace is None:
            return False
        if workspace.content_pack_blocked_version == manifest.version:
            return False

        async with self._open_reconcile_session() as reconcile_session:
            reconciler = ContentPackService(reconcile_session, role=self.role)
            return await reconciler._reconcile_in_own_session()

    async def _reconcile_in_own_session(self) -> bool:
        """Run a non-blocking upgrade reconcile inside this service's isolated session."""
        manifest = self.manifest
        async with self._install_lock(wait=False) as acquired:
            if not acquired:
                return False
            workspace = await self._load_workspace()
            if workspace is None:
                return False
            if workspace.content_pack_blocked_version == manifest.version:
                return False
            if await self._has_managed_rollout_owner():
                return False
            managed_rows = await self._content_pack_managed_rows()
            if not managed_rows or not _needs_upgrade(
                [row.deployed_tag for row in managed_rows], manifest.version
            ):
                return False
            return await self._apply_safely(
                workspace,
                manifest,
                managed_rows,
                trigger="upgrade_runtime",
                nonblocking_ownership_lock=True,
            )

    async def install(self) -> ContentPackRead:
        """Explicitly install or upgrade the built-in content pack.

        Refuses multi-tenant deployments (403), workspaces owned by managed
        rollouts (409, spec 13a), and name collisions with non-pack resources
        (409 with zero writes). Never downgrades a newer deployed version.
        """
        if config.TRACECAT__EE_MULTI_TENANT:
            raise ContentPackDisabledError(
                "Built-in content pack installation is only available on "
                "single-tenant (OSS) deployments.",
                detail={"code": "content_pack_disabled"},
            )
        manifest = self.manifest
        async with self._install_lock(wait=True):
            workspace = await self._load_workspace()
            if workspace is None:
                raise TracecatNotFoundError("Workspace not found")
            if await self._has_managed_rollout_owner():
                raise TracecatConflictError(
                    "This workspace is managed by Tracecat rollouts and cannot "
                    "install the built-in content pack.",
                    detail={"code": "content_pack_managed_workspace_conflict"},
                )
            managed_rows = await self._content_pack_managed_rows()
            if _is_complete_and_current_or_newer(manifest, managed_rows):
                if (
                    workspace.content_pack_auto_install_eligible
                    or workspace.content_pack_blocked_version is not None
                ):
                    workspace.content_pack_auto_install_eligible = False
                    workspace.content_pack_blocked_version = None
                    await self.session.commit()
            else:
                await self._apply_under_lock(
                    workspace,
                    manifest,
                    managed_rows,
                    trigger="explicit_install",
                    raise_on_collision=True,
                )
        return await self.get_status()

    async def _apply_safely(
        self,
        workspace: Workspace,
        manifest: ContentPackManifest,
        managed_rows: Sequence[ManagedResource],
        *,
        trigger: _ApplyTrigger,
        nonblocking_ownership_lock: bool = False,
    ) -> bool:
        """Run automatic install/reconcile and persist failure markers on any error."""
        try:
            return await self._apply_under_lock(
                workspace,
                manifest,
                managed_rows,
                trigger=trigger,
                raise_on_collision=False,
                nonblocking_ownership_lock=nonblocking_ownership_lock,
            )
        except (AdvisoryLockLostError, BuiltinRegistryHasNoSelectionError) as exc:
            await self.session.rollback()
            self.logger.warning(
                "Skipped automatic content pack apply due to transient condition",
                trigger=trigger,
                version=manifest.version,
                error=str(exc),
            )
            return False
        except Exception as exc:
            await self.session.rollback()
            try:
                await self._persist_blocked_marker(
                    manifest.version,
                    mark_ineligible=(trigger == "auto_install"),
                )
            except Exception as marker_exc:
                await self.session.rollback()
                self.logger.opt(exception=marker_exc).warning(
                    "Could not persist content pack blocked marker after failure",
                    trigger=trigger,
                    version=manifest.version,
                )
            self.logger.opt(exception=exc).warning(
                "Skipped automatic content pack apply",
                trigger=trigger,
                version=manifest.version,
                error=str(exc),
            )
            return False

    async def _persist_blocked_marker(
        self,
        version: str,
        *,
        mark_ineligible: bool,
    ) -> None:
        """Commit the blocked-version marker in its own transaction inside the lock."""
        workspace = await self._load_workspace()
        if workspace is None:
            return
        workspace.content_pack_blocked_version = version
        if mark_ineligible:
            workspace.content_pack_auto_install_eligible = False
        await self.session.commit()

    async def _apply_under_lock(
        self,
        workspace: Workspace,
        manifest: ContentPackManifest,
        managed_rows: Sequence[ManagedResource],
        *,
        trigger: _ApplyTrigger,
        raise_on_collision: bool,
        nonblocking_ownership_lock: bool = False,
    ) -> bool:
        """Apply the content pack atomically under the workspace advisory lock."""
        if nonblocking_ownership_lock:
            if not await try_hold_ownership_lock(
                self.session, workspace.id, shared=False
            ):
                return False
        else:
            await hold_ownership_lock(self.session, workspace.id, shared=False)

        # Re-check spec 13a mutual exclusion AFTER acquiring the exclusive
        # ownership lock so assign_target cannot race with an install/reconcile.
        if await self._has_managed_rollout_owner():
            if raise_on_collision:
                raise TracecatConflictError(
                    "This workspace is managed by Tracecat rollouts and cannot "
                    "install the built-in content pack.",
                    detail={"code": "content_pack_managed_workspace_conflict"},
                )
            if workspace.content_pack_auto_install_eligible:
                workspace.content_pack_auto_install_eligible = False
                await self.session.commit()
            return False

        live_identities = await workspace_identities(
            self.session,
            workspace.id,
            resource_types=_PACK_RESOURCE_TYPES,
        )
        collisions = _find_collisions(manifest, managed_rows, live_identities)
        if collisions:
            workspace.content_pack_blocked_version = manifest.version
            if trigger in ("auto_install", "explicit_install"):
                workspace.content_pack_auto_install_eligible = False
            await self.session.commit()
            if raise_on_collision:
                names = ", ".join(c.identity for c in collisions)
                has_skill = any(
                    c.resource_type == SyncResourceType.SKILL for c in collisions
                )
                only_skills = all(
                    c.resource_type == SyncResourceType.SKILL for c in collisions
                )
                if only_skills:
                    action_hint = (
                        "Remove the conflicting skill(s) and retry "
                        "(renaming a skill does not change its slug)."
                    )
                elif has_skill:
                    action_hint = (
                        "Remove conflicting skills (renaming a skill does not "
                        "change its slug) and rename or remove other conflicting "
                        "resources, then retry."
                    )
                else:
                    action_hint = "Rename or remove them and retry."
                raise TracecatConflictError(
                    f"Cannot install built-in content pack because existing "
                    f"workspace resources use reserved names: {names}. {action_hint}",
                    detail={
                        "code": "content_pack_name_collision",
                        "collisions": [c.model_dump(mode="json") for c in collisions],
                    },
                )
            return False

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
                if "Builtin registry sync is still in progress" in message:
                    raise BuiltinRegistryHasNoSelectionError(message)
                raise TracecatValidationError(message)

            async with self._managed_table_rls_bypass():
                await self._record_managed(
                    workspace.id,
                    manifest.version,
                    content_sha,
                    incoming_keys,
                )
            await self._sync_workflow_schedules(
                workspace.id,
                prepared.snapshot,
                existing_workflow_source_ids=existing_workflow_source_ids,
            )
            await self._sync_preset_descriptions(workspace.id, manifest)
            async with self._managed_table_rls_bypass():
                await self._record_package_skills(workspace.id, prepared.snapshot)
            workspace.content_pack_auto_install_eligible = False
            workspace.content_pack_blocked_version = None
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
        """Upsert ``managed_resource(package='content_pack')`` rows for imported items."""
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
                "package": ManagedResourcePackage.CONTENT_PACK.value,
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
                    ManagedResource.package
                    == ManagedResourcePackage.CONTENT_PACK.value,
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
                    where=(
                        ManagedResource.package
                        == ManagedResourcePackage.CONTENT_PACK.value
                    ),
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
        step inside ``_apply_under_lock`` and restores the previous value on exit.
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
                        ManagedResource.package
                        == ManagedResourcePackage.CONTENT_PACK.value,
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
                    ManagedResource.package
                    == ManagedResourcePackage.CONTENT_PACK.value,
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
                        & (
                            ManagedResource.package
                            == ManagedResourcePackage.CONTENT_PACK.value
                        ),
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
    """Return True iff any deployed pack row is strictly older (SemVer) than target."""
    for tag in deployed_tags:
        try:
            if is_newer_version(target_version, tag):
                return True
        except ValueError:
            # Unparseable legacy tag cannot safely order; skip rather than flip-flop.
            continue
    return False


def _min_deployed_version(managed_rows: Sequence[ManagedResource]) -> str | None:
    """Return the lowest SemVer ``deployed_tag`` across ``managed_rows``, or None."""
    parsed: list[tuple[SemVer, str]] = []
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
) -> bool:
    """Return True when every manifest item is owned and no row is older than manifest."""
    expected = (
        {
            (SyncResourceType.SKILL.value, content_pack_source_id(s.slug))
            for s in manifest.skills
        }
        | {
            (SyncResourceType.AGENT_PRESET.value, content_pack_source_id(a.slug))
            for a in manifest.agents
        }
        | {
            (SyncResourceType.WORKFLOW.value, content_pack_source_id(w.alias))
            for w in manifest.workflows
        }
        | {
            (SyncResourceType.TABLE.value, content_pack_source_id(t.name))
            for t in manifest.tables
        }
    )
    owned = {(row.resource_type, row.source_id) for row in managed_rows}
    if not expected.issubset(owned):
        return False
    return not _needs_upgrade(
        [row.deployed_tag for row in managed_rows], manifest.version
    )


def _find_collisions(
    manifest: ContentPackManifest,
    managed_rows: Sequence[ManagedResource],
    live_identities: Mapping[tuple[str, tuple[str, ...]], uuid.UUID],
) -> list[ResourceCollisionRead]:
    """Return non-pack live workspace resources whose natural identity collides."""
    owned_ids_by_type: dict[str, set[uuid.UUID]] = {}
    for row in managed_rows:
        owned_ids_by_type.setdefault(row.resource_type, set()).add(row.local_id)

    collisions: list[ResourceCollisionRead] = []
    checks: list[tuple[SyncResourceType, str, str]] = [
        *((SyncResourceType.SKILL, s.slug, s.slug) for s in manifest.skills),
        *((SyncResourceType.AGENT_PRESET, a.slug, a.name) for a in manifest.agents),
        *((SyncResourceType.WORKFLOW, w.alias, w.title) for w in manifest.workflows),
        *((SyncResourceType.TABLE, t.name, t.name) for t in manifest.tables),
    ]
    for resource_type, identity, display_name in checks:
        local_id = live_identities.get((resource_type.value, (identity,)))
        if local_id is None:
            continue
        if local_id in owned_ids_by_type.get(resource_type.value, ()):
            continue
        collisions.append(
            ResourceCollisionRead(
                resource_type=resource_type,
                identity=identity,
                display_name=display_name,
                local_id=local_id,
            )
        )
    return collisions
