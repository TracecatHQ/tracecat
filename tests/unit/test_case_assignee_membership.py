"""Case and task assignees must be active workspace members or org owners/admins."""

import uuid
from typing import Literal

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.shared import add_workspace_member
from tracecat.auth.types import Role
from tracecat.authz.membership import ensure_member
from tracecat.authz.seeding import seed_system_roles_for_org, seed_system_scopes
from tracecat.authz.service import (
    MembershipService,
    is_assignable_to_workspace,
    workspace_membership_exists,
)
from tracecat.cases import internal_router
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import (
    CaseCreate,
    CaseTaskCreate,
    CaseTaskUpdate,
    CaseUpdate,
)
from tracecat.cases.service import CasesService, CaseTasksService
from tracecat.contexts import ctx_role
from tracecat.db.models import (
    Case,
    ExternalGroup,
    ExternalGroupMapping,
    ExternalGroupMember,
    ExternalUser,
    Group,
    GroupMember,
    GroupRoleAssignment,
    Organization,
    RoleScope,
    Scope,
    User,
    UserRoleAssignment,
    Workspace,
)
from tracecat.db.models import Role as DBRole
from tracecat.exceptions import TracecatAuthorizationError, TracecatValidationError
from tracecat.workspaces import router as workspaces_router

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


async def _user(
    session: AsyncSession,
    *,
    is_active: bool = True,
    email: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
) -> User:
    user = User(
        email=email or f"assignee-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="synthetic-unused-password-hash",
        is_active=is_active,
        first_name=first_name,
        last_name=last_name,
    )
    session.add(user)
    await session.flush()
    return user


async def _preset_role_id(
    session: AsyncSession, organization_id: uuid.UUID, slug: str
) -> uuid.UUID:
    role_id = await session.scalar(
        select(DBRole.id).where(
            DBRole.organization_id == organization_id, DBRole.slug == slug
        )
    )
    assert role_id is not None
    return role_id


async def _grant_org_role(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    role_id: uuid.UUID,
    via: Literal["direct", "group", "idp_group"] = "direct",
) -> None:
    await ensure_member(session, organization_id, user_id)
    if via == "direct":
        session.add(
            UserRoleAssignment(
                organization_id=organization_id,
                user_id=user_id,
                workspace_id=None,
                role_id=role_id,
            )
        )
        await session.flush()
        return

    group = Group(
        name=f"org-role-group-{uuid.uuid4().hex[:8]}",
        organization_id=organization_id,
    )
    session.add(group)
    await session.flush()
    session.add(
        GroupRoleAssignment(
            organization_id=organization_id,
            group_id=group.id,
            workspace_id=None,
            role_id=role_id,
        )
    )
    if via == "group":
        session.add(
            GroupMember(
                group_id=group.id,
                user_id=user_id,
                organization_id=organization_id,
            )
        )
    else:
        ext_user = ExternalUser(
            organization_id=organization_id,
            user_id=user_id,
            external_id=f"ext-user-{uuid.uuid4().hex[:8]}",
            active=True,
        )
        ext_group = ExternalGroup(
            organization_id=organization_id,
            external_id=f"ext-group-{uuid.uuid4().hex[:8]}",
            display_name=f"IdP Group {uuid.uuid4().hex[:8]}",
        )
        session.add_all([ext_user, ext_group])
        await session.flush()
        session.add_all(
            [
                ExternalGroupMember(
                    organization_id=organization_id,
                    external_group_id=ext_group.id,
                    external_user_id=ext_user.id,
                ),
                ExternalGroupMapping(
                    organization_id=organization_id,
                    external_group_id=ext_group.id,
                    group_id=group.id,
                ),
            ]
        )
    await session.flush()


async def _custom_org_role(
    session: AsyncSession, organization_id: uuid.UUID, scope_name: str
) -> DBRole:
    scope_id = await session.scalar(
        select(Scope.id).where(
            Scope.organization_id.is_(None), Scope.name == scope_name
        )
    )
    assert scope_id is not None
    role = DBRole(
        name=f"Custom {scope_name} {uuid.uuid4().hex[:6]}",
        slug=None,
        organization_id=organization_id,
    )
    session.add(role)
    await session.flush()
    session.add(RoleScope(role_id=role.id, scope_id=scope_id))
    await session.flush()
    return role


@pytest.fixture(autouse=True)
async def _seed_rbac(session: AsyncSession, svc_workspace: Workspace) -> None:
    await seed_system_scopes(session)
    await seed_system_roles_for_org(session, svc_workspace.organization_id)
    await session.commit()


@pytest.fixture
async def member(session: AsyncSession, svc_workspace: Workspace) -> User:
    user = await _user(session)
    await add_workspace_member(
        session,
        organization_id=svc_workspace.organization_id,
        workspace_id=svc_workspace.id,
        user_id=user.id,
    )
    await session.commit()
    return user


