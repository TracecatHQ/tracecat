"""Tests for WorkspaceService functionality."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.agent.session_views.service import AgentSessionViewsService
from tracecat_ee.cases.views.schemas import CaseViewUpdate, CaseViewVisibility
from tracecat_ee.cases.views.service import CaseViewsService
from tracecat_ee.views.schemas import ViewUpdate
from tracecat_ee.workflow_run_views.service import WorkflowRunViewsService

from tests.support.membership import (
    grant_workspace_membership,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.enums import CaseCommentTab
from tracecat.db.models import (
    AgentPreset,
    AgentSessionView,
    CaseView,
    Membership,
    Organization,
    User,
    WorkflowRunView,
    Workspace,
)
from tracecat.exceptions import (
    ScopeDeniedError,
    TracecatAuthorizationError,
    TracecatValidationError,
)
from tracecat.service import BaseOrgService
from tracecat.views.schemas import ViewVisibility
from tracecat.workspace_sync.enums import VcsProvider
from tracecat.workspaces.schemas import (
    WorkspaceRead,
    WorkspaceSearch,
    WorkspaceSettingsUpdate,
    WorkspaceUpdate,
)
from tracecat.workspaces.service import WorkspaceService

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
async def service(session: AsyncSession, svc_role: Role) -> WorkspaceService:
    """Create a workspace service instance for testing."""
    return WorkspaceService(session=session, role=svc_role)


@pytest.fixture
async def default_agent_preset(
    session: AsyncSession, svc_workspace: Workspace
) -> AgentPreset:
    """Create a synthetic preset for workspace default tests."""
    preset = AgentPreset(
        workspace_id=svc_workspace.id,
        name="Test default agent",
        slug="test-default-agent",
        model_name="test-model",
        model_provider="openai",
    )
    session.add(preset)
    await session.commit()
    return preset


@pytest.mark.anyio
class TestWorkspaceService:
    """Test WorkspaceService methods."""

    async def test_default_agent_set_replace_and_clear_preserves_settings(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
        default_agent_preset: AgentPreset,
    ) -> None:
        svc_workspace.settings = {"validate_attachment_magic_number": True}
        replacement = AgentPreset(
            workspace_id=svc_workspace.id,
            name="Replacement agent",
            slug="replacement-agent",
            model_name="test-model",
            model_provider="openai",
        )
        session.add(replacement)
        await session.commit()

        for preset_id in (default_agent_preset.id, replacement.id, None):
            updated = await service.update_workspace(
                svc_workspace,
                WorkspaceUpdate(default_agent_preset_id=preset_id),
            )
            assert updated.settings == {
                "validate_attachment_magic_number": True,
            }
            assert (
                WorkspaceRead.model_validate(updated).default_agent_preset_id
                == preset_id
            )

    @pytest.mark.parametrize(
        "invalid_preset", ["missing", "deleted", "other_workspace"]
    )
    async def test_default_agent_rejects_invalid_preset(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
        default_agent_preset: AgentPreset,
        invalid_preset: str,
    ) -> None:
        preset_id = default_agent_preset.id
        if invalid_preset == "missing":
            preset_id = uuid.uuid4()
        elif invalid_preset == "deleted":
            default_agent_preset.deleted_at = datetime.now(UTC)
        else:
            other_workspace = Workspace(
                name="Other workspace", organization_id=svc_workspace.organization_id
            )
            session.add(other_workspace)
            await session.flush()
            default_agent_preset.workspace_id = other_workspace.id
        await session.commit()
        original_settings = dict(svc_workspace.settings)

        with pytest.raises(TracecatValidationError, match="active preset"):
            await service.update_workspace(
                svc_workspace,
                WorkspaceUpdate(default_agent_preset_id=preset_id),
            )

        await session.refresh(svc_workspace)
        assert svc_workspace.settings == original_settings

    @pytest.mark.parametrize(
        "params",
        [
            WorkspaceUpdate(name="Renamed workspace"),
            WorkspaceUpdate(settings=WorkspaceSettingsUpdate()),
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(validate_attachment_magic_number=True)
            ),
        ],
    )
    async def test_unrelated_updates_preserve_default_agent(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
        default_agent_preset: AgentPreset,
        params: WorkspaceUpdate,
    ) -> None:
        svc_workspace.default_agent_preset_id = default_agent_preset.id
        await session.commit()

        updated = await service.update_workspace(svc_workspace, params)

        assert updated.default_agent_preset_id == default_agent_preset.id

    async def test_setting_default_agent_requires_workspace_update_scope(
        self,
        session: AsyncSession,
        svc_role: Role,
        svc_workspace: Workspace,
        default_agent_preset: AgentPreset,
    ) -> None:
        read_only_role = svc_role.model_copy(
            update={"scopes": frozenset({"workspace:read", "agent:update"})}
        )
        service = WorkspaceService(session, role=read_only_role)
        original_settings = dict(svc_workspace.settings)

        with pytest.raises(ScopeDeniedError):
            await service.update_workspace(
                svc_workspace,
                WorkspaceUpdate(default_agent_preset_id=default_agent_preset.id),
            )

        await session.refresh(svc_workspace)
        assert svc_workspace.settings == original_settings

    @pytest.mark.parametrize("is_default", [True, False])
    async def test_deleting_agent_only_clears_matching_default(
        self,
        session: AsyncSession,
        svc_role: Role,
        svc_workspace: Workspace,
        default_agent_preset: AgentPreset,
        is_default: bool,
    ) -> None:
        replacement = AgentPreset(
            workspace_id=svc_workspace.id,
            name="Other default",
            slug="other-default",
            model_name="test-model",
            model_provider="openai",
        )
        session.add(replacement)
        await session.flush()
        default_id = default_agent_preset.id if is_default else replacement.id
        svc_workspace.default_agent_preset_id = default_id
        svc_workspace.settings = {"validate_attachment_magic_number": True}
        await session.commit()

        await AgentPresetService(session, role=svc_role).delete_preset(
            default_agent_preset
        )
        await session.refresh(svc_workspace)

        assert svc_workspace.default_agent_preset_id == (
            None if is_default else default_id
        )
        assert svc_workspace.settings.get("validate_attachment_magic_number") is True

    async def test_legacy_workspace_has_no_default_agent(
        self, svc_workspace: Workspace
    ) -> None:
        assert (
            WorkspaceRead.model_validate(svc_workspace).default_agent_preset_id is None
        )

    async def test_get_workspace_success(
        self, service: WorkspaceService, svc_workspace: Workspace
    ) -> None:
        """Test successfully retrieving a workspace by ID."""
        # Test retrieving the existing workspace
        workspace = await service.get_workspace(svc_workspace.id)

        assert workspace is not None
        assert workspace.id == svc_workspace.id
        assert workspace.name == svc_workspace.name
        assert workspace.organization_id == svc_workspace.organization_id
        assert isinstance(workspace, Workspace)

    async def test_get_workspace_not_found(self, service: WorkspaceService) -> None:
        """Test getting a workspace that doesn't exist returns None."""
        non_existent_id = uuid.uuid4()

        workspace = await service.get_workspace(non_existent_id)

        assert workspace is None

    async def test_delete_workspace_removes_memberships(
        self,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        """Deleting a workspace should cascade to membership rows."""
        workspace = Workspace(
            name="test-workspace",
            organization_id=svc_organization.id,
        )
        other_workspace = Workspace(
            name="other-workspace",
            organization_id=svc_organization.id,
        )
        member = User(
            id=uuid.uuid4(),
            email=f"member-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="hashed",
            role=UserRole.BASIC,
            is_active=True,
            is_superuser=False,
            is_verified=True,
        )
        session.add_all([workspace, other_workspace, member])
        await session.flush()

        await grant_workspace_membership(
            session,
            user_id=member.id,
            organization_id=workspace.organization_id,
            workspace_id=workspace.id,
        )
        await session.commit()

        service = WorkspaceService(
            session=session,
            role=Role(
                type="user",
                workspace_id=workspace.id,
                organization_id=svc_organization.id,
                user_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            ),
        )
        await service.delete_workspace(workspace.id)

        membership = await session.scalar(
            select(Membership).where(
                Membership.workspace_id == workspace.id,
                Membership.user_id == member.id,
            )
        )
        deleted_workspace = await session.scalar(
            select(Workspace).where(Workspace.id == workspace.id)
        )

        assert membership is None
        assert deleted_workspace is None

    async def test_list_accessible_workspaces_returns_bound_workspace_for_service_account(
        self,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        workspace = Workspace(
            name="bound-workspace",
            organization_id=svc_organization.id,
        )
        other_workspace = Workspace(
            name="other-workspace",
            organization_id=svc_organization.id,
        )
        session.add_all([workspace, other_workspace])
        await session.commit()

        service = WorkspaceService(
            session=session,
            role=Role(
                type="service_account",
                workspace_id=workspace.id,
                bound_workspace_id=workspace.id,
                organization_id=svc_organization.id,
                service_account_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=frozenset({"workspace:read"}),
            ),
        )

        workspaces = await service.list_accessible_workspaces()

        assert [item.id for item in workspaces] == [workspace.id]

    async def test_list_accessible_workspaces_returns_all_for_org_service_account(
        self,
        session: AsyncSession,
    ) -> None:
        organization = Organization(
            id=uuid.uuid4(),
            name="Workspace access org",
            slug=f"workspace-access-{uuid.uuid4().hex}",
            is_active=True,
        )
        workspace_ids = [uuid.uuid4(), uuid.uuid4()]
        session.add_all(
            [
                organization,
                Workspace(
                    id=workspace_ids[0],
                    name="alpha",
                    organization_id=organization.id,
                ),
                Workspace(
                    id=workspace_ids[1],
                    name="beta",
                    organization_id=organization.id,
                ),
            ]
        )
        await session.commit()

        service = WorkspaceService(
            session=session,
            role=Role(
                type="service_account",
                organization_id=organization.id,
                service_account_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=frozenset({"org:workspace:read"}),
            ),
        )

        workspaces = await service.list_accessible_workspaces()

        assert {item.id for item in workspaces} == set(workspace_ids)

    async def test_list_accessible_workspaces_rejects_org_service_account_without_scope(
        self,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        service = WorkspaceService(
            session=session,
            role=Role(
                type="service_account",
                organization_id=svc_organization.id,
                service_account_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=frozenset({"workspace:read"}),
            ),
        )

        with pytest.raises(TracecatAuthorizationError):
            await service.list_accessible_workspaces()

    async def test_list_accessible_workspaces_returns_empty_for_org_read_service_account(
        self,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        workspace = Workspace(
            name="org-workspace",
            organization_id=svc_organization.id,
        )
        session.add(workspace)
        await session.commit()

        service = WorkspaceService(
            session=session,
            role=Role(
                type="service_account",
                organization_id=svc_organization.id,
                service_account_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=frozenset({"org:read"}),
            ),
        )

        workspaces = await service.list_accessible_workspaces()

        assert workspaces == []

    async def test_list_accessible_workspaces_scopes_member_workspaces_to_active_organization(
        self,
        session: AsyncSession,
    ) -> None:
        org_a = Organization(
            id=uuid.uuid4(),
            name="Org A",
            slug=f"org-a-{uuid.uuid4().hex}",
            is_active=True,
        )
        org_b = Organization(
            id=uuid.uuid4(),
            name="Org B",
            slug=f"org-b-{uuid.uuid4().hex}",
            is_active=True,
        )
        ws_a = Workspace(
            id=uuid.uuid4(),
            name="Org A Workspace",
            organization_id=org_a.id,
        )
        ws_a_other = Workspace(
            id=uuid.uuid4(),
            name="Org A Unassigned Workspace",
            organization_id=org_a.id,
        )
        ws_b = Workspace(
            id=uuid.uuid4(),
            name="Org B Workspace",
            organization_id=org_b.id,
        )
        member = User(
            id=uuid.uuid4(),
            email=f"multi-org-member-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="hashed",
            role=UserRole.BASIC,
            is_active=True,
            is_superuser=False,
            is_verified=True,
        )
        session.add_all([org_a, org_b, ws_a, ws_a_other, ws_b, member])
        await session.flush()

        await grant_workspace_membership(
            session,
            user_id=member.id,
            organization_id=org_a.id,
            workspace_id=ws_a.id,
        )
        await grant_workspace_membership(
            session,
            user_id=member.id,
            organization_id=org_b.id,
            workspace_id=ws_b.id,
        )
        await session.commit()

        service_org_a = WorkspaceService(
            session=session,
            role=Role(
                type="user",
                user_id=member.id,
                organization_id=org_a.id,
                service_id="tracecat-api",
                scopes=frozenset({"org:read", "workspace:read"}),
            ),
        )
        service_org_b = WorkspaceService(
            session=session,
            role=Role(
                type="user",
                user_id=member.id,
                organization_id=org_b.id,
                service_id="tracecat-api",
                scopes=frozenset({"org:read", "workspace:read"}),
            ),
        )

        workspaces_a = await service_org_a.list_accessible_workspaces()
        workspaces_b = await service_org_b.list_accessible_workspaces()

        assert [item.id for item in workspaces_a] == [ws_a.id]
        assert [item.id for item in workspaces_b] == [ws_b.id]

    async def test_search_workspaces_returns_bound_workspace_for_service_account(
        self,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        workspace = Workspace(
            name="bound-workspace",
            organization_id=svc_organization.id,
        )
        other_workspace = Workspace(
            name="other-workspace",
            organization_id=svc_organization.id,
        )
        session.add_all([workspace, other_workspace])
        await session.commit()

        service = WorkspaceService(
            session=session,
            role=Role(
                type="service_account",
                workspace_id=workspace.id,
                bound_workspace_id=workspace.id,
                organization_id=svc_organization.id,
                service_account_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=frozenset({"workspace:read"}),
            ),
        )

        results = await service.search_workspaces(
            WorkspaceSearch(name="bound-workspace")
        )

        assert [item.id for item in results] == [workspace.id]

    async def test_search_workspaces_returns_org_matches_for_org_service_account(
        self,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        alpha = Workspace(
            name="alpha",
            organization_id=svc_organization.id,
        )
        beta = Workspace(
            name="beta",
            organization_id=svc_organization.id,
        )
        session.add_all([alpha, beta])
        await session.commit()

        service = WorkspaceService(
            session=session,
            role=Role(
                type="service_account",
                organization_id=svc_organization.id,
                service_account_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=frozenset({"org:workspace:read"}),
            ),
        )

        results = await service.search_workspaces(WorkspaceSearch(name="alpha"))

        assert [item.id for item in results] == [alpha.id]

    async def test_search_workspaces_returns_empty_for_org_read_service_account(
        self,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        workspace = Workspace(
            name="alpha",
            organization_id=svc_organization.id,
        )
        session.add(workspace)
        await session.commit()

        service = WorkspaceService(
            session=session,
            role=Role(
                type="service_account",
                organization_id=svc_organization.id,
                service_account_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=frozenset({"org:read"}),
            ),
        )

        results = await service.search_workspaces(WorkspaceSearch(name="alpha"))

        assert results == []

    async def test_update_workspace_merges_partial_settings(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
    ) -> None:
        """Partial settings updates should preserve unrelated keys."""
        svc_workspace.settings = {
            "git_repo_url": "git+ssh://git@github.com/acme/repo.git",
            "validate_attachment_magic_number": True,
        }
        session.add(svc_workspace)
        await session.commit()

        updated = await service.update_workspace(
            svc_workspace,
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    workflow_unlimited_timeout_enabled=True
                )
            ),
        )

        assert updated.settings == {
            "git_repo_url": "git+ssh://git@github.com/acme/repo.git",
            "validate_attachment_magic_number": True,
            "workflow_unlimited_timeout_enabled": True,
        }

    async def test_update_workspace_preserves_other_settings_when_clearing_one_key(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
    ) -> None:
        """Explicit null updates should only clear the targeted setting key."""
        svc_workspace.settings = {
            "git_repo_url": "git+ssh://git@github.com/acme/repo.git",
            "workflow_default_timeout_seconds": 300,
        }
        session.add(svc_workspace)
        await session.commit()

        updated = await service.update_workspace(
            svc_workspace,
            WorkspaceUpdate(settings=WorkspaceSettingsUpdate(git_repo_url=None)),
        )

        assert updated.settings == {
            "git_repo_url": None,
            "workflow_default_timeout_seconds": 300,
        }

    async def test_update_workspace_replaces_list_settings_and_preserves_other_keys(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
    ) -> None:
        """A settings patch should replace list values and preserve unrelated keys."""
        svc_workspace.settings = {
            "git_repo_url": "git+ssh://git@github.com/acme/repo.git",
            "workflow_default_timeout_seconds": 300,
            "allowed_attachment_extensions": [".png"],
            "validate_attachment_magic_number": True,
        }
        session.add(svc_workspace)
        await session.commit()

        updated = await service.update_workspace(
            svc_workspace,
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    git_repo_url=None,
                    workflow_unlimited_timeout_enabled=True,
                    allowed_attachment_extensions=[".pdf"],
                )
            ),
        )

        assert updated.settings == {
            "git_repo_url": None,
            "workflow_default_timeout_seconds": 300,
            "allowed_attachment_extensions": [".pdf"],
            "validate_attachment_magic_number": True,
            "workflow_unlimited_timeout_enabled": True,
        }

    async def test_update_workspace_allows_explicit_null_to_clear_settings(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
    ) -> None:
        """Explicit null settings updates should clear to an empty settings object."""
        svc_workspace.settings = {
            "git_repo_url": "git+ssh://git@github.com/acme/repo.git",
            "workflow_default_timeout_seconds": 300,
        }
        session.add(svc_workspace)
        await session.commit()

        updated = await service.update_workspace(
            svc_workspace,
            WorkspaceUpdate(settings=None),
        )

        assert updated.settings == {}

    async def test_update_workspace_default_views_accepts_builtins_and_shared_views(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
    ) -> None:
        """Built-in and workspace-shared views can be configured as workspace defaults."""
        owner = User(
            email=f"views-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x"
        )
        session.add(owner)
        await session.flush()

        shared_case_view = CaseView(
            workspace_id=svc_workspace.id,
            owner_id=owner.id,
            name="Shared triage",
            visibility=ViewVisibility.WORKSPACE,
            query={},
        )
        shared_run_view = WorkflowRunView(
            workspace_id=svc_workspace.id,
            owner_id=owner.id,
            name="Failed runs",
            visibility=ViewVisibility.WORKSPACE,
            query={},
        )
        shared_session_view = AgentSessionView(
            workspace_id=svc_workspace.id,
            owner_id=owner.id,
            name="Active sessions",
            visibility=ViewVisibility.WORKSPACE,
            query={},
        )
        session.add_all([shared_case_view, shared_run_view, shared_session_view])
        await session.commit()

        # Built-in defaults
        updated = await service.update_workspace(
            svc_workspace,
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    default_case_view_id="assigned_to_me",
                    default_session_view_id="approval_required",
                )
            ),
        )
        assert updated.settings["default_case_view_id"] == "assigned_to_me"
        assert updated.settings["default_session_view_id"] == "approval_required"

        # Workspace-shared saved view defaults (uppercase UUID is normalized)
        updated = await service.update_workspace(
            updated,
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    default_case_view_id=str(shared_case_view.id).upper(),
                    default_run_view_id=str(shared_run_view.id),
                    default_session_view_id=str(shared_session_view.id),
                )
            ),
        )
        assert updated.settings["default_case_view_id"] == str(shared_case_view.id)
        assert updated.settings["default_run_view_id"] == str(shared_run_view.id)
        assert updated.settings["default_session_view_id"] == str(
            shared_session_view.id
        )

        # Clearing back to None
        updated = await service.update_workspace(
            updated,
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    default_case_view_id=None,
                    default_run_view_id=None,
                    default_session_view_id=None,
                )
            ),
        )
        assert updated.settings["default_case_view_id"] is None
        assert updated.settings["default_run_view_id"] is None
        assert updated.settings["default_session_view_id"] is None

    async def test_update_workspace_default_views_rejects_personal_and_unknown_views(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
    ) -> None:
        """Personal views and nonexistent/malformed IDs cannot be workspace defaults."""
        owner = User(
            email=f"views-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x"
        )
        session.add(owner)
        await session.flush()

        personal_case_view = CaseView(
            workspace_id=svc_workspace.id,
            owner_id=owner.id,
            name="My private view",
            visibility=ViewVisibility.PERSONAL,
            query={},
        )
        session.add(personal_case_view)
        await session.commit()

        with pytest.raises(
            TracecatValidationError,
            match="must be a built-in or workspace-shared",
        ):
            await service.update_workspace(
                svc_workspace,
                WorkspaceUpdate(
                    settings=WorkspaceSettingsUpdate(
                        default_case_view_id=str(personal_case_view.id)
                    )
                ),
            )

        with pytest.raises(
            TracecatValidationError,
            match="must be a built-in or workspace-shared",
        ):
            await service.update_workspace(
                svc_workspace,
                WorkspaceUpdate(
                    settings=WorkspaceSettingsUpdate(default_run_view_id="not-a-uuid")
                ),
            )

        with pytest.raises(
            TracecatValidationError,
            match="must be a built-in or workspace-shared",
        ):
            await service.update_workspace(
                svc_workspace,
                WorkspaceUpdate(
                    settings=WorkspaceSettingsUpdate(
                        default_session_view_id=str(uuid.uuid4())
                    )
                ),
            )

    async def test_deleting_or_privatizing_default_view_clears_workspace_setting(
        self,
        session: AsyncSession,
        service: WorkspaceService,
        svc_workspace: Workspace,
        svc_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Deleting or making a default view personal clears the workspace setting."""

        async def _always_entitled(self: object, entitlement: object) -> bool:
            return True

        monkeypatch.setattr(BaseOrgService, "has_entitlement", _always_entitled)

        owner = User(
            email=f"views-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x"
        )
        session.add(owner)
        await session.flush()
        owner_role = svc_role.model_copy(update={"user_id": owner.id})

        case_view = CaseView(
            workspace_id=svc_workspace.id,
            owner_id=owner.id,
            name="Default cases",
            visibility=ViewVisibility.WORKSPACE,
            query={},
        )
        run_view = WorkflowRunView(
            workspace_id=svc_workspace.id,
            owner_id=owner.id,
            name="Default runs",
            visibility=ViewVisibility.WORKSPACE,
            query={},
        )
        session_view = AgentSessionView(
            workspace_id=svc_workspace.id,
            owner_id=owner.id,
            name="Default sessions",
            visibility=ViewVisibility.WORKSPACE,
            query={},
        )
        session.add_all([case_view, run_view, session_view])
        await session.commit()

        await service.update_workspace(
            svc_workspace,
            WorkspaceUpdate(
                settings=WorkspaceSettingsUpdate(
                    default_case_view_id=str(case_view.id),
                    default_run_view_id=str(run_view.id),
                    default_session_view_id=str(session_view.id),
                )
            ),
        )

        # Privatizing case view clears default_case_view_id
        case_views_svc = CaseViewsService(session=session, role=owner_role)
        await case_views_svc.update_view(
            case_view.id, CaseViewUpdate(visibility=CaseViewVisibility.PERSONAL)
        )

        # Deleting run view clears default_run_view_id
        run_views_svc = WorkflowRunViewsService(session=session, role=owner_role)
        await run_views_svc.delete_view(run_view.id)

        # Privatizing session view clears default_session_view_id
        session_views_svc = AgentSessionViewsService(session=session, role=owner_role)
        await session_views_svc.update_view(
            session_view.id,
            ViewUpdate(visibility=ViewVisibility.PERSONAL),
        )

        await session.refresh(svc_workspace)
        assert svc_workspace.settings["default_case_view_id"] is None
        assert svc_workspace.settings["default_run_view_id"] is None
        assert svc_workspace.settings["default_session_view_id"] is None


def test_workspace_settings_update_validates_git_url() -> None:
    """Workspace settings apply the shared Git SSH URL regex."""
    valid_url = "git+ssh://git@github.com/org/repo.git"
    assert WorkspaceSettingsUpdate(git_repo_url=valid_url).git_repo_url == valid_url

    with pytest.raises(ValueError, match="Must be a valid Git SSH URL"):
        WorkspaceSettingsUpdate(git_repo_url="https://github.com/org/repo.git")


def test_workspace_settings_update_limits_case_comment_tabs() -> None:
    """Only non-Comments tabs that render inline content can show comments."""
    settings = WorkspaceSettingsUpdate.model_validate(
        {"case_comment_tabs": ["description", "activity"]}
    )
    assert settings.case_comment_tabs == [
        CaseCommentTab.DESCRIPTION,
        CaseCommentTab.ACTIVITY,
    ]

    for tab in ("comments", "agent-sessions"):
        with pytest.raises(ValueError):
            WorkspaceSettingsUpdate.model_validate({"case_comment_tabs": [tab]})


def test_workspace_settings_update_accepts_bitbucket() -> None:
    assert (
        WorkspaceSettingsUpdate(git_provider=VcsProvider.BITBUCKET).git_provider
        is VcsProvider.BITBUCKET
    )
