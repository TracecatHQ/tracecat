from __future__ import annotations

import uuid
from collections.abc import Sequence

from pydantic import UUID4
from sqlalchemy import bindparam, cast, func, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import load_only, noload

from tracecat.agent.session.builtin_views import BUILTIN_AGENT_SESSION_VIEW_IDS
from tracecat.audit.logger import audit_log
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes, has_scope, require_scope
from tracecat.authz.enums import OwnerType
from tracecat.authz.membership import lock_role_changes
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.cases.service import CaseFieldsService
from tracecat.db.models import (
    AgentPreset,
    AgentSessionView,
    CaseView,
    Membership,
    Organization,
    Ownership,
    WorkflowRunView,
    Workspace,
)
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatException,
    TracecatManagementError,
    TracecatValidationError,
)
from tracecat.identifiers import UserID, WorkspaceID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.service import BaseOrgService
from tracecat.tiers.entitlements import check_entitlement
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.managed_sns.service import has_managed_sns_sources
from tracecat.views.schemas import ViewVisibility
from tracecat.workflow.schedules.service import WorkflowSchedulesService
from tracecat.workspaces.delete_hooks import (
    check_workspace_delete_hooks,
    run_workspace_delete_hooks,
)
from tracecat.workspaces.schemas import (
    WorkspaceSearch,
    WorkspaceUpdate,
)

_GIT_SYNC_SETTINGS_KEYS: frozenset[str] = frozenset({"git_provider", "git_repo_url"})
_BUILTIN_CASE_VIEW_IDS: frozenset[str] = frozenset({"assigned_to_me"})
_DEFAULT_VIEW_TARGETS: tuple[
    tuple[
        str,
        type[CaseView] | type[WorkflowRunView] | type[AgentSessionView],
        frozenset[str],
        str,
    ],
    ...,
] = (
    ("default_case_view_id", CaseView, _BUILTIN_CASE_VIEW_IDS, "case"),
    ("default_run_view_id", WorkflowRunView, frozenset(), "run"),
    (
        "default_session_view_id",
        AgentSessionView,
        frozenset(BUILTIN_AGENT_SESSION_VIEW_IDS),
        "session",
    ),
)


def _required_workspace_update_scopes(
    workspace: Workspace, params: WorkspaceUpdate
) -> tuple[str, ...]:
    """Return the scopes required to apply ``params`` to ``workspace``."""
    set_fields = params.model_dump(exclude_unset=True, mode="json")
    has_settings = "settings" in set_fields
    settings_patch = set_fields.pop("settings", None)
    existing_settings = workspace.settings or {}
    had_git_connection = bool(
        existing_settings.get("git_repo_url") or existing_settings.get("git_provider")
    )

    required: list[str] = []
    if set_fields:
        required.append("workspace:update")

    if has_settings:
        if settings_patch is None:
            required.append("workspace:update")
            if had_git_connection:
                required.append("workspace_sync:delete")
        else:
            non_git_keys = set(settings_patch) - _GIT_SYNC_SETTINGS_KEYS
            git_keys = set(settings_patch) & _GIT_SYNC_SETTINGS_KEYS
            if non_git_keys:
                required.append("workspace:update")
            if git_keys:
                clearing_repo = (
                    "git_repo_url" in git_keys
                    and settings_patch["git_repo_url"] is None
                )
                setting_provider = (
                    "git_provider" in git_keys
                    and settings_patch["git_provider"] is not None
                )
                clearing_orphan_provider = (
                    git_keys == {"git_provider"}
                    and settings_patch["git_provider"] is None
                    and not existing_settings.get("git_repo_url")
                )
                if clearing_repo:
                    required.append("workspace_sync:delete")
                    if setting_provider:
                        required.append("workspace_sync:update")
                elif clearing_orphan_provider:
                    required.append("workspace_sync:delete")
                else:
                    required.append("workspace_sync:update")

    if not required:
        required.append("workspace:update")
    return tuple(dict.fromkeys(required))


