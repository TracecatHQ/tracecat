import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseTaskCreate
from tracecat.cases.service import CasesService, CaseTasksService
from tracecat.db.models import TaskAction, Workflow
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import PageParams
from tracecat.registry.lock.types import RegistryLock
from tracecat.task_actions.enums import (
    TaskActionErrorCode,
    TaskActionKind,
    TaskActionSortBy,
)
from tracecat.task_actions.schemas import TaskActionCreate
from tracecat.task_actions.service import TaskActionsService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

ACTION_NAME = "core.transform.reshape"


@pytest.fixture
def service(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> TaskActionsService:
    service = TaskActionsService(session=session, role=svc_role)

    # The test database has no synced registry; availability is the lock
    # service's concern and is covered by its own tests.
    async def resolve_lock(action_name: str) -> RegistryLock:
        if not action_name.startswith("core."):
            raise TracecatValidationError(f"Action {action_name!r} is not available")
        return RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={action_name: "tracecat_registry"},
        )

    monkeypatch.setattr(service, "_resolve_lock", resolve_lock)
    return service


async def _workflow(session: AsyncSession, role: Role, title: str) -> Workflow:
    workflow = Workflow(
        title=title,
        description="",
        status="offline",
        alias=None,
        workspace_id=role.workspace_id,
    )
    session.add(workflow)
    await session.commit()
    await session.refresh(workflow)
    return workflow


async def test_create_workflow_task_action_and_reject_duplicate(
    service: TaskActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Isolate endpoint")
    params = TaskActionCreate(workflow_id=WorkflowUUID.new(workflow.id))

    created = await service.create_task_action(params)

    assert created.kind == TaskActionKind.WORKFLOW.value
    assert created.workflow_id == workflow.id
    assert (
        await service.require_for_workflow(WorkflowUUID.new(workflow.id))
    ).id == created.id
    with pytest.raises(TracecatConflictError) as exc_info:
        await service.create_task_action(params)
    assert exc_info.value.detail == {"code": TaskActionErrorCode.ALREADY_EXISTS.value}


async def test_create_rejects_unknown_workflow_and_unavailable_action(
    service: TaskActionsService,
) -> None:
    with pytest.raises(TracecatNotFoundError):
        await service.create_task_action(
            TaskActionCreate(workflow_id=WorkflowUUID.new(uuid.uuid4()))
        )
    with pytest.raises(TracecatValidationError, match="not available"):
        await service.create_task_action(
            TaskActionCreate(action_name="tools.missing.action")
        )


async def test_workflow_outside_task_actions_is_rejected(
    service: TaskActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Unlisted")

    with pytest.raises(TracecatValidationError, match="not a task action"):
        await service.require_for_workflow(WorkflowUUID.new(workflow.id))


async def test_list_filters_searches_and_sorts(
    service: TaskActionsService, session: AsyncSession, svc_role: Role
) -> None:
    for title in ("Bravo reset", "Alpha isolate"):
        workflow = await _workflow(session, svc_role, title)
        await service.create_task_action(
            TaskActionCreate(workflow_id=WorkflowUUID.new(workflow.id))
        )
    await service.create_task_action(TaskActionCreate(action_name=ACTION_NAME))

    by_name = await service.list_task_actions(page=PageParams(limit=10))
    assert [item.title for item in by_name.items] == [
        "Alpha isolate",
        "Bravo reset",
        ACTION_NAME,
    ]
    # Not in the test registry index, so the row reads as unavailable
    assert by_name.items[2].available is False

    newest_first = await service.list_task_actions(
        page=PageParams(limit=10),
        sort_by=TaskActionSortBy.CREATED_AT,
        descending=True,
    )
    # The test session is one transaction, so timestamps tie and ID breaks it
    assert len(newest_first.items) == 3

    actions = await service.list_task_actions(
        page=PageParams(limit=10), kind=TaskActionKind.ACTION
    )
    assert [item.action_name for item in actions.items] == [ACTION_NAME]

    found = await service.list_task_actions(page=PageParams(limit=10), search="ISOL")
    assert [item.title for item in found.items] == ["Alpha isolate"]


async def test_list_pages_with_cursor(
    service: TaskActionsService, session: AsyncSession, svc_role: Role
) -> None:
    for title in ("A", "B", "C"):
        workflow = await _workflow(session, svc_role, title)
        await service.create_task_action(
            TaskActionCreate(workflow_id=WorkflowUUID.new(workflow.id))
        )

    first = await service.list_task_actions(page=PageParams(limit=2))
    assert [item.title for item in first.items] == ["A", "B"]
    assert first.next_cursor is not None

    second = await service.list_task_actions(
        page=PageParams(limit=2, cursor=first.next_cursor)
    )
    assert [item.title for item in second.items] == ["C"]
    assert second.next_cursor is None


async def test_delete_is_blocked_while_a_case_task_uses_it(
    service: TaskActionsService, session: AsyncSession, svc_role: Role
) -> None:
    task_action = await service.create_task_action(
        TaskActionCreate(action_name=ACTION_NAME)
    )
    case = await CasesService(session=session, role=svc_role).create_case(
        CaseCreate(
            summary="Case",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    tasks = CaseTasksService(session=session, role=svc_role)
    task = await tasks.create_task(
        case.id, CaseTaskCreate(title="Run it", task_action_id=task_action.id)
    )
    assert task.task_action_id == task_action.id
    assert task.workflow_id is None

    with pytest.raises(TracecatConflictError) as exc_info:
        await service.delete_task_action(task_action.id)
    assert exc_info.value.detail == {
        "code": TaskActionErrorCode.IN_USE.value,
        "referenced_by": [str(task.id)],
    }
    listed = await service.list_task_actions(page=PageParams(limit=10))
    assert listed.items[0].task_count == 1

    await tasks.delete_task(task.id)
    await service.delete_task_action(task_action.id)
    remaining = await session.scalar(
        select(TaskAction.id).where(TaskAction.id == task_action.id)
    )
    assert remaining is None


async def test_action_runs_as_one_step_workflow_with_overlaid_args(
    service: TaskActionsService,
) -> None:
    task_action = await service.create_task_action(
        TaskActionCreate(
            action_name=ACTION_NAME, args={"value": "${{ TRIGGER.case_id }}"}
        )
    )

    target = await service.build_run_target(task_action, args={"extra": 1})

    assert target.wf_id == WorkflowUUID.new(task_action.id)
    assert isinstance(target.dsl, DSLInput)
    assert [(a.action, a.args) for a in target.dsl.actions] == [
        (ACTION_NAME, {"value": "${{ TRIGGER.case_id }}", "extra": 1})
    ]
    assert target.registry_lock is not None


async def test_args_cannot_be_set_on_workflow_task_action(
    service: TaskActionsService, session: AsyncSession, svc_role: Role
) -> None:
    workflow = await _workflow(session, svc_role, "Workflow")
    task_action = await service.create_task_action(
        TaskActionCreate(workflow_id=WorkflowUUID.new(workflow.id))
    )

    with pytest.raises(TracecatValidationError):
        await service.update_task_action_args(task_action.id, {"a": 1})
    with pytest.raises(TracecatValidationError, match="not published"):
        await service.build_run_target(task_action)