@pytest.fixture
async def outsider(session: AsyncSession) -> User:
    user = await _user(session)
    await session.commit()
    return user


@pytest.fixture
def cases(session: AsyncSession, svc_role: Role) -> CasesService:
    return CasesService(session=session, role=svc_role)


@pytest.fixture
def tasks(session: AsyncSession, svc_role: Role) -> CaseTasksService:
    return CaseTasksService(session=session, role=svc_role)


@pytest.fixture
async def case(cases: CasesService) -> Case:
    return await cases.create_case(_case_params())


def _case_params(assignee_id: uuid.UUID | None = None) -> CaseCreate:
    return CaseCreate(
        summary="Assignee case",
        description="Assignee case",
        status=CaseStatus.NEW,
        priority=CasePriority.MEDIUM,
        severity=CaseSeverity.LOW,
        assignee_id=assignee_id,
    )


async def test_workspace_member_can_be_assigned(
    cases: CasesService, tasks: CaseTasksService, case: Case, member: User
) -> None:
    created = await cases.create_case(_case_params(member.id))
    assert created.assignee_id == member.id
    updated = await cases.update_case(case, CaseUpdate(assignee_id=member.id))
    assert updated.assignee_id == member.id
    task = await tasks.create_task(
        case.id, CaseTaskCreate(title="Task", assignee_id=member.id)
    )
    assert task.assignee_id == member.id
    task = await tasks.update_task(task.id, CaseTaskUpdate(assignee_id=None))
    task = await tasks.update_task(task.id, CaseTaskUpdate(assignee_id=member.id))
    assert task.assignee_id == member.id


async def test_non_member_cannot_be_assigned(
    cases: CasesService, tasks: CaseTasksService, case: Case, outsider: User
) -> None:
    case_id = case.id
    task_id = (await tasks.create_task(case_id, CaseTaskCreate(title="Task"))).id
    outsider_id = outsider.id
    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await cases.update_case(case, CaseUpdate(assignee_id=outsider_id))
    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await cases.create_case(_case_params(outsider_id))
    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await tasks.create_task(
            case_id, CaseTaskCreate(title="Other", assignee_id=outsider_id)
        )
    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await tasks.update_task(task_id, CaseTaskUpdate(assignee_id=outsider_id))


async def test_assign_by_email_treats_non_member_as_unknown(
    session: AsyncSession, svc_role: Role, case: Case, member: User, outsider: User
) -> None:
    token = ctx_role.set(svc_role)
    try:
        assigned = await internal_router.assign_user_by_email_to_case(
            role=svc_role,
            session=session,
            case_id=case.id,
            params=internal_router.AssignUserByEmailRequest(
                assignee_email=member.email
            ),
        )
        assert assigned.assignee_id == member.id

        details = []
        for email in (outsider.email, "nobody@example.com"):
            with pytest.raises(HTTPException) as exc_info:
                await internal_router.assign_user_by_email_to_case(
                    role=svc_role,
                    session=session,
                    case_id=case.id,
                    params=internal_router.AssignUserByEmailRequest(
                        assignee_email=email
                    ),
                )
            assert exc_info.value.status_code == 404
            details.append(exc_info.value.detail.replace(email, "<email>"))
        assert details[0] == details[1]

        with pytest.raises(HTTPException) as exc_info:
            await internal_router.assign_user_to_case(
                role=svc_role,
                session=session,
                case_id=case.id,
                assignee_id=outsider.id,
            )
        assert exc_info.value.status_code == 400
    finally:
        ctx_role.reset(token)


