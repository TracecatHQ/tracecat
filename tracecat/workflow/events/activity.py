"""Workflow activity: stored workflow events plus recent runs from Temporal."""

from __future__ import annotations

import asyncio
import base64
import uuid
from collections.abc import Sequence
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
from tracecat.workflow.executions.schemas import WorkflowExecutionStatusFilterMode
from tracecat.workflow.executions.service import WorkflowExecutionsService
from tracecat.workflow.management.management import WorkflowsManagementService

WORKFLOW_ACTIVITY_WINDOW = timedelta(days=7)
CURSOR_CLOCK_SKEW = timedelta(hours=1)

_StoredActivityAdapter: TypeAdapter[StoredWorkflowActivity] = TypeAdapter(
    StoredWorkflowActivity
)


@dataclass(frozen=True, slots=True, order=True)
class _ActivityPosition:
    """An item's place in the feed. Newest first sorts these descending.

    At one ``created_at``, stored events sort before runs.
    """

    created_at: AwareDatetime
    is_event: bool
    event_id: int
    run_id: str


@dataclass(frozen=True, slots=True)
class _ActivityEntry:
    position: _ActivityPosition
    item: WorkflowActivityRead
    event_id: uuid.UUID | None = None


class _ActivityCursor(BaseModel):
    """The last returned item's position, tied to the workflow it was issued for.

    Stored events are referenced by public ID, since surrogate IDs are a
    database-wide sequence.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    workflow_id: uuid.UUID
    created_at: AwareDatetime
    event_id: uuid.UUID | None
    run_id: str


def _encode_cursor(
    workflow_id: WorkflowID,
    position: _ActivityPosition,
    *,
    event_id: uuid.UUID | None = None,
) -> str:
    cursor = _ActivityCursor(
        workflow_id=workflow_id,
        created_at=position.created_at,
        event_id=event_id,
        run_id=position.run_id,
    )
    return base64.urlsafe_b64encode(cursor.model_dump_json().encode()).decode()


def _decode_cursor(
    cursor: str, workflow_id: WorkflowID, *, now: datetime
) -> _ActivityCursor:
    """Read a cursor.

    Raises:
        PaginationError: If the cursor is malformed, for another workflow, or
            positioned in the future beyond clock skew.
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
    # Bounded values stay in range for whole-second rounding and UTC conversion.
    if decoded.created_at > now + CURSOR_CLOCK_SKEW:
        raise PaginationError(
            "Cursor is in the future", code=PaginationErrorCode.INVALID_CURSOR
        )
    return decoded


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


def _run_entry(execution: WorkflowExecution) -> _ActivityEntry:
    return _ActivityEntry(
        position=_ActivityPosition(
            created_at=execution.start_time,
            is_event=False,
            event_id=0,
            run_id=execution.run_id,
        ),
        item=_run_started_activity(execution),
    )


