"""Unit tests for MembershipService."""

import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support.membership import (
    grant_org_membership,
    grant_workspace_membership,
    seed_external_group,
    seed_external_group_members,
    seed_external_user,
)
from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.authz.membership import ensure_member
from tracecat.authz.scopes import ADMIN_SCOPES, EDITOR_SCOPES, ORG_ADMIN_SCOPES
from tracecat.authz.seeding import seed_system_scopes
from tracecat.authz.service import MembershipService
from tracecat.db.models import (
    ExternalGroupMapping,
    Group,
    GroupMember,
    GroupRoleAssignment,
    Membership,
    Organization,
    OrganizationMembership,
    RoleScope,
    Scope,
    User,
    UserRoleAssignment,
    WebAuthnCredential,
    Workspace,
)
from tracecat.db.models import Role as DBRole
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
)
from tracecat.workspaces.schemas import WorkspaceMembershipCreate

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]


@pytest.fixture
async def organization(session: AsyncSession) -> Organization:
    """Create a test organization."""
    org = Organization(
        id=uuid.uuid4(),
        name="Test Org",
        slug=f"test-org-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    session.add(org)
    await session.commit()
    await session.refresh(org)
    return org


@pytest.fixture
async def workspace(session: AsyncSession, organization: Organization) -> Workspace:
    """Create a test workspace."""
    ws = Workspace(
        id=uuid.uuid4(),
        name="Test Workspace",
        organization_id=organization.id,
    )
    session.add(ws)
    await session.commit()
    await session.refresh(ws)
    return ws


@pytest.fixture
async def actor_user(session: AsyncSession) -> User:
    """Create the acting user for membership operations."""
    user = User(
        id=uuid.uuid4(),
        email=f"actor-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="hashed",
        role=UserRole.ADMIN,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


@pytest.fixture
async def member_user(session: AsyncSession) -> User:
    """Create the target workspace member user."""
    user = User(
        id=uuid.uuid4(),
        email=f"member-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="hashed",
        role=UserRole.BASIC,
        is_active=True,
        is_superuser=False,
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


@pytest.fixture
async def workspace_editor_role(
    session: AsyncSession, organization: Organization
) -> DBRole:
    """Create the default workspace-editor role required by create_membership."""
    role = DBRole(
        id=uuid.uuid4(),
        name="Workspace Editor",
        slug="workspace-editor",
        description="Default editor role",
        organization_id=organization.id,
    )
    session.add(role)
    await session.commit()
    await session.refresh(role)
    return role


@pytest.fixture
def actor_role(
    organization: Organization, workspace: Workspace, actor_user: User
) -> Role:
    """Create a role with scopes required for membership management."""
    return Role(
        type="user",
        user_id=actor_user.id,
        organization_id=organization.id,
        workspace_id=workspace.id,
        service_id="tracecat-api",
        # Presets no longer carry the add scope; API callers hold it explicitly.
        scopes=ADMIN_SCOPES | {"workspace:member:invite"},
    )


@pytest.fixture
def membership_service(session: AsyncSession, actor_role: Role) -> MembershipService:
    """Create MembershipService under a role with admin workspace scopes."""
    return MembershipService(session=session, role=actor_role)


async def test_delete_membership_removes_membership_and_assignment(
    session: AsyncSession,
    membership_service: MembershipService,
    organization: Organization,
    workspace: Workspace,
    member_user: User,
    actor_user: User,
    workspace_editor_role: DBRole,
) -> None:
    """Deleting membership should also delete workspace direct role assignment."""
    await ensure_member(session, organization.id, member_user.id)
    session.add(
        UserRoleAssignment(
            organization_id=organization.id,
            user_id=member_user.id,
            workspace_id=workspace.id,
            role_id=workspace_editor_role.id,
            assigned_by=actor_user.id,
        )
    )
    await session.commit()

    await membership_service.delete_membership(
        workspace_id=workspace.id,
        user_id=member_user.id,
    )

    membership = await session.scalar(
        select(Membership).where(
            Membership.workspace_id == workspace.id,
            Membership.user_id == member_user.id,
        )
    )
    assignment = await session.scalar(
        select(UserRoleAssignment).where(
            UserRoleAssignment.workspace_id == workspace.id,
            UserRoleAssignment.user_id == member_user.id,
        )
    )

    assert membership is None
    assert assignment is None


async def test_delete_membership_removes_orphan_assignment(
    session: AsyncSession,
    membership_service: MembershipService,
    organization: Organization,
    workspace: Workspace,
    member_user: User,
    actor_user: User,
    workspace_editor_role: DBRole,
) -> None:
    """Delete should clean orphan assignments even when membership row is missing."""
    await ensure_member(session, organization.id, member_user.id)
    session.add(
        UserRoleAssignment(
            organization_id=organization.id,
            user_id=member_user.id,
            workspace_id=workspace.id,
            role_id=workspace_editor_role.id,
            assigned_by=actor_user.id,
        )
    )
    await session.commit()

    await membership_service.delete_membership(
        workspace_id=workspace.id,
        user_id=member_user.id,
    )

    assignment = await session.scalar(
        select(UserRoleAssignment).where(
            UserRoleAssignment.workspace_id == workspace.id,
            UserRoleAssignment.user_id == member_user.id,
        )
    )

    assert assignment is None


async def test_create_membership_duplicate_raises_conflict(
    session: AsyncSession,
    membership_service: MembershipService,
    workspace: Workspace,
    member_user: User,
    workspace_editor_role: DBRole,
) -> None:
    """Creating an existing membership should raise an integrity conflict."""
    assert workspace_editor_role.slug == "workspace-editor"
    await grant_workspace_membership(
        session,
        user_id=member_user.id,
        organization_id=workspace.organization_id,
        workspace_id=workspace.id,
    )
    await session.commit()

    with pytest.raises(TracecatConflictError):
        await membership_service.create_membership(
            workspace_id=workspace.id,
            params=WorkspaceMembershipCreate(user_id=member_user.id),
        )


async def test_create_membership_rejects_non_org_member(
    session: AsyncSession,
    membership_service: MembershipService,
    workspace: Workspace,
    member_user: User,
    workspace_editor_role: DBRole,
) -> None:
    """Workspace add must not admit a user who is not already in the org."""
    assert workspace_editor_role.slug == "workspace-editor"

    with pytest.raises(TracecatNotFoundError):
        await membership_service.create_membership(
            workspace_id=workspace.id,
            params=WorkspaceMembershipCreate(user_id=member_user.id),
        )

    assert (
        await session.execute(
            select(OrganizationMembership.user_id).where(
                OrganizationMembership.user_id == member_user.id,
                OrganizationMembership.organization_id == workspace.organization_id,
            )
        )
    ).scalar_one_or_none() is None


async def test_create_membership_allows_existing_org_member(
    session: AsyncSession,
    membership_service: MembershipService,
    workspace: Workspace,
    member_user: User,
    workspace_editor_role: DBRole,
) -> None:
    """An existing org member can be added to a workspace."""
    assert workspace_editor_role.slug == "workspace-editor"
    await ensure_member(session, workspace.organization_id, member_user.id)
    await session.commit()

    await membership_service.create_membership(
        workspace_id=workspace.id,
        params=WorkspaceMembershipCreate(user_id=member_user.id),
    )

    assert (
        await session.execute(
            select(Membership).where(
                Membership.user_id == member_user.id,
                Membership.workspace_id == workspace.id,
            )
        )
    ).scalar_one_or_none() is not None


@pytest.fixture
async def scoped_workspace_editor_role(
    session: AsyncSession,
    organization: Organization,
    workspace_editor_role: DBRole,
) -> DBRole:
    """Attach real editor scopes to the default role.

    Without backing RoleScope rows the grant ceiling is vacuous, so escalation
    through membership creation would go unnoticed.
    """
    await seed_system_scopes(session)
    result = await session.execute(
        select(Scope).where(Scope.name.in_(sorted(EDITOR_SCOPES)))
    )
    for scope in result.scalars().all():
        session.add(RoleScope(role_id=workspace_editor_role.id, scope_id=scope.id))
    await session.commit()
    return workspace_editor_role


async def test_create_membership_rejects_inviter_without_editor_scopes(
    session: AsyncSession,
    organization: Organization,
    workspace: Workspace,
    actor_user: User,
    member_user: User,
    scoped_workspace_editor_role: DBRole,
) -> None:
    """A caller holding only the invite scope cannot grant the editor role.

    Membership creation assigns workspace-editor, so an unbounded write would
    let a single scope escalate into the full editor scope set.
    """
    inviter_role = DBRole(
        id=uuid.uuid4(),
        name="Inviter Only",
        slug=None,
        organization_id=organization.id,
    )
    session.add(inviter_role)
    await session.flush()
    invite_scope = (
        (
            await session.execute(
                select(Scope).where(Scope.name == "workspace:member:invite")
            )
        )
        .scalars()
        .one()
    )
    session.add(RoleScope(role_id=inviter_role.id, scope_id=invite_scope.id))
    await ensure_member(session, organization.id, actor_user.id)
    session.add(
        UserRoleAssignment(
            organization_id=organization.id,
            user_id=actor_user.id,
            workspace_id=workspace.id,
            role_id=inviter_role.id,
        )
    )
    await session.commit()

    service = MembershipService(
        session=session,
        role=Role(
            type="user",
            user_id=actor_user.id,
            organization_id=organization.id,
            workspace_id=workspace.id,
            service_id="tracecat-api",
            scopes=frozenset({"workspace:member:invite"}),
        ),
    )

    with pytest.raises(
        TracecatAuthorizationError,
        match="Cannot grant scopes not held by the caller",
    ):
        await service.create_membership(
            workspace_id=workspace.id,
            params=WorkspaceMembershipCreate(user_id=member_user.id),
        )


async def test_create_membership_allows_admin_inviter(
    session: AsyncSession,
    membership_service: MembershipService,
    workspace: Workspace,
    member_user: User,
    scoped_workspace_editor_role: DBRole,
    organization: Organization,
    actor_user: User,
) -> None:
    """An admin inviter still grants membership once the ceiling applies."""
    # The grant admits an existing org member to a workspace, not an outsider.
    await grant_org_membership(
        session, user_id=member_user.id, organization_id=organization.id
    )
    admin_role = DBRole(
        id=uuid.uuid4(),
        name="Workspace Admin",
        slug=None,
        organization_id=organization.id,
    )
    session.add(admin_role)
    await session.flush()
    result = await session.execute(
        select(Scope).where(Scope.name.in_(sorted(ADMIN_SCOPES)))
    )
    for scope in result.scalars().all():
        session.add(RoleScope(role_id=admin_role.id, scope_id=scope.id))
    await ensure_member(session, organization.id, actor_user.id)
    await ensure_member(session, organization.id, member_user.id)
    session.add(
        UserRoleAssignment(
            organization_id=organization.id,
            user_id=actor_user.id,
            workspace_id=workspace.id,
            role_id=admin_role.id,
        )
    )
    await session.commit()

    await membership_service.create_membership(
        workspace_id=workspace.id,
        params=WorkspaceMembershipCreate(user_id=member_user.id),
    )

    membership = (
        await session.execute(
            select(Membership).where(
                Membership.user_id == member_user.id,
                Membership.workspace_id == workspace.id,
            )
        )
    ).scalar_one_or_none()
    assert membership is not None


async def test_create_membership_allows_org_admin_inviter(
    session: AsyncSession,
    organization: Organization,
    workspace: Workspace,
    member_user: User,
    actor_user: User,
    scoped_workspace_editor_role: DBRole,
) -> None:
    """An org admin adds an org member without holding workspace:member:invite."""
    assert "workspace:member:invite" not in ORG_ADMIN_SCOPES
    org_admin_role = DBRole(
        id=uuid.uuid4(),
        name="Organization Admin",
        slug=None,
        organization_id=organization.id,
    )
    session.add(org_admin_role)
    await session.flush()
    result = await session.execute(
        select(Scope).where(Scope.name.in_(sorted(ORG_ADMIN_SCOPES)))
    )
    for scope in result.scalars().all():
        session.add(RoleScope(role_id=org_admin_role.id, scope_id=scope.id))
    await ensure_member(session, organization.id, actor_user.id)
    await ensure_member(session, organization.id, member_user.id)
    session.add(
        UserRoleAssignment(
            organization_id=organization.id,
            user_id=actor_user.id,
            workspace_id=None,
            role_id=org_admin_role.id,
        )
    )
    await session.commit()

    service = MembershipService(
        session=session,
        role=Role(
            type="user",
            user_id=actor_user.id,
            organization_id=organization.id,
            workspace_id=workspace.id,
            service_id="tracecat-api",
            scopes=ORG_ADMIN_SCOPES,
        ),
    )
    await service.create_membership(
        workspace_id=workspace.id,
        params=WorkspaceMembershipCreate(user_id=member_user.id),
    )

    assert (
        await session.execute(
            select(Membership).where(
                Membership.user_id == member_user.id,
                Membership.workspace_id == workspace.id,
            )
        )
    ).scalar_one_or_none() is not None


async def test_list_workspace_members_reports_each_path_once(
    session: AsyncSession,
    membership_service: MembershipService,
    organization: Organization,
    workspace: Workspace,
    member_user: User,
    actor_user: User,
    workspace_editor_role: DBRole,
) -> None:
    """One row per member; a direct assignment outranks a group grant."""
    group_role = DBRole(
        name="Reviewer",
        slug=None,
        description=None,
        organization_id=organization.id,
    )
    group = Group(name="Reviewers", organization_id=organization.id)
    session.add_all([group_role, group])
    await session.flush()
    # actor_user: group only. member_user: group and direct.
    await ensure_member(session, organization.id, actor_user.id)
    await ensure_member(session, organization.id, member_user.id)
    session.add_all(
        [
            GroupMember(
                group_id=group.id,
                user_id=actor_user.id,
                organization_id=organization.id,
            ),
            GroupMember(
                group_id=group.id,
                user_id=member_user.id,
                organization_id=organization.id,
            ),
            GroupRoleAssignment(
                organization_id=organization.id,
                group_id=group.id,
                workspace_id=workspace.id,
                role_id=group_role.id,
            ),
        ]
    )
    await grant_workspace_membership(
        session,
        user_id=member_user.id,
        organization_id=organization.id,
        workspace_id=workspace.id,
    )
    await session.commit()

    members = await membership_service.list_workspace_members(workspace.id)

    by_user = {m.user_id: m for m in members}
    assert len(members) == len(by_user) == 2
    assert by_user[actor_user.id].role_name == "Reviewer"
    assert by_user[member_user.id].role_name == workspace_editor_role.name
    # The winning path is what via_group reports.
    assert by_user[actor_user.id].via_group is True
    assert by_user[member_user.id].via_group is False


async def test_list_workspace_members_shows_mfa_only_to_member_managers(
    session: AsyncSession,
    actor_role: Role,
    organization: Organization,
    workspace: Workspace,
    member_user: User,
    actor_user: User,
) -> None:
    """Workspace member managers see enrollment state; viewers do not."""
    for user in (actor_user, member_user):
        await grant_workspace_membership(
            session,
            user_id=user.id,
            organization_id=organization.id,
            workspace_id=workspace.id,
        )
    session.add(
        WebAuthnCredential(
            user_id=member_user.id,
            credential_id=uuid.uuid4().bytes,
            public_key=b"pk",
            sign_count=0,
            aaguid=uuid.UUID(int=0),
            name="Key",
        )
    )
    await session.commit()

    admin_role = actor_role.model_copy(
        update={"scopes": frozenset({"workspace:member:remove"})}
    )
    admin_members = await MembershipService(
        session, role=admin_role
    ).list_workspace_members(workspace.id)
    admin_by_user = {member.user_id: member for member in admin_members}
    assert admin_by_user[member_user.id].mfa_enabled is True
    assert admin_by_user[actor_user.id].mfa_enabled is False

    viewer_role = actor_role.model_copy(
        update={"scopes": frozenset({"workspace:member:read"})}
    )
    viewer_members = await MembershipService(
        session, role=viewer_role
    ).list_workspace_members(workspace.id)
    assert {member.mfa_enabled for member in viewer_members} == {None}


@pytest.mark.parametrize("idp_managed", [False, True])
async def test_delete_membership_rejects_when_group_grant_remains(
    idp_managed: bool,
    session: AsyncSession,
    membership_service: MembershipService,
    organization: Organization,
    workspace: Workspace,
    member_user: User,
    actor_user: User,
    workspace_editor_role: DBRole,
) -> None:
    """A workspace-scoped group grant blocks the delete and mutates nothing."""
    group_role = DBRole(
        name="Reviewer",
        slug=None,
        description=None,
        organization_id=organization.id,
    )
    group = Group(name="Reviewers", organization_id=organization.id)
    session.add_all([group_role, group])
    await session.flush()
    await ensure_member(session, organization.id, member_user.id)
    session.add_all(
        [
            GroupMember(
                group_id=group.id,
                user_id=member_user.id,
                organization_id=organization.id,
            ),
            GroupRoleAssignment(
                organization_id=organization.id,
                group_id=group.id,
                workspace_id=workspace.id,
                role_id=group_role.id,
            ),
            UserRoleAssignment(
                organization_id=organization.id,
                user_id=member_user.id,
                workspace_id=workspace.id,
                role_id=workspace_editor_role.id,
                assigned_by=actor_user.id,
            ),
        ]
    )
    if idp_managed:
        await session.execute(
            delete(GroupMember).where(GroupMember.group_id == group.id)
        )
        external_group = await seed_external_group(
            session, organization_id=organization.id, external_id="mapped-group"
        )
        external_user_id = await seed_external_user(
            session, organization_id=organization.id, user_id=member_user.id
        )
        await seed_external_group_members(
            session,
            external_group_id=external_group.id,
            external_user_ids=[external_user_id],
        )
        session.add(
            ExternalGroupMapping(
                organization_id=organization.id,
                external_group_id=external_group.id,
                group_id=group.id,
            )
        )
    await session.commit()

    with pytest.raises(TracecatConflictError, match="Reviewers"):
        await membership_service.delete_membership(
            workspace_id=workspace.id,
            user_id=member_user.id,
        )

    assignment = await session.scalar(
        select(UserRoleAssignment).where(
            UserRoleAssignment.workspace_id == workspace.id,
            UserRoleAssignment.user_id == member_user.id,
        )
    )
    assert assignment is not None


@pytest.mark.parametrize("source", ["direct", "group", "direct_and_workspace_group"])
async def test_delete_membership_rejects_when_org_wide_workspace_role_remains(
    source: str,
    session: AsyncSession,
    membership_service: MembershipService,
    organization: Organization,
    workspace: Workspace,
    member_user: User,
    actor_user: User,
    workspace_editor_role: DBRole,
) -> None:
    """An org-wide workspace role keeps presence, so the delete is refused."""
    await ensure_member(session, organization.id, member_user.id)
    session.add(
        UserRoleAssignment(
            organization_id=organization.id,
            user_id=member_user.id,
            workspace_id=workspace.id,
            role_id=workspace_editor_role.id,
            assigned_by=actor_user.id,
        )
    )
    group_name = "Everywhere" if source == "group" else "Reviewers"
    group = Group(name=group_name, organization_id=organization.id)
    session.add(group)
    await session.flush()
    if source != "direct":
        session.add_all(
            [
                GroupMember(
                    group_id=group.id,
                    user_id=member_user.id,
                    organization_id=organization.id,
                ),
                GroupRoleAssignment(
                    organization_id=organization.id,
                    group_id=group.id,
                    workspace_id=None if source == "group" else workspace.id,
                    role_id=workspace_editor_role.id,
                ),
            ]
        )
    if source != "group":
        session.add(
            UserRoleAssignment(
                organization_id=organization.id,
                user_id=member_user.id,
                workspace_id=None,
                role_id=workspace_editor_role.id,
            )
        )
    await session.commit()
    workspace_id, user_id, group_id = workspace.id, member_user.id, group.id

    # The org-wide grant is reported even when a workspace group also remains.
    with pytest.raises(
        TracecatConflictError,
        match="every workspace through group 'Everywhere'"
        if source == "group"
        else "every workspace. Change their organization-wide role",
    ):
        await membership_service.delete_membership(
            workspace_id=workspace_id, user_id=user_id
        )
    await session.rollback()

    assert await session.scalar(
        select(UserRoleAssignment.id).where(
            UserRoleAssignment.workspace_id == workspace_id,
            UserRoleAssignment.user_id == user_id,
        )
    )
    if source == "group":
        assert await session.scalar(
            select(GroupRoleAssignment.id).where(
                GroupRoleAssignment.group_id == group_id,
                GroupRoleAssignment.workspace_id.is_(None),
            )
        )
    else:
        assert await session.scalar(
            select(UserRoleAssignment.id).where(
                UserRoleAssignment.user_id == user_id,
                UserRoleAssignment.workspace_id.is_(None),
            )
        )
