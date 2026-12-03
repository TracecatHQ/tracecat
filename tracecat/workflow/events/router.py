from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatNotFoundError
from tracecat.identifiers.workflow import AnyWorkflowIDPath
from tracecat.pagination import PageParams, PaginationError
from tracecat.workflow.events.activity import WorkflowActivityService
from tracecat.workflow.events.schemas import WorkflowActivityPage

router = APIRouter(prefix="/workflows", tags=["workflows"])

PageQuery = Annotated[PageParams, Depends()]


@router.get("/{workflow_id}/activity")
@require_scope("workflow:read")
async def get_workflow_activity(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: AnyWorkflowIDPath,
    page: PageQuery,
) -> WorkflowActivityPage:
    """Get a page of a workflow's activity and runs from the last 7 days, newest first."""
    service = WorkflowActivityService(session, role=role)
    try:
        return await service.list_activity(workflow_id, page)
    except PaginationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=e.detail or str(e)
        ) from e
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found"
        ) from e
