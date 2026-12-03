"""Workflow activity: stored workflow events plus recent runs from Temporal."""

from __future__ import annotations

import asyncio
import base64
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import AwareDatetime, BaseModel, ConfigDict, TypeAdapter, ValidationError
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
from tracecat.pagination import (
    CursorPaginationParams,
    PageParams,
    PaginationError,
    PaginationErrorCode,
)
from tracecat.service import BaseWorkspaceService
from tracecat.workflow.events.schemas import (
    RunStartedActivity,
    StoredWorkflowActivity,
    WorkflowActivityPage,
    WorkflowActivityRead,
)
from tracecat.workflow.events.service import WorkflowEventsService
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.executions.service import WorkflowExecutionsService
from tracecat.workflow.management.management import WorkflowsManagementService

WORKFLOW_ACTIVITY_WINDOW = timedelta(days=7)

_StoredActivityAdapter: TypeAdapter[StoredWorkflowActivity] = TypeAdapter(
    StoredWorkflowActivity
)


@dataclass(frozen=True, slots=True)
class _ActivityPosition:
    """An item's place in the feed. Newest first sorts these descending.

    At one ``created_at``, stored events sort before runs.
    """

    created_at: datetime
    is_event: bool
    event_id: int
    run_id: str

    def key(self) -> tuple[datetime, bool, int, str]:
        return (self.created_at, self.is_event, self.event_id, self.run_id)


@dataclass(frozen=True, slots=True)
class _ActivityEntry:
    position: _ActivityPosition
    item: WorkflowActivityRead