class WorkspaceService(BaseOrgService):
    """Manage workspaces."""

    service_name = "workspace"
    _load_only = ["id", "name"]

    async def admin_list_workspaces(
        self, limit: int | None = None
    ) -> Sequence[Workspace]:
        """List all workspaces in the organization.

        Note: Authorization is handled at the router level via scope checks.
        """
        statement = (
            select(Workspace)
            .options(
                load_only(
                    *(getattr(Workspace, f) for f in self._load_only)
                ),  # only what the route returns
                noload("*"),  # disable all relationship loaders
            )
            .where(Workspace.organization_id == self.organization_id)
        )
        if limit is not None:
            if limit <= 0:
                raise TracecatException("List workspace limit must be greater than 0")
            statement = statement.limit(limit)
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def list_workspaces(
        self, user_id: UserID, limit: int | None = None
    ) -> Sequence[Workspace]:
        """List all workspaces in the organization that a user is a member of."""
        statement = (
            select(Workspace)
            .where(
                Workspace.organization_id == self.organization_id,
                Workspace.id == Membership.workspace_id,
                Membership.organization_id == self.organization_id,
                Membership.user_id == user_id,
            )
            .options(
                load_only(*(getattr(Workspace, f) for f in self._load_only)),
                noload("*"),
            )
        )
        if limit is not None:
            if limit <= 0:
                raise TracecatException("List workspace limit must be greater than 0")
            statement = statement.limit(limit)
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def list_accessible_workspaces(
        self, limit: int | None = None
    ) -> Sequence[Workspace]:
        """List workspaces visible to the current actor."""
        if self.role.scopes and has_scope(self.role.scopes, "org:workspace:read"):
            return await self.admin_list_workspaces(limit=limit)

        if self.role.type == "service_account":
            if (
                bound_workspace_id := self.role.bound_workspace_id
                or self.role.workspace_id
            ) is None:
                if self.role.scopes and has_scope(self.role.scopes, "org:read"):
                    return []
                raise TracecatAuthorizationError(
                    "Service account does not have access to list workspaces"
                )
            workspace = await self.get_workspace(bound_workspace_id)
            return [workspace] if workspace is not None else []

        if self.role.user_id is None:
            raise TracecatAuthorizationError("User ID is required to list workspaces")
        return await self.list_workspaces(self.role.user_id, limit=limit)

    async def _lock_workspace_creation(self) -> None:
        # Lock the organization, since a fresh org has no workspace row to lock.
        # Hold through creation and commit so concurrent requests cannot both
        # observe an empty organization and bypass the entitlement.
        result = await self.session.execute(
            select(Organization.id)
            .where(Organization.id == self.organization_id)
            .with_for_update()
        )
        result.scalar_one()

    async def _has_workspaces(self) -> bool:
        return bool(
            await self.session.scalar(
                select(
                    select(Workspace.id)
                    .where(Workspace.organization_id == self.organization_id)
                    .exists()
                )
            )
        )

    @require_scope("workspace:create")
    async def ensure_default_workspace(self) -> None:
        """Create a default workspace only when the organization has none."""
        await self._lock_workspace_creation()
        if not await self._has_workspaces():
            await self.create_workspace("Default Workspace")

    @require_scope("workspace:create")
    @audit_log(resource_type="workspace", action="create")
    async def create_workspace(
        self,
        name: str,
        *,
        override_id: UUID4 | None = None,
    ) -> Workspace:
        """Create a new workspace.

        Membership is derived from role assignments, so a new workspace has
        no members until a workspace-scoped role is granted.
        """
        await self._lock_workspace_creation()
        if await self._has_workspaces():
            await check_entitlement(
                self.session,
                self.role,
                Entitlement.MULTI_WORKSPACE,
                use_cache=False,
            )

        workspace = Workspace(name=name, organization_id=self.organization_id)
        if override_id:
            workspace.id = override_id
        self.session.add(workspace)
        await self.session.flush()

        # Create ownership record
        ownership = Ownership(
            resource_id=str(workspace.id),
            resource_type="workspace",
            owner_id=self.organization_id,
            owner_type=OwnerType.USER.value,
        )
        self.session.add(ownership)

        # Initialize workspace-scoped case fields schema in the same transaction
        bootstrap_role = Role(
            type="service",
            service_id="tracecat-service",
            organization_id=self.organization_id,
            workspace_id=workspace.id,
            scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-service"],
        )
        case_fields_service = CaseFieldsService(
            session=self.session, role=bootstrap_role
        )
        await case_fields_service.initialize_workspace_schema()

        await self.session.commit()
        await self.session.refresh(workspace)

        return workspace

    async def get_workspace(self, workspace_id: WorkspaceID) -> Workspace | None:
        """Retrieve a workspace by ID."""
        statement = select(Workspace).where(
            Workspace.organization_id == self.organization_id,
            Workspace.id == workspace_id,
        )
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    @audit_log(resource_type="workspace", action="update")
    async def update_workspace(
        self, workspace: Workspace, params: WorkspaceUpdate
    ) -> Workspace:
        """Update a workspace."""
        set_fields = params.model_dump(exclude_unset=True, mode="json")
        if "settings" in set_fields and set_fields["settings"] is None:
            locked = await self.session.scalar(
                select(Workspace)
                .where(
                    Workspace.organization_id == self.organization_id,
                    Workspace.id == workspace.id,
                )
                .with_for_update()
            )
            if locked is not None:
                workspace = locked
        check_scopes(self.role, *_required_workspace_update_scopes(workspace, params))
        if params.default_agent_preset_id is not None:
            preset_id = await self.session.scalar(
                select(AgentPreset.id)
                .where(
                    AgentPreset.workspace_id == workspace.id,
                    AgentPreset.id == params.default_agent_preset_id,
                    AgentPreset.deleted_at.is_(None),
                )
                .with_for_update()
            )
            if preset_id is None:
                raise TracecatValidationError(
                    "Default agent must be an active preset in this workspace"
                )
        if "default_agent_preset_id" in set_fields:
            set_fields["default_agent_preset_id"] = params.default_agent_preset_id
        self.logger.info("Updating workspace", set_fields=set_fields)
        missing = object()
        settings_update = set_fields.pop("settings", missing)
        if settings_update is missing and not set_fields:
            return workspace

        if isinstance(settings_update, dict):
            for key, model, builtin_ids, label in _DEFAULT_VIEW_TARGETS:
                if key not in settings_update:
                    continue
                raw_view_id = settings_update[key]
                if raw_view_id is None:
                    continue
                if raw_view_id in builtin_ids:
                    continue
                try:
                    parsed_view_id = uuid.UUID(raw_view_id)
                except ValueError as exc:
                    raise TracecatValidationError(
                        f"Default {label} view must be a built-in or workspace-shared view in this workspace"
                    ) from exc
                existing_view_id = await self.session.scalar(
                    select(model.id)
                    .where(
                        model.workspace_id == workspace.id,
                        model.id == parsed_view_id,
                        model.visibility == ViewVisibility.WORKSPACE,
                    )
                    .with_for_update()
                )
                if existing_view_id is None:
                    raise TracecatValidationError(
                        f"Default {label} view must be a built-in or workspace-shared view in this workspace"
                    )
                settings_update[key] = str(parsed_view_id)

        statement = update(Workspace).where(
            Workspace.organization_id == self.organization_id,
            Workspace.id == workspace.id,
        )

        statement_params: dict[str, object] = {}
        if settings_update is not missing:
            if settings_update is None:
                statement = statement.values(settings={})
            else:
                statement = statement.values(
                    settings=func.coalesce(Workspace.settings, cast("{}", JSONB)).op(
                        "||"
                    )(bindparam("settings_patch", type_=JSONB))
                )
                statement_params["settings_patch"] = settings_update
        if set_fields:
            statement = statement.values(**set_fields)

        await self.session.execute(statement, statement_params)
        await self.session.commit()
        await self.session.refresh(workspace)
        return workspace

    @require_scope("workspace:delete")
    @audit_log(
        resource_type="workspace",
        action="delete",
        resource_id_attr="workspace_id",
    )
    async def delete_workspace(self, workspace_id: WorkspaceID) -> None:
        """Delete a workspace."""
        await lock_role_changes(self.session, self.organization_id)
        all_workspaces = await self.admin_list_workspaces()
        if len(all_workspaces) == 1:
            raise TracecatManagementError(
                "There must be at least one workspace in the organization."
            )
        statement = select(Workspace).where(
            Workspace.organization_id == self.organization_id,
            Workspace.id == workspace_id,
        )
        result = await self.session.execute(statement)
        workspace = result.scalar_one()

        target_workspace_id = workspace.id
        if await has_managed_sns_sources(self.session, [target_workspace_id]):
            raise TracecatManagementError(
                "Cannot delete this workspace while managed SNS event sources"
                " still exist or are tearing down. Delete them and wait for"
                " teardown to finish first."
            )
        bootstrap_role = Role(
            type="service",
            service_id="tracecat-service",
            organization_id=self.organization_id,
            workspace_id=target_workspace_id,
            scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-service"],
        )

        try:
            refusals = await check_workspace_delete_hooks(
                self.session, target_workspace_id
            )
            if refusals:
                self.logger.warning(
                    "Workspace deletion refused by workspace delete hooks",
                    workspace_id=str(target_workspace_id),
                    hooks=[refusal.hook_name for refusal in refusals],
                )
                raise TracecatManagementError(
                    "; ".join(dict.fromkeys(refusal.reason for refusal in refusals))
                )

            # Delete Temporal schedules before workspace deletion
            schedule_service = WorkflowSchedulesService(
                session=self.session, role=bootstrap_role
            )
            for schedule in await schedule_service.list_schedules():
                # The workspace's workflow history goes with it, so record nothing.
                async with schedule_service.events.recording_update(
                    WorkflowUUID.new(schedule.workflow_id), frozenset()
                ):
                    await schedule_service.delete_schedule(schedule.id, commit=False)

            case_fields_service = CaseFieldsService(
                session=self.session, role=bootstrap_role
            )
            await case_fields_service.drop_workspace_schema()
            await self.session.delete(workspace)
            await self.session.flush()
            # Run extension delete hooks last inside the transaction, right
            # before commit, so earlier teardown or flush errors leave external
            # extension state untouched.
            await run_workspace_delete_hooks(self.session, target_workspace_id)
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

    async def search_workspaces(self, params: WorkspaceSearch) -> Sequence[Workspace]:
        """Search workspaces visible to the current actor."""
        statement = select(Workspace).where(
            Workspace.organization_id == self.organization_id
        )

        if self.role is not None and not self.role.is_privileged:
            if self.role.type == "service_account":
                if (
                    bound_workspace_id := self.role.bound_workspace_id
                    or self.role.workspace_id
                ) is None:
                    if self.role.scopes and has_scope(self.role.scopes, "org:read"):
                        return []
                    raise TracecatAuthorizationError(
                        "Service account does not have access to search workspaces"
                    )
                statement = statement.where(Workspace.id == bound_workspace_id)
            else:
                if self.role.user_id is None:
                    raise TracecatAuthorizationError(
                        "User ID is required to search workspaces"
                    )
                statement = statement.where(
                    Workspace.id == Membership.workspace_id,
                    Membership.user_id == self.role.user_id,
                )
        if params.name:
            statement = statement.where(Workspace.name == params.name)
        result = await self.session.execute(statement)
        return result.scalars().all()
