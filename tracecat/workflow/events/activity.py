"""Workflow activity: stored workflow events plus recent runs from Temporal."""

from __future__ import annotations

import asyncio
import base64
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import WorkflowExecution

from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.change_sets.enums import ChangeActorType
from tracecat.change_sets.schemas import ChangeSetRead
from tracecat.db.models import ChangeSet, WorkflowEvent
from tracecat.dsl.common import get_trigger_type_from_search_attr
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

    created_at: datetime
    is_event: bool
    tiebreak: int | str
    """A stored event's write sequence number, or a run's ID."""


@dataclass(frozen=True, slots=True)
class _EventEntry:
    event: WorkflowEvent
    change_set: ChangeSet | None

    @property
    def position(self) -> _ActivityPosition:
        return _ActivityPosition(
            created_at=self.event.created_at, is_event=True, tiebreak=self.event.seq
        )


@dataclass(frozen=True, slots=True)
class _RunEntry:
    run_id: str
    item: RunStartedActivity

    @property
    def position(self) -> _ActivityPosition:
        return _ActivityPosition(
            created_at=self.item.created_at, is_event=False, tiebreak=self.run_id
        )


type _Entry = _EventEntry | _RunEntry


class _CursorBase(BaseModel):
    """The last returned item's position, tied to the workflow it was issued for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workflow_id: uuid.UUID
    created_at: AwareDatetime


class _EventCursor(_CursorBase):
    """After a stored event, by public ID: write sequence numbers are shared by every workflow."""

    kind: Literal["event"] = "event"
    event_id: uuid.UUID


class _RunCursor(_CursorBase):
    kind: Literal["run"] = "run"
    run_id: str


type _ActivityCursor = Annotated[_EventCursor | _RunCursor, Field(discriminator="kind")]

_CursorAdapter: TypeAdapter[_ActivityCursor] = TypeAdapter(_ActivityCursor)


def _cursor_after(workflow_id: WorkflowID, entry: _Entry) -> _EventCursor | _RunCursor:
    if isinstance(entry, _EventEntry):
        return _EventCursor(
            workflow_id=workflow_id,
            created_at=entry.event.created_at,
            event_id=entry.event.id,
        )
    return _RunCursor(
        workflow_id=workflow_id, created_at=entry.item.created_at, run_id=entry.run_id
    )


def _encode_cursor(cursor: _EventCursor | _RunCursor) -> str:
    return base64.urlsafe_b64encode(cursor.model_dump_json().encode()).decode()


def _decode_cursor(
    cursor: str, workflow_id: WorkflowID, *, now: datetime
) -> _EventCursor | _RunCursor:
    """Read a cursor.

    Raises:
        PaginationError: If the cursor is malformed, for another workflow, or
            positioned in the future beyond clock skew.
    """
    try:
        decoded = _CursorAdapter.validate_json(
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


def _run_actor(execution: WorkflowExecution) -> ChangeSetRead:
    """The user who started a run, or Tracecat for a run no user started.

    Temporal records only the triggering user, so a run has no other actor.
    """
    raw_user_id = execution.typed_search_attributes.get(
        TemporalSearchAttr.TRIGGERED_BY_USER_ID.key
    )
    if raw_user_id:
        try:
            return ChangeSetRead(
                actor_type=ChangeActorType.USER, actor_id=uuid.UUID(raw_user_id)
            )
        except ValueError:
            pass
    return ChangeSetRead(actor_type=ChangeActorType.SYSTEM)


def _run_started_activity(execution: WorkflowExecution) -> RunStartedActivity:
    return RunStartedActivity(
        actor=_run_actor(execution),
        created_at=execution.start_time,
        wf_exec_id=execution.id,
        status=execution.status.name if execution.status else None,
        trigger_type=get_trigger_type_from_search_attr(
            execution.typed_search_attributes, execution.id
        ),
        close_time=execution.close_time,
    )


def _run_entry(execution: WorkflowExecution) -> _RunEntry:
    return _RunEntry(run_id=execution.run_id, item=_run_started_activity(execution))


def _runs_before(
    executions: Sequence[WorkflowExecution],
    *,
    since: datetime,
    before: _ActivityPosition | None,
) -> list[_RunEntry]:
    """Runs in the window strictly older than ``before``.

    Visibility bounds are whole seconds, so they can admit runs on either side.
    """
    entries = [_run_entry(execution) for execution in executions]
    return [
        entry
        for entry in entries
        if entry.item.created_at >= since
        and (before is None or entry.position < before)
    ]


def _item(
    entry: _Entry, actors: dict[uuid.UUID, ChangeSetRead]
) -> WorkflowActivityRead:
    if isinstance(entry, _RunEntry):
        return entry.item
    change_set = entry.change_set
    return _StoredActivityAdapter.validate_python(
        {
            **entry.event.data,
            "type": entry.event.type,
            "actor": actors.get(change_set.id) if change_set is not None else None,
            "created_at": entry.event.created_at,
        }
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
    ) -> list[_EventEntry]:
        events_before: tuple[datetime, int] | None = None
        if before is not None:
            # Sequence numbers start at 1, so 0 skips every event at a run's time.
            seq = before.tiebreak if isinstance(before.tiebreak, int) else 0
            events_before = (before.created_at, seq)
        rows = await self.events.list_events(
            workflow_id, since=since, before=events_before, limit=limit
        )
        return [
            _EventEntry(event=event, change_set=change_set)
            for event, change_set in rows
        ]

    async def _list_runs_in_mode(
        self,
        executions: WorkflowExecutionsService,
        workflow_id: WorkflowID,
        *,
        status_mode: WorkflowExecutionStatusFilterMode,
        page_size: int,
        listed_by: Callable[[WorkflowExecution], datetime | None],
        since: datetime,
        start_time_to: datetime | None,
        before: _ActivityPosition | None,
        limit: int,
    ) -> list[_RunEntry]:
        """The ``limit`` newest runs by start time, open or closed per ``status_mode``.

        Temporal lists runs newest first by ``listed_by``: start time for open
        runs, close time for closed ones. No run listed later started after
        the last one's ``listed_by`` time, so reading stops once that time is
        older than every run kept. Ties may come in any order, so they are
        read past.
        """
        newest: list[_RunEntry] = []
        cursor: str | None = None
        while True:
            page = await executions.list_executions_paginated(
                pagination=CursorPaginationParams(limit=page_size, cursor=cursor),
                workflow_id=workflow_id,
                statuses={"RUNNING"},
                status_mode=status_mode,
                start_time_from=since,
                start_time_to=start_time_to,
            )
            newest.extend(_runs_before(page.items, since=since, before=before))
            newest.sort(key=lambda entry: entry.position, reverse=True)
            del newest[limit:]
            if not page.has_more or page.next_cursor is None:
                return newest
            last_listed_at = listed_by(page.items[-1]) if page.items else None
            if (
                len(newest) == limit
                and last_listed_at is not None
                and last_listed_at < newest[-1].item.created_at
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
    ) -> list[_RunEntry]:
        """The ``limit`` newest runs by start time in the window, older than ``before``."""
        executions = await WorkflowExecutionsService.connect(role=self.role)
        start_time_to = (
            _ceil_to_second(before.created_at) if before is not None else None
        )
        open_runs, closed_runs = await asyncio.gather(
            self._list_runs_in_mode(
                executions,
                workflow_id,
                status_mode=WorkflowExecutionStatusFilterMode.INCLUDE,
                page_size=min(limit, config.TRACECAT__LIMIT_CURSOR_MAX),
                listed_by=lambda execution: execution.start_time,
                since=since,
                start_time_to=start_time_to,
                before=before,
                limit=limit,
            ),
            self._list_runs_in_mode(
                executions,
                workflow_id,
                status_mode=WorkflowExecutionStatusFilterMode.EXCLUDE,
                page_size=config.TRACECAT__LIMIT_CURSOR_MAX,
                listed_by=lambda execution: execution.close_time,
                since=since,
                start_time_to=start_time_to,
                before=before,
                limit=limit,
            ),
        )
        # A run that closes between the two queries shows up in both.
        by_run_id = {entry.run_id: entry for entry in [*open_runs, *closed_runs]}
        return sorted(
            by_run_id.values(), key=lambda entry: entry.position, reverse=True
        )[:limit]

    async def _list_entries(
        self,
        workflow_id: WorkflowID,
        *,
        since: datetime,
        before: _ActivityPosition | None,
        limit: int,
    ) -> tuple[list[_Entry], bool]:
        """The ``limit`` newest events and runs older than ``before``, and whether more remain."""
        # Runs come from Temporal only, so the session runs one statement at a time.
        runs, events = await asyncio.gather(
            self._list_runs(workflow_id, since=since, before=before, limit=limit + 1),
            self._list_events(workflow_id, since=since, before=before, limit=limit + 1),
        )
        entries: list[_Entry] = sorted(
            [*events, *runs], key=lambda entry: entry.position, reverse=True
        )
        return entries[:limit], len(entries) > limit

    async def _cursor_position(
        self, workflow_id: WorkflowID, cursor: _EventCursor | _RunCursor
    ) -> _ActivityPosition:
        """Resolve a cursor to its feed position.

        Raises:
            PaginationError: If the cursor's event is not in this workflow.
        """
        if isinstance(cursor, _RunCursor):
            return _ActivityPosition(
                created_at=cursor.created_at, is_event=False, tiebreak=cursor.run_id
            )
        seq = await self.events.get_event_seq(workflow_id, cursor.event_id)
        if seq is None:
            raise PaginationError(
                "Cursor event not found", code=PaginationErrorCode.INVALID_CURSOR
            )
        return _ActivityPosition(
            created_at=cursor.created_at, is_event=True, tiebreak=seq
        )

    @require_scope("workflow:read")
    async def list_activity(
        self, workflow_id: WorkflowID, page: PageParams
    ) -> WorkflowActivityPage:
        """List a page of a workflow's stored events and runs in the window.

        Reads by ID only, so a deleted workflow's history is listed too.

        Raises:
            PaginationError: If the cursor is not one this list returned.
        """
        now = datetime.now(UTC)
        since = now - WORKFLOW_ACTIVITY_WINDOW
        cursor = (
            _decode_cursor(page.cursor, workflow_id, now=now)
            if page.cursor is not None
            else None
        )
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
        entries, has_more = await self._list_entries(
            workflow_id, since=since, before=before, limit=page.limit
        )
        change_sets = self.events.change_sets
        actors = await change_sets.named_actors(
            [
                entry.change_set
                for entry in entries
                if isinstance(entry, _EventEntry) and entry.change_set is not None
            ]
        )
        items = [_item(entry, actors) for entry in entries]
        users = await change_sets.users_named(
            item.actor for item in items if item.actor is not None
        )
        return WorkflowActivityPage(
            items=items,
            next_cursor=(
                _encode_cursor(_cursor_after(workflow_id, entries[-1]))
                if has_more
                else None
            ),
            has_more=has_more,
            users=users,
            since=since,
        )