class _ActivityCursor(BaseModel):
    """The last returned item's position, tied to the workflow it was issued for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workflow_id: uuid.UUID
    created_at: AwareDatetime
    is_event: bool
    event_id: int
    run_id: str


def _encode_cursor(workflow_id: WorkflowID, position: _ActivityPosition) -> str:
    cursor = _ActivityCursor(
        workflow_id=workflow_id,
        created_at=position.created_at,
        is_event=position.is_event,
        event_id=position.event_id,
        run_id=position.run_id,
    )
    return base64.urlsafe_b64encode(cursor.model_dump_json().encode()).decode()


def _decode_cursor(cursor: str, workflow_id: WorkflowID) -> _ActivityPosition:
    """Read a cursor's position.

    Raises:
        PaginationError: If the cursor is malformed or for another workflow.
    """
    try:
        decoded = _ActivityCursor.model_validate_json(
            base64.urlsafe_b64decode(cursor.encode())
        )
    except (ValueError, ValidationError) as e:
        raise PaginationError(
            "Invalid cursor", code=PaginationErrorCode.INVALID_CURSOR
        ) from e
    if decoded.workflow_id != workflow_id:
        raise PaginationError(
            "Cursor is for another workflow", code=PaginationErrorCode.INVALID_CURSOR
        )
    return _ActivityPosition(
        created_at=decoded.created_at,
        is_event=decoded.is_event,
        event_id=decoded.event_id,
        run_id=decoded.run_id,
    )


def _ceil_to_second(value: datetime) -> datetime:
    """Round up, since Temporal visibility queries take whole seconds."""
    floored = value.replace(microsecond=0)
    return floored if floored == value else floored + timedelta(seconds=1)


def _run_started_activity(execution: WorkflowExecution) -> RunStartedActivity:
    search_attributes = execution.typed_search_attributes
    raw_user_id = search_attributes.get(TemporalSearchAttr.TRIGGERED_BY_USER_ID.key)
    user_id: uuid.UUID | None = None
    if raw_user_id:
        try:
            user_id = uuid.UUID(raw_user_id)
        except ValueError:
            pass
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

    async def _list_events(
        self,
        workflow_id: WorkflowID,
        *,
        since: datetime,
        before: _ActivityPosition | None,
        limit: int,
    ) -> list[_ActivityEntry]:
        # Surrogate IDs start at 1, so 0 skips every event at a run's time.
        event_before = (
            (before.created_at, before.event_id if before.is_event else 0)
            if before is not None
            else None
        )
        db_events = await self.events.list_events(
            workflow_id, since=since, before=event_before, limit=limit
        )
        return [
            _ActivityEntry(
                position=_ActivityPosition(
                    created_at=db_event.created_at,
                    is_event=True,
                    event_id=db_event.surrogate_id,
                    run_id="",
                ),
                item=_StoredActivityAdapter.validate_python(
                    {
                        **db_event.data,
                        "type": db_event.type,
                        "user_id": db_event.user_id,
                        "created_at": db_event.created_at,
                    }
                ),
            )
            for db_event in db_events
        ]

    async def _list_runs(
        self,
        workflow_id: WorkflowID,
        *,
        since: datetime,
        before: _ActivityPosition | None,
        limit: int,
    ) -> list[_ActivityEntry]:
        """The ``limit`` newest runs by start time in the window, older than ``before``.

        Temporal lists open runs first, then by close time descending, so a
        run's place in that order is not its start-time place.
        """
        exec_service = await WorkflowExecutionsService.connect(role=self.role)
        start_time_to = (
            _ceil_to_second(before.created_at) if before is not None else None
        )
        newest: list[_ActivityEntry] = []
        cursor: str | None = None
        while True:
            page = await exec_service.list_executions_paginated(
                pagination=CursorPaginationParams(
                    limit=config.TRACECAT__LIMIT_CURSOR_MAX, cursor=cursor
                ),
                workflow_id=workflow_id,
                start_time_from=since,
                start_time_to=start_time_to,
            )
            for execution in page.items:
                entry = _ActivityEntry(
                    position=_ActivityPosition(
                        created_at=execution.start_time,
                        is_event=False,
                        event_id=0,
                        run_id=execution.run_id,
                    ),
                    item=_run_started_activity(execution),
                )
                if entry.position.created_at < since:
                    continue
                if before is not None and entry.position.key() >= before.key():
                    continue
                newest.append(entry)
            newest.sort(key=lambda entry: entry.position.key(), reverse=True)
            del newest[limit:]
            if not page.has_more or page.next_cursor is None:
                return newest
            # Later runs closed before this one and so started before it too.
            last_close_time = page.items[-1].close_time if page.items else None
            if (
                len(newest) == limit
                and last_close_time is not None
                and last_close_time < newest[-1].position.created_at
            ):
                return newest
            cursor = page.next_cursor

    @require_scope("workflow:read")
    async def list_activity(
        self, workflow_id: WorkflowID, page: PageParams
    ) -> WorkflowActivityPage:
        """List a page of a workflow's stored events and runs in the window.

        Raises:
            TracecatNotFoundError: If the workflow is not in this workspace.
            PaginationError: If the cursor is not one this list returned.
        """
        before = (
            _decode_cursor(page.cursor, workflow_id)
            if page.cursor is not None
            else None
        )
        workflows = WorkflowsManagementService(self.session, role=self.role)
        if not await workflows.workflow_exists(workflow_id):
            raise TracecatNotFoundError(f"Workflow {workflow_id} not found")
        since = datetime.now(UTC) - WORKFLOW_ACTIVITY_WINDOW
        events, runs = await asyncio.gather(
            self._list_events(
                workflow_id, since=since, before=before, limit=page.limit + 1
            ),
            self._list_runs(
                workflow_id, since=since, before=before, limit=page.limit + 1
            ),
        )
        merged = sorted(
            [*events, *runs], key=lambda entry: entry.position.key(), reverse=True
        )
        entries = merged[: page.limit]
        has_more = len(merged) > page.limit
        items = [entry.item for entry in entries]

        user_ids = {item.user_id for item in items if item.user_id is not None}
        users = (
            [
                UserRead.model_validate(user, from_attributes=True)
                for user in await search_users(session=self.session, user_ids=user_ids)
            ]
            if user_ids
            else []
        )
        return WorkflowActivityPage(
            items=items,
            next_cursor=(
                _encode_cursor(workflow_id, entries[-1].position) if has_more else None
            ),
            has_more=has_more,
            users=users,
            since=since,
        )
