from fastapi import APIRouter, HTTPException, status

from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.identifiers.workflow import AnyWorkflowIDPath
from tracecat.workflow.events.activity import WorkflowActivityService
from tracecat.workflow.events.schemas import WorkflowActivity
from tracecat.workflow.management.management import WorkflowsManagementService

router = APIRouter(prefix="/workflows", tags=["workflows"])


@router.get("/{workflow_id}/activity")
@require_scope("workflow:read")
async def get_workflow_activity(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
) -> WorkflowActivity:
    """Get a workflow's activity and runs from the last 7 days, newest first."""
    workflow = await WorkflowsManagementService(session, role=role).get_workflow(
        workflow_id
    )
    if workflow is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found"
        )
    service = WorkflowActivityService(session, role=role)
    return await service.get_activity(workflow_id)
