"""Case and task assignees must be members of the case's workspace."""

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from tests.shared import add_workspace_member
from tracecat.auth.types import Role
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
from tracecat.db.models import Case, User, Workspace
from tracecat.exceptions import TracecatValidationError

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


async def _user(session: AsyncSession) -> User:
    user = User(
        email=f"assignee-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="synthetic-unused-password-hash",
        is_active=True,
    )
    session.add(user)
    await session.flush()
    return user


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
