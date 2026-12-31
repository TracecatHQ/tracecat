"""Case creation falls back to unassigned when the requested assignee is invalid."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.shared import add_workspace_member
from tracecat.auth.types import Role
from tracecat.cases import internal_router
from tracecat.cases import router as cases_router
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
    CaseEvent,
    CaseTrigger,
    CaseTriggerOutbox,
    User,
    Workflow,
    Workspace,
)
from tracecat.exceptions import TracecatValidationError

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


async def _user(session: AsyncSession) -> User:
    user = User(
        email=f"create-fallback-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="synthetic-unused-password-hash",
        is_active=True,
    )
    session.add(user)
    await session.flush()
    return user


def _case_params(assignee_id: uuid.UUID | None = None) -> CaseCreate:
    return CaseCreate(
        summary="Fallback case",
        description="Fallback case description",
        status=CaseStatus.NEW,
        priority=CasePriority.MEDIUM,
        severity=CaseSeverity.LOW,
        assignee_id=assignee_id,
    )


async def test_create_case_assigns_when_assignee_is_valid(
    session: AsyncSession, svc_workspace: Workspace, svc_role: Role
) -> None:
    member = await _user(session)
    await add_workspace_member(
        session,
        organization_id=svc_workspace.organization_id,
        workspace_id=svc_workspace.id,
        user_id=member.id,
    )
    await session.commit()

    cases = CasesService(session=session, role=svc_role)
    created = await cases.create_case(_case_params(member.id))
    assert created.assignee_id == member.id


async def test_create_case_falls_back_to_unassigned_with_single_event_and_trigger(
    session: AsyncSession, svc_workspace: Workspace, svc_role: Role
) -> None:
    outsider = await _user(session)
    workflow = Workflow(
        title=f"Case created trigger {uuid.uuid4().hex[:8]}",
        description="Test trigger workflow",
        status="online",
        workspace_id=svc_workspace.id,
    )
    session.add(workflow)
    await session.flush()
    trigger = CaseTrigger(
        workspace_id=svc_workspace.id,
        workflow_id=workflow.id,
        event_types=["case_created"],
        status="online",
    )
    session.add(trigger)
    await session.commit()

    cases = CasesService(session=session, role=svc_role)
    with patch.object(cases.logger, "warning") as mock_warning:
        created = await cases.create_case(_case_params(outsider.id))

    assert created.assignee_id is None
    mock_warning.assert_called_once()

    events = (
        await session.scalars(select(CaseEvent).where(CaseEvent.case_id == created.id))
    ).all()
    assert len(events) == 1
    assert events[0].type == "case_created"
    assert events[0].data["snapshot"]["assignee_id"] is None

    outbox_rows = (
        await session.scalars(
            select(CaseTriggerOutbox).where(CaseTriggerOutbox.case_id == created.id)
        )
    ).all()
    assert len(outbox_rows) == 1
    assert outbox_rows[0].event_id == events[0].id


async def test_create_case_does_not_swallow_database_errors(
    session: AsyncSession, svc_role: Role
) -> None:
    cases = CasesService(session=session, role=svc_role)
    db_error = OperationalError("SELECT 1", {}, Exception("db down"))

    with (
        patch(
            "tracecat.cases.service._validate_case_assignee",
            new=AsyncMock(side_effect=db_error),
        ),
        pytest.raises(OperationalError),
    ):
        await cases.create_case(_case_params(uuid.uuid4()))

    existing = (
        await session.scalars(
            select(Case).where(Case.workspace_id == svc_role.workspace_id)
        )
    ).all()
    assert existing == []


async def test_update_case_batch_and_tasks_still_refuse_unassignable_assignee(
    session: AsyncSession, svc_role: Role
) -> None:
    outsider = await _user(session)
    await session.commit()
    outsider_id = outsider.id

    cases = CasesService(session=session, role=svc_role)
    tasks = CaseTasksService(session=session, role=svc_role)

    case = await cases.create_case(_case_params())
    case_id = case.id
    task_id = (await tasks.create_task(case_id, CaseTaskCreate(title="Task"))).id

    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await cases.update_case(case, CaseUpdate(assignee_id=outsider_id))

    batch = await cases.batch_update_cases(
        [case_id], CaseUpdate(assignee_id=outsider_id)
    )
    assert batch.succeeded == 0
    assert batch.failed == 1

    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await tasks.create_task(
            case_id, CaseTaskCreate(title="Assigned task", assignee_id=outsider_id)
        )

    with pytest.raises(TracecatValidationError, match="Assignee not found"):
        await tasks.update_task(task_id, CaseTaskUpdate(assignee_id=outsider_id))


async def test_public_and_internal_create_routes_return_empty_assignee(
    session: AsyncSession, svc_role: Role
) -> None:
    outsider = await _user(session)
    await session.commit()
    outsider_id = outsider.id

    token = ctx_role.set(svc_role)
    try:
        public_created = await cases_router.create_case(
            role=svc_role,
            session=session,
            params=_case_params(outsider_id),
        )
        assert public_created.assignee is None

        internal_created = await internal_router.create_case_simple(
            role=svc_role,
            session=session,
            params=internal_router.CaseCreateSimple(
                summary="Internal fallback",
                description="Internal fallback description",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.LOW,
                assignee_id=outsider_id,
            ),
        )
        assert internal_created.assignee_id is None
    finally:
        ctx_role.reset(token)
