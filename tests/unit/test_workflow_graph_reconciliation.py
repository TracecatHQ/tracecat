"""Tests for workflow graph reconciliation logic.

Ensures stale upstream edge references are removed when actions are deleted
or when trigger references become invalid.
"""

import uuid
from collections.abc import AsyncGenerator
from typing import cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import Action, Workflow, Workspace
from tracecat.identifiers import WorkflowID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workflow.management.schemas import WorkflowUpdate

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
async def workflow_with_actions(
    session: AsyncSession,
    svc_workspace: Workspace,
) -> AsyncGenerator[tuple[Workflow, list[Action]], None]:
    """Create a workflow with actions and upstream_edges graph data."""
    workflow_id = uuid.uuid4()

    workflow = Workflow(
        id=workflow_id,
        title="Test Workflow",
        description="Test workflow for reconciliation",
        status="offline",
        workspace_id=svc_workspace.id,
        config={},
    )
    session.add(workflow)
    await session.flush()

    trigger_edge = {"source_id": f"trigger-{workflow_id}", "source_type": "trigger"}

    action1 = Action(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        workflow_id=workflow_id,
        type="core.http_request",
        title="Action 1",
        description="First action",
        inputs="",
        control_flow={},
        position_x=100,
        position_y=100,
        upstream_edges=[trigger_edge],
    )

    action2 = Action(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        workflow_id=workflow_id,
        type="core.http_request",
        title="Action 2",
        description="Second action",
        inputs="",
        control_flow={},
        position_x=200,
        position_y=200,
        upstream_edges=[
            {
                "source_id": str(action1.id),
                "source_type": "udf",
                "source_handle": "success",
            }
        ],
    )

    session.add_all([action1, action2])
    await session.commit()
    await session.refresh(workflow, ["actions"])

    try:
        yield workflow, [action1, action2]
    finally:
        # Cleanup - refresh to get current state, some actions may have been deleted
        await session.refresh(workflow, ["actions"])
        for action in workflow.actions:
            await session.delete(action)
        await session.delete(workflow)
        await session.commit()


@pytest.mark.anyio
async def test_reconcile_removes_stale_edges(
    session: AsyncSession,
    svc_role: Role,
    workflow_with_actions: tuple[Workflow, list[Action]],
) -> None:
    """Remove trigger edges with invalid IDs."""
    workflow, actions = workflow_with_actions
    action1_id = actions[0].id

    # Corrupt trigger edge
    actions[0].upstream_edges = [
        {"source_id": "trigger-invalid", "source_type": "trigger"}
    ]
    session.add(actions[0])
    await session.commit()
    await session.refresh(workflow, ["actions"])

    service = WorkflowsManagementService(session, role=svc_role)
    result = await service._reconcile_graph_object_with_actions(workflow)

    assert result is True
    await session.refresh(workflow, ["actions"])
    # Find action1 by ID since workflow.actions order is not guaranteed
    action1 = next(a for a in workflow.actions if a.id == action1_id)
    assert action1.upstream_edges == []


@pytest.mark.anyio
async def test_workflow_management_accepts_short_workflow_ids(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
) -> None:
    """Workflow CRUD methods should accept short workflow IDs."""
    workflow = Workflow(
        id=uuid.uuid4(),
        title="Short ID Workflow",
        description="Workflow accessed by short id",
        status="offline",
        workspace_id=svc_workspace.id,
        config={},
    )
    session.add(workflow)
    await session.commit()

    service = WorkflowsManagementService(session, role=svc_role)
    workflow_short_id = WorkflowUUID.new(workflow.id).short()

    fetched_workflow = await service.get_workflow(cast(WorkflowID, workflow_short_id))
    assert fetched_workflow is not None
    assert fetched_workflow.id == workflow.id

    updated_workflow = await service.update_workflow(
        cast(WorkflowID, workflow_short_id),
        WorkflowUpdate(title="Updated via short id"),
    )
    assert updated_workflow.title == "Updated via short id"

    await service.delete_workflow(cast(WorkflowID, workflow_short_id))

    deleted_workflow = await session.scalar(
        select(Workflow).where(Workflow.id == workflow.id)
    )
    assert deleted_workflow is None