@pytest.mark.parametrize("role_slug", ["organization-owner", "organization-admin"])
@pytest.mark.parametrize("via", ["direct", "group", "idp_group"])
async def test_org_admin_or_owner_without_workspace_role_can_be_assigned(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    cases: CasesService,
    tasks: CaseTasksService,
    case: Case,
    role_slug: str,
    via: Literal["direct", "group", "idp_group"],
) -> None:
    admin = await _user(session)
    role_id = await _preset_role_id(session, svc_workspace.organization_id, role_slug)
    await _grant_org_role(
        session,
        organization_id=svc_workspace.organization_id,
        user_id=admin.id,
        role_id=role_id,
        via=via,
    )
    await session.commit()

    # Org admin/owner is assignable without being treated as a workspace member.
    assert not await workspace_membership_exists(
        session, user_id=admin.id, workspace_id=svc_workspace.id
    )
    assert await is_assignable_to_workspace(
        session, user_id=admin.id, workspace_id=svc_workspace.id
    )

    created = await cases.create_case(_case_params(admin.id))
    assert created.assignee_id == admin.id

    updated = await cases.update_case(case, CaseUpdate(assignee_id=admin.id))
    assert updated.assignee_id == admin.id

    second_case = await cases.create_case(_case_params())
    batch = await cases.batch_update_cases(
        [second_case.id], CaseUpdate(assignee_id=admin.id)
    )
    assert batch.succeeded == 1
    assert batch.failed == 0

    task = await tasks.create_task(
        case.id, CaseTaskCreate(title="Task", assignee_id=admin.id)
    )
    assert task.assignee_id == admin.id
    task = await tasks.update_task(task.id, CaseTaskUpdate(assignee_id=None))
    task = await tasks.update_task(task.id, CaseTaskUpdate(assignee_id=admin.id))
    assert task.assignee_id == admin.id

    token = ctx_role.set(svc_role)
    try:
        assigned = await internal_router.assign_user_by_email_to_case(
            role=svc_role,
            session=session,
            case_id=second_case.id,
            params=internal_router.AssignUserByEmailRequest(assignee_email=admin.email),
        )
        assert assigned.assignee_id == admin.id
    finally:
        ctx_role.reset(token)


async def test_org_member_without_workspace_role_is_refused(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    cases: CasesService,
    tasks: CaseTasksService,
    case: Case,
) -> None:
    org_member = await _user(session)
    await ensure_member(session, svc_workspace.organization_id, org_member.id)
    await session.commit()

    assert not await is_assignable_to_workspace(
        session, user_id=org_member.id, workspace_id=svc_workspace.id
    )
    await _assert_refused_everywhere(session, svc_role, cases, tasks, case, org_member)


async def test_custom_org_wide_roles_follow_org_admin_scope(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    cases: CasesService,
    tasks: CaseTasksService,
    case: Case,
) -> None:
    inviter_role = await _custom_org_role(
        session, svc_workspace.organization_id, "org:member:invite"
    )
    billing_role = await _custom_org_role(
        session, svc_workspace.organization_id, "org:billing:read"
    )
    inviter = await _user(session)
    billing = await _user(session)
    await _grant_org_role(
        session,
        organization_id=svc_workspace.organization_id,
        user_id=inviter.id,
        role_id=inviter_role.id,
    )
    await _grant_org_role(
        session,
        organization_id=svc_workspace.organization_id,
        user_id=billing.id,
        role_id=billing_role.id,
    )
    await session.commit()

    assert await is_assignable_to_workspace(
        session, user_id=inviter.id, workspace_id=svc_workspace.id
    )
    assert not await is_assignable_to_workspace(
        session, user_id=billing.id, workspace_id=svc_workspace.id
    )
    await _assert_refused_everywhere(session, svc_role, cases, tasks, case, billing)


@pytest.mark.parametrize("via", ["direct", "group"])
async def test_admin_of_another_organization_is_refused(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    cases: CasesService,
    tasks: CaseTasksService,
    case: Case,
    via: Literal["direct", "group"],
) -> None:
    other_org = Organization(
        name="Other Organization",
        slug=f"other-org-{uuid.uuid4().hex[:8]}",
        is_active=True,
    )
    session.add(other_org)
    await session.flush()
    await seed_system_roles_for_org(session, other_org.id)

    other_admin = await _user(session)
    other_owner_role_id = await _preset_role_id(
        session, other_org.id, "organization-owner"
    )
    await _grant_org_role(
        session,
        organization_id=other_org.id,
        user_id=other_admin.id,
        role_id=other_owner_role_id,
        via=via,
    )
    await session.commit()

    assert not await is_assignable_to_workspace(
        session, user_id=other_admin.id, workspace_id=svc_workspace.id
    )
    await _assert_refused_everywhere(session, svc_role, cases, tasks, case, other_admin)


@pytest.mark.parametrize("grant", ["workspace_member", "org_admin"])
async def test_inactive_user_is_refused(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    cases: CasesService,
    tasks: CaseTasksService,
    case: Case,
    grant: Literal["workspace_member", "org_admin"],
) -> None:
    inactive_user = await _user(session, is_active=False)
    if grant == "workspace_member":
        await add_workspace_member(
            session,
            organization_id=svc_workspace.organization_id,
            workspace_id=svc_workspace.id,
            user_id=inactive_user.id,
        )
    else:
        admin_role_id = await _preset_role_id(
            session, svc_workspace.organization_id, "organization-admin"
        )
        await _grant_org_role(
            session,
            organization_id=svc_workspace.organization_id,
            user_id=inactive_user.id,
            role_id=admin_role_id,
        )
    await session.commit()

    assert not await is_assignable_to_workspace(
        session, user_id=inactive_user.id, workspace_id=svc_workspace.id
    )
    await _assert_refused_everywhere(
        session, svc_role, cases, tasks, case, inactive_user
    )


