"""Tests for platform-level admin user service behavior."""

from __future__ import annotations

import uuid
from typing import cast
from unittest.mock import patch

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped
from tracecat_ee.admin.users.schemas import AdminUserCreate
from tracecat_ee.admin.users.service import AdminUserService

from tests.support.membership import grant_org_membership, grant_workspace_membership
from tracecat import config
from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.service import AuditService
from tracecat.auth.schemas import UserRole
from tracecat.auth.types import PlatformRole
from tracecat.cases.enums import (
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseViewVisibility,
)
from tracecat.change_sets.enums import ChangeActorType
from tracecat.db.models import (
    AccessToken,
    Case,
    CaseEventChange,
    CaseView,
    ChangeSet,
    LegacyMembership,
    Membership,
    Organization,
    OrganizationMembership,
    User,
    UserRoleAssignment,
    Workspace,
)
from tracecat.db.models import Role as DBRole

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
def platform_role() -> PlatformRole:
    return PlatformRole(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
    )


@pytest.mark.anyio
async def test_create_user_creates_platform_user_without_memberships(
    session: AsyncSession,
    platform_role: PlatformRole,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    service = AdminUserService(session, role=platform_role)
    params = AdminUserCreate(
        email="platform-user@example.com",
        password="this-is-a-strong-password",
        first_name="Platform",
        last_name="User",
        is_superuser=False,
    )

    created = await service.create_user(params)

    user_result = await session.execute(
        select(User).where(cast(Mapped[uuid.UUID], User.id) == created.id)
    )
    user = user_result.scalar_one()
    assert user.email == params.email
    assert user.first_name == params.first_name
    assert user.last_name == params.last_name
    assert user.role == UserRole.BASIC
    assert user.is_verified is True
    assert user.is_active is True
    assert user.is_superuser is False
    assert user.hashed_password != params.password

    org_membership_result = await session.execute(
        select(func.count())
        .select_from(OrganizationMembership)
        .where(OrganizationMembership.user_id == created.id)
    )
    org_membership_count = org_membership_result.scalar_one()
    assert org_membership_count == 0

    workspace_membership_result = await session.execute(
        select(func.count())
        .select_from(Membership)
        .where(
            Membership.user_id == created.id,
            Membership.workspace_id.is_not(None),
        )
    )
    workspace_membership_count = workspace_membership_result.scalar_one()
    assert workspace_membership_count == 0


@pytest.mark.anyio
async def test_create_user_respects_superuser_flag(
    session: AsyncSession,
    platform_role: PlatformRole,
) -> None:
    service = AdminUserService(session, role=platform_role)
    params = AdminUserCreate(
        email="platform-superuser@example.com",
        password="this-is-a-strong-password",
        is_superuser=True,
    )

    created = await service.create_user(params)

    user_result = await session.execute(
        select(User).where(cast(Mapped[uuid.UUID], User.id) == created.id)
    )
    user = user_result.scalar_one()
    assert user.is_superuser is True


@pytest.mark.anyio
async def test_admin_user_audit_logs_target_user_ids(
    session: AsyncSession,
    platform_role: PlatformRole,
) -> None:
    service = AdminUserService(session, role=platform_role)
    create_event_calls: list[dict[str, object]] = []

    async def mock_create_event(*args, **kwargs):
        create_event_calls.append(kwargs)

    with patch.object(AuditService, "create_event", side_effect=mock_create_event):
        created = await service.create_user(
            AdminUserCreate(
                email="audit-created-user@example.com",
                password="this-is-a-strong-password",
                is_superuser=False,
            )
        )
        promoted = await service.create_user(
            AdminUserCreate(
                email="audit-promoted-user@example.com",
                password="this-is-a-strong-password",
                is_superuser=False,
            )
        )
        await service.promote_superuser(promoted.id)
        current_superuser = await service.create_user(
            AdminUserCreate(
                email="audit-current-superuser@example.com",
                password="this-is-a-strong-password",
                is_superuser=True,
            )
        )
        demoted = await service.create_user(
            AdminUserCreate(
                email="audit-demoted-user@example.com",
                password="this-is-a-strong-password",
                is_superuser=True,
            )
        )
        await service.demote_superuser(demoted.id, current_superuser.id)

    success_events = {
        (call["action"], call["resource_id"])
        for call in create_event_calls
        if call["status"] == AuditEventStatus.SUCCESS
    }
    assert ("create", created.id) in success_events
    assert ("promote", promoted.id) in success_events
    assert ("demote", demoted.id) in success_events


@pytest.mark.anyio
async def test_create_user_provisions_default_org_in_single_tenant(
    session: AsyncSession,
    platform_role: PlatformRole,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    service = AdminUserService(session, role=platform_role)
    params = AdminUserCreate(
        email="single-tenant-user@example.com",
        password="this-is-a-strong-password",
        is_superuser=False,
    )

    created = await service.create_user(params)

    membership_count = await session.scalar(
        select(func.count())
        .select_from(OrganizationMembership)
        .where(OrganizationMembership.user_id == created.id)
    )
    role_slug = await session.scalar(
        select(DBRole.slug)
        .join(UserRoleAssignment, UserRoleAssignment.role_id == DBRole.id)
        .where(
            UserRoleAssignment.user_id == created.id,
            UserRoleAssignment.workspace_id.is_(None),
        )
    )
    workspace_membership_count = await session.scalar(
        select(func.count())
        .select_from(Membership)
        .where(
            Membership.user_id == created.id,
            Membership.workspace_id.is_not(None),
        )
    )

    assert membership_count == 1
    # Membership alone carries the scope floor; no org-wide role is written.
    assert role_slug is None
    assert workspace_membership_count == 0


@pytest.mark.anyio
async def test_promote_superuser_provisions_owner_in_single_tenant(
    session: AsyncSession,
    platform_role: PlatformRole,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    service = AdminUserService(session, role=platform_role)
    created = await service.create_user(
        AdminUserCreate(
            email="promoted-single-tenant-user@example.com",
            password="this-is-a-strong-password",
            is_superuser=False,
        )
    )

    await service.promote_superuser(created.id)

    role_slug = await session.scalar(
        select(DBRole.slug)
        .join(UserRoleAssignment, UserRoleAssignment.role_id == DBRole.id)
        .where(
            UserRoleAssignment.user_id == created.id,
            UserRoleAssignment.workspace_id.is_(None),
        )
    )
    assert role_slug == "organization-owner"


@pytest.mark.anyio
async def test_create_user_rejects_duplicate_email(
    session: AsyncSession,
    platform_role: PlatformRole,
) -> None:
    service = AdminUserService(session, role=platform_role)
    params = AdminUserCreate(
        email="duplicate@example.com",
        password="this-is-a-strong-password",
    )

    await service.create_user(params)

    with pytest.raises(ValueError, match="already exists"):
        await service.create_user(params)


@pytest.mark.anyio
async def test_create_user_rejects_case_variant_duplicate_email(
    session: AsyncSession,
    platform_role: PlatformRole,
) -> None:
    service = AdminUserService(session, role=platform_role)
    await service.create_user(
        AdminUserCreate(
            email="first.last@example.com",
            password="this-is-a-strong-password",
        )
    )

    with pytest.raises(ValueError, match="already exists"):
        await service.create_user(
            AdminUserCreate(
                email="First.Last@example.com",
                password="this-is-a-strong-password",
            )
        )


@pytest.mark.anyio
async def test_delete_user_clears_sessions_and_memberships(
    session: AsyncSession,
    platform_role: PlatformRole,
) -> None:
    service = AdminUserService(session, role=platform_role)
    org = Organization(
        id=uuid.uuid4(),
        name="Delete User Org",
        slug=f"delete-user-org-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    user = User(
        id=uuid.uuid4(),
        email="delete-me@example.com",
        hashed_password="hashed",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add_all([org, user])
    await session.flush()
    workspace = Workspace(
        id=uuid.uuid4(),
        name="Delete User Workspace",
        organization_id=org.id,
    )
    session.add(workspace)
    await session.flush()
    token = AccessToken(token=f"token-{uuid.uuid4().hex}", user_id=user.id)
    session.add(token)
    await grant_org_membership(session, user_id=user.id, organization_id=org.id)
    await grant_workspace_membership(
        session,
        user_id=user.id,
        organization_id=org.id,
        workspace_id=workspace.id,
    )
    session.add(LegacyMembership(user_id=user.id, workspace_id=workspace.id))
    await session.commit()

    token_id = token.id
    user_id = user.id

    await service.delete_user(user_id, current_user_id=platform_role.user_id)

    assert (
        await session.scalar(
            select(User).where(cast(Mapped[uuid.UUID], User.id) == user_id)
        )
        is None
    )
    assert (
        await session.scalar(select(AccessToken).where(AccessToken.id == token_id))
        is None
    )
    assert (
        await session.scalar(select(Membership).where(Membership.user_id == user_id))
        is None
    )
    assert (
        await session.scalar(
            select(OrganizationMembership).where(
                OrganizationMembership.user_id == user_id,
            )
        )
        is None
    )
    # Rows older app versions wrote to the legacy table are removed before the user (non-cascading FK).
    assert (
        await session.scalar(
            select(LegacyMembership).where(LegacyMembership.user_id == user_id)
        )
        is None
    )


@pytest.mark.anyio
async def test_delete_user_removes_personal_case_views_only(
    session: AsyncSession,
    platform_role: PlatformRole,
) -> None:
    service = AdminUserService(session, role=platform_role)
    org = Organization(
        id=uuid.uuid4(),
        name="Delete View Owner Org",
        slug=f"delete-view-owner-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    user = User(
        id=uuid.uuid4(),
        email="view-owner@example.com",
        hashed_password="hashed",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add_all([org, user])
    await session.flush()
    workspace = Workspace(
        id=uuid.uuid4(), name="Delete View Owner Workspace", organization_id=org.id
    )
    session.add(workspace)
    await session.flush()
    personal, shared = (
        CaseView(
            workspace_id=workspace.id,
            owner_id=user.id,
            name=f"{visibility} view",
            visibility=visibility,
            query={},
        )
        for visibility in (CaseViewVisibility.PERSONAL, CaseViewVisibility.WORKSPACE)
    )
    session.add_all([personal, shared])
    await session.commit()
    personal_id, shared_id = personal.id, shared.id

    await service.delete_user(user.id, current_user_id=platform_role.user_id)

    # Nobody else could reach the personal view, so it goes with its owner.
    assert (
        await session.scalar(select(CaseView).where(CaseView.id == personal_id)) is None
    )
    # The shared view stays for the workspace; the database clears its owner.
    kept = (
        await session.execute(
            select(CaseView.id, CaseView.owner_id).where(CaseView.id == shared_id)
        )
    ).one_or_none()
    assert kept is not None
    assert kept.owner_id is None


@pytest.mark.anyio
async def test_delete_user_rejects_self(
    session: AsyncSession,
    platform_role: PlatformRole,
) -> None:
    service = AdminUserService(session, role=platform_role)

    with pytest.raises(ValueError, match="Cannot delete yourself"):
        await service.delete_user(
            platform_role.user_id, current_user_id=platform_role.user_id
        )


@pytest.mark.anyio
async def test_delete_user_rejects_last_superuser(
    session: AsyncSession,
    platform_role: PlatformRole,
) -> None:
    service = AdminUserService(session, role=platform_role)
    await session.execute(update(User).values(is_superuser=False))
    user = User(
        id=uuid.uuid4(),
        email="last-superuser@example.com",
        hashed_password="hashed",
        role=UserRole.ADMIN,
        is_active=True,
        is_superuser=True,
        is_verified=True,
    )
    session.add(user)
    await session.commit()

    with pytest.raises(ValueError, match="Cannot delete the last superuser"):
        await service.delete_user(user.id, current_user_id=platform_role.user_id)


@pytest.mark.anyio
async def test_delete_user_records_cleared_case_assignee(
    session: AsyncSession,
    platform_role: PlatformRole,
) -> None:
    service = AdminUserService(session, role=platform_role)
    org = Organization(
        id=uuid.uuid4(),
        name="Delete Assignee Org",
        slug=f"delete-assignee-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    user = User(
        id=uuid.uuid4(),
        email="assignee@example.com",
        hashed_password="hashed",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add_all([org, user])
    await session.flush()
    workspace = Workspace(
        id=uuid.uuid4(), name="Delete Assignee Workspace", organization_id=org.id
    )
    session.add(workspace)
    await session.flush()
    case = Case(
        workspace_id=workspace.id,
        summary="Assigned",
        description="",
        priority=CasePriority.LOW,
        severity=CaseSeverity.LOW,
        status=CaseStatus.NEW,
        assignee_id=user.id,
    )
    session.add(case)
    await session.commit()
    case_id, user_id = case.id, user.id

    await service.delete_user(user_id, current_user_id=platform_role.user_id)

    # The foreign key cleared the assignee, and the case records it, credited
    # to the platform admin who deleted the user.
    assert (
        await session.scalar(select(Case.assignee_id).where(Case.id == case_id)) is None
    )
    line = (
        await session.execute(
            select(CaseEventChange, ChangeSet)
            .join(ChangeSet, ChangeSet.id == CaseEventChange.change_set_id)
            .where(CaseEventChange.case_id == case_id)
        )
    ).one()
    change, change_set = line.tuple()
    assert (change.field_key, change.old_value, change.new_value) == (
        "assignee",
        str(user_id),
        None,
    )
    assert change_set.actor_type == ChangeActorType.USER
    assert change_set.actor_id == platform_role.user_id