def _runs_before(
    executions: Sequence[WorkflowExecution],
    *,
    since: datetime,
    before: _ActivityPosition | None,
) -> list[_ActivityEntry]:
    """Runs in the window strictly older than ``before``.

    Visibility bounds are whole seconds, so they can admit runs on either side.
    """
    entries = [_run_entry(execution) for execution in executions]
    return [
        entry
        for entry in entries
        if entry.position.created_at >= since
        and (before is None or entry.position < before)
    ]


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
        before_created_at: datetime | None = None
        before_event_id = 0
        if before is not None:
            before_created_at = before.created_at
            # Surrogate IDs start at 1, so 0 skips every event at a run's time.
            before_event_id = before.event_id if before.is_event else 0
        db_events = await self.events.list_events(
            workflow_id,
            since=since,
            before_created_at=before_created_at,
            before_event_id=before_event_id,
            limit=limit,
        )
        return [
            _ActivityEntry(
                position=_ActivityPosition(
                    created_at=db_event.created_at,
                    is_event=True,
                    event_id=db_event.surrogate_id,
                    run_id="",
                ),
                event_id=db_event.id,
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

    async def _list_open_runs(
        self,
        executions: WorkflowExecutionsService,
        workflow_id: WorkflowID,
        *,
        since: datetime,
        start_time_to: datetime | None,
        before: _ActivityPosition | None,
        limit: int,
    ) -> list[_ActivityEntry]:
        """The ``limit`` newest open runs.

        Temporal lists open runs newest start first, but its order within a
        start-time tie can differ from the feed's, so read past the tie.
        """
        newest: list[_ActivityEntry] = []
        cursor: str | None = None
        while True:
            page = await executions.list_executions_paginated(
                pagination=CursorPaginationParams(
                    limit=min(limit, config.TRACECAT__LIMIT_CURSOR_MAX), cursor=cursor
                ),
                workflow_id=workflow_id,
                statuses={"RUNNING"},
                start_time_from=since,
                start_time_to=start_time_to,
            )
            newest.extend(_runs_before(page.items, since=since, before=before))
            newest.sort(key=lambda entry: entry.position, reverse=True)
            del newest[limit:]
            if not page.has_more or page.next_cursor is None:
                return newest
            last_start_time = page.items[-1].start_time if page.items else None
            if (
                len(newest) == limit
                and last_start_time is not None
                and last_start_time < newest[-1].position.created_at
            ):
                return newest
            cursor = page.next_cursor

    async def _list_closed_runs(
        self,
        executions: WorkflowExecutionsService,
        workflow_id: WorkflowID,
        *,
        since: datetime,
        start_time_to: datetime | None,
        before: _ActivityPosition | None,
        limit: int,
    ) -> list[_ActivityEntry]:
        """The ``limit`` newest closed runs by start time.

        Temporal lists closed runs by close time descending, so a run's place
        in that order is not its start-time place.
        """
        newest: list[_ActivityEntry] = []
        cursor: str | None = None
        while True:
            page = await executions.list_executions_paginated(
                pagination=CursorPaginationParams(
                    limit=config.TRACECAT__LIMIT_CURSOR_MAX, cursor=cursor
                ),
                workflow_id=workflow_id,
                statuses={"RUNNING"},
                status_mode=WorkflowExecutionStatusFilterMode.EXCLUDE,
                start_time_from=since,
                start_time_to=start_time_to,
            )
            newest.extend(_runs_before(page.items, since=since, before=before))
            newest.sort(key=lambda entry: entry.position, reverse=True)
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

    async def _list_runs(
        self,
        workflow_id: WorkflowID,
        *,
        since: datetime,
        before: _ActivityPosition | None,
        limit: int,
    ) -> list[_ActivityEntry]:
        """The ``limit`` newest runs by start time in the window, older than ``before``."""
        executions = await WorkflowExecutionsService.connect(role=self.role)
        start_time_to = (
            _ceil_to_second(before.created_at) if before is not None else None
        )
        open_runs, closed_runs = await asyncio.gather(
            self._list_open_runs(
                executions,
                workflow_id,
                since=since,
                start_time_to=start_time_to,
                before=before,
                limit=limit,
            ),
            self._list_closed_runs(
                executions,
                workflow_id,
                since=since,
                start_time_to=start_time_to,
                before=before,
                limit=limit,
            ),
        )
        # A run that closes between the two queries shows up in both.
        by_run_id = {
            entry.position.run_id: entry for entry in [*open_runs, *closed_runs]
        }
        return sorted(
            by_run_id.values(), key=lambda entry: entry.position, reverse=True
        )[:limit]

    async def _cursor_position(
        self, workflow_id: WorkflowID, cursor: _ActivityCursor
    ) -> _ActivityPosition:
        """Resolve a cursor to its feed position.

        Raises:
            PaginationError: If the cursor's event is not in this workflow.
        """
        if cursor.event_id is None:
            return _ActivityPosition(
                created_at=cursor.created_at,
                is_event=False,
                event_id=0,
                run_id=cursor.run_id,
            )
        surrogate_id = await self.events.get_event_surrogate_id(
            workflow_id, cursor.event_id
        )
        if surrogate_id is None:
            raise PaginationError(
                "Cursor event not found", code=PaginationErrorCode.INVALID_CURSOR
            )
        return _ActivityPosition(
            created_at=cursor.created_at,
            is_event=True,
            event_id=surrogate_id,
            run_id="",
        )

    @require_scope("workflow:read")
    async def list_activity(
        self, workflow_id: WorkflowID, page: PageParams
    ) -> WorkflowActivityPage:
        """List a page of a workflow's stored events and runs in the window.

        Raises:
            TracecatNotFoundError: If the workflow is not in this workspace.
            PaginationError: If the cursor is not one this list returned.
        """
        now = datetime.now(UTC)
        since = now - WORKFLOW_ACTIVITY_WINDOW
        cursor = (
            _decode_cursor(page.cursor, workflow_id, now=now)
            if page.cursor is not None
            else None
        )
        workflows = WorkflowsManagementService(self.session, role=self.role)
        if not await workflows.workflow_exists(workflow_id):
            raise TracecatNotFoundError(f"Workflow {workflow_id} not found")
        before = (
            await self._cursor_position(workflow_id, cursor)
            if cursor is not None
            else None
        )
        # The window slid past the cursor, so nothing older remains in it.
        if before is not None and before.created_at < since:
            return WorkflowActivityPage(
                items=[], next_cursor=None, has_more=False, users=[], since=since
            )
        events, runs = await asyncio.gather(
            self._list_events(
                workflow_id, since=since, before=before, limit=page.limit + 1
            ),
            self._list_runs(
                workflow_id, since=since, before=before, limit=page.limit + 1
            ),
        )
        merged = sorted(
            [*events, *runs], key=lambda entry: entry.position, reverse=True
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
                _encode_cursor(
                    workflow_id, entries[-1].position, event_id=entries[-1].event_id
                )
                if has_more
                else None
            ),
            has_more=has_more,
            users=users,
            since=since,
        )
