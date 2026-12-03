"""Workflow activity: stored workflow events plus recent runs from Temporal."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import WorkflowExecution

from tracecat import config
from tracecat.auth.schemas import UserRead
from tracecat.auth.types import Role
from tracecat.auth.users import search_users
from tracecat.authz.controls import require_scope
from tracecat.dsl.common import get_trigger_type_from_search_attr
from tracecat.exceptions import TracecatNotFoundError
from tracecat.identifiers.workflow import WorkflowID
from tracecat.pagination import CursorPaginationParams
from tracecat.service import BaseWorkspaceService
from tracecat.workflow.events.schemas import (
    RunStartedActivity,
    StoredWorkflowActivity,
    WorkflowActivity,
    WorkflowActivityRead,
)
from tracecat.workflow.events.service import MAX_ACTIVITY_ITEMS, WorkflowEventsService
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.executions.service import WorkflowExecutionsService
from tracecat.workflow.management.management import WorkflowsManagementService

WORKFLOW_ACTIVITY_WINDOW = timedelta(days=7)

_StoredActivityAdapter: TypeAdapter[StoredWorkflowActivity] = TypeAdapter(
    StoredWorkflowActivity
)


def _run_started_activity(execution: WorkflowExecution) -> RunStartedActivity:
    search_attributes = execution.typed_search_attributes
    raw_user_id = search_attributes.get(TemporalSearchAttr.TRIGGERED_BY_USER_ID.key)
    user_id: uuid.UUID | None = None
    if raw_user_id:
        try:
            user_id = uuid.UUID(raw_user_id)
        except ValueError:
            user_id = None
    return RunStartedActivity(
        user_id=user_id,
        created_at=execution.start_time,
        wf_exec_id=execution.id,
        status=execution.status.name if execution.status else None,
        trigger_type=get_trigger_type_from_search_attr(search_attributes, execution.id),
        close_time=execution.close_time,
    )


class WorkflowActivityService(BaseWorkspaceService):
    """Read a workflow's stored events merged with its recent runs."""

    service_name = "workflow_activity"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.events = WorkflowEventsService(session, role=self.role)

    async def _list_recent_runs(
        self, workflow_id: WorkflowID, *, since: datetime
    ) -> tuple[list[RunStartedActivity], bool]:
        exec_service = await WorkflowExecutionsService.connect(role=self.role)
        runs: list[RunStartedActivity] = []
        cursor: str | None = None
        while len(runs) < MAX_ACTIVITY_ITEMS:
            page = await exec_service.list_executions_paginated(
                pagination=CursorPaginationParams(
                    limit=config.TRACECAT__LIMIT_CURSOR_MAX, cursor=cursor
                ),
                workflow_id=workflow_id,
                start_time_from=since,
            )
            runs.extend(_run_started_activity(item) for item in page.items)
            if not page.has_more or page.next_cursor is None:
                return runs[:MAX_ACTIVITY_ITEMS], len(runs) > MAX_ACTIVITY_ITEMS
            cursor = page.next_cursor
        return runs[:MAX_ACTIVITY_ITEMS], True

    @require_scope("workflow:read")
    async def get_activity(self, workflow_id: WorkflowID) -> WorkflowActivity:
        """Return a workflow's stored events and runs from the activity window.

        Raises:
            TracecatNotFoundError: If the workflow is not in this workspace.
        """
        workflows = WorkflowsManagementService(self.session, role=self.role)
        if not await workflows.workflow_exists(workflow_id):
            raise TracecatNotFoundError(f"Workflow {workflow_id} not found")
        since = datetime.now(UTC) - WORKFLOW_ACTIVITY_WINDOW
        (db_events, events_truncated), (runs, runs_truncated) = await asyncio.gather(
            self.events.list_events(workflow_id, since=since),
            self._list_recent_runs(workflow_id, since=since),
        )
        events: list[WorkflowActivityRead] = [
            _StoredActivityAdapter.validate_python(
                {
                    **db_event.data,
                    "type": db_event.type,
                    "user_id": db_event.user_id,
                    "created_at": db_event.created_at,
                }
            )
            for db_event in db_events
        ]
        events.extend(runs)
        events.sort(key=lambda event: event.created_at, reverse=True)

        user_ids = {event.user_id for event in events if event.user_id is not None}
        users = (
            [
                UserRead.model_validate(user, from_attributes=True)
                for user in await search_users(session=self.session, user_ids=user_ids)
            ]
            if user_ids
            else []
        )
        return WorkflowActivity(
            events=events,
            users=users,
            since=since,
            events_truncated=events_truncated,
            runs_truncated=runs_truncated,
        )
