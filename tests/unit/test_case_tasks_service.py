import uuid
from collections.abc import AsyncGenerator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus, CaseTaskStatus
from tracecat.cases.schemas import CaseCreate, CaseTaskCreate, CaseTaskUpdate
from tracecat.cases.service import CasesService, CaseTasksService
from tracecat.db.models import Case, ResponseAction, Workflow, Workspace
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.identifiers import WorkflowUUID

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
async def case_tasks_service(session: AsyncSession, svc_role: Role) -> CaseTasksService:
    """Create a case tasks service instance for testing."""
    return CaseTasksService(session=session, role=svc_role)


@pytest.fixture
async def cases_service(session: AsyncSession, svc_role: Role) -> CasesService:
    """Create a cases service instance for testing."""
    return CasesService(session=session, role=svc_role)


@pytest.fixture
async def test_case(cases_service: CasesService) -> Case:
    """Create a test case to attach tasks to."""
    case = await cases_service.create_case(
        CaseCreate(
            summary="Test Case for Tasks",
            description="This is a test case for task testing",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    return case


@pytest.fixture
def task_create_params() -> CaseTaskCreate:
    """Sample task creation parameters."""
    return CaseTaskCreate(
        title="Test Task",
        description="This is a test task for unit testing",
        priority=CasePriority.MEDIUM,
        status=CaseTaskStatus.TODO,
    )


@pytest.fixture
async def test_workflow(
    session: AsyncSession, svc_workspace: Workspace
) -> AsyncGenerator[Workflow, None]:
    """Create a test workflow in the database for workflow_id foreign key constraint."""
    workflow = Workflow(
        title="test-workflow-for-tasks",
        workspace_id=svc_workspace.id,
        description="Test workflow for case tasks testing",
        status="active",
        entrypoint=None,
        returns=None,
    )
    session.add(workflow)
    await session.flush()
    # Tasks may only link workflows that are response actions
    session.add(
        ResponseAction(
            workspace_id=svc_workspace.id, kind="workflow", workflow_id=workflow.id
        )
    )
    await session.commit()
    try:
        yield workflow
    finally:
        # Clean up the workflow after tests
        await session.delete(workflow)
        await session.commit()


@pytest.mark.anyio
class TestCaseTasksService:
    async def test_update_task_workflow_id(
        self,
        case_tasks_service: CaseTasksService,
        test_case: Case,
        task_create_params: CaseTaskCreate,
        test_workflow: Workflow,
    ) -> None:
        """Test updating a task's workflow_id."""
        task = await case_tasks_service.create_task(test_case.id, task_create_params)

        # Add workflow_id
        updated_task = await case_tasks_service.update_task(
            task.id, CaseTaskUpdate(workflow_id=WorkflowUUID.new(test_workflow.id))
        )
        assert updated_task.workflow_id == test_workflow.id

    async def test_task_not_found_errors(
        self,
        case_tasks_service: CaseTasksService,
    ) -> None:
        """Test error handling for non-existent tasks."""
        non_existent_id = uuid.uuid4()

        with pytest.raises(TracecatNotFoundError):
            await case_tasks_service.get_task(non_existent_id)

        with pytest.raises(TracecatNotFoundError):
            await case_tasks_service.update_task(
                non_existent_id, CaseTaskUpdate(title="New")
            )

        with pytest.raises(TracecatNotFoundError):
            await case_tasks_service.delete_task(non_existent_id)


@pytest.mark.anyio
async def test_task_rejects_workflow_that_is_not_a_response_action(
    session: AsyncSession,
    svc_workspace: Workspace,
    case_tasks_service: CaseTasksService,
    test_case: Case,
) -> None:
    workflow = Workflow(
        title="not-a-response-action",
        workspace_id=svc_workspace.id,
        description="",
        status="active",
        entrypoint=None,
        returns=None,
    )
    session.add(workflow)
    await session.commit()

    with pytest.raises(TracecatValidationError, match="not a response action"):
        await case_tasks_service.create_task(
            test_case.id,
            CaseTaskCreate(title="Blocked", workflow_id=WorkflowUUID.new(workflow.id)),
        )