async def test_list_workspace_assignees_and_members_separation(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
) -> None:
    org_id = svc_workspace.organization_id
    ws_member = await _user(
        session, email="charlie@example.com", first_name="Charlie", last_name="Member"
    )
    await add_workspace_member(
        session,
        organization_id=org_id,
        workspace_id=svc_workspace.id,
        user_id=ws_member.id,
    )

    direct_owner = await _user(
        session, email="alice@example.com", first_name="Alice", last_name="Owner"
    )
    await _grant_org_role(
        session,
        organization_id=org_id,
        user_id=direct_owner.id,
        role_id=await _preset_role_id(session, org_id, "organization-owner"),
        via="direct",
    )

    group_admin = await _user(
        session, email="bob@example.com", first_name="Bob", last_name="Admin"
    )
    await _grant_org_role(
        session,
        organization_id=org_id,
        user_id=group_admin.id,
        role_id=await _preset_role_id(session, org_id, "organization-admin"),
        via="group",
    )

    idp_admin = await _user(
        session, email="dora@example.com", first_name="Dora", last_name="IdP"
    )
    await _grant_org_role(
        session,
        organization_id=org_id,
        user_id=idp_admin.id,
        role_id=await _preset_role_id(session, org_id, "organization-admin"),
        via="idp_group",
    )

    plain_org_member = await _user(session, email="plain@example.com")
    await ensure_member(session, org_id, plain_org_member.id)

    inactive_admin = await _user(session, email="inactive@example.com", is_active=False)
    await _grant_org_role(
        session,
        organization_id=org_id,
        user_id=inactive_admin.id,
        role_id=await _preset_role_id(session, org_id, "organization-admin"),
    )

    other_org = Organization(
        name="Other Org", slug=f"other-org-{uuid.uuid4().hex[:8]}", is_active=True
    )
    session.add(other_org)
    await session.flush()
    await seed_system_roles_for_org(session, other_org.id)
    other_org_admin = await _user(session, email="other-admin@example.com")
    await _grant_org_role(
        session,
        organization_id=other_org.id,
        user_id=other_org_admin.id,
        role_id=await _preset_role_id(session, other_org.id, "organization-admin"),
    )
    await session.commit()

    reader_role = svc_role.model_copy(
        update={"scopes": frozenset({"workspace:member:read"})}
    )
    assignees = await workspaces_router.list_workspace_assignees(
        role=reader_role, workspace_id=svc_workspace.id, session=session
    )
    assert [a.user_id for a in assignees] == [
        direct_owner.id,
        group_admin.id,
        ws_member.id,
        idp_admin.id,
    ]
    assert set(assignees[0].model_dump()) == {
        "user_id",
        "first_name",
        "last_name",
        "email",
    }

    # Workspace members list (used by workspace settings) still excludes org
    # owners and admins who lack a workspace role.
    members = await MembershipService(session, role=reader_role).list_workspace_members(
        svc_workspace.id
    )
    assert [m.user_id for m in members] == [ws_member.id]

    no_scope_role = svc_role.model_copy(update={"scopes": frozenset()})
    with pytest.raises(TracecatAuthorizationError):
        await workspaces_router.list_workspace_assignees(
            role=no_scope_role, workspace_id=svc_workspace.id, session=session
        )


async def _assert_refused_everywhere(
    session: AsyncSession,
    svc_role: Role,
    cases: CasesService,
    tasks: CaseTasksService,
    case: Case,
    candidate: User,
) -> None:
    case_id = case.id
    candidate_id = candidate.id
    candidate_email = candidate.email
    task_id = (await tasks.create_task(case_id, CaseTaskCreate(title="Task"))).id
    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await cases.update_case(case, CaseUpdate(assignee_id=candidate_id))
    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await cases.create_case(_case_params(candidate_id))
    batch = await cases.batch_update_cases(
        [case_id], CaseUpdate(assignee_id=candidate_id)
    )
    assert batch.succeeded == 0
    assert batch.failed == 1
    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await tasks.create_task(
            case_id, CaseTaskCreate(title="Other", assignee_id=candidate_id)
        )
    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await tasks.update_task(task_id, CaseTaskUpdate(assignee_id=candidate_id))

    token = ctx_role.set(svc_role)
    try:
        with pytest.raises(HTTPException) as exc_info:
            await internal_router.assign_user_by_email_to_case(
                role=svc_role,
                session=session,
                case_id=case_id,
                params=internal_router.AssignUserByEmailRequest(
                    assignee_email=candidate_email
                ),
            )
        assert exc_info.value.status_code == 404
    finally:
        ctx_role.reset(token)
