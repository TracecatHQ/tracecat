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
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.change_sets.enums import ChangeActorType
from tracecat.change_sets.schemas import ChangeSetRead
from tracecat.change_sets.service import ChangeSetService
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
from tracecat.workflow.events.enums import WorkflowEventType
from tracecat.workflow.events.schemas import (
    RunStartedActivity,
    StoredWorkflowActivity,
    WorkflowActivityPage,
    WorkflowActivityRead,
    WorkflowDefinitionChange,
    WorkflowScheduleChange,
    WorkflowSettingsChange,
    WorkflowUpdatedActivity,
    WorkflowUpdatedEvent,
)
from tracecat.workflow.events.service import WorkflowEventsService, settings_change
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.executions.schemas import WorkflowExecutionStatusFilterMode
from tracecat.workflow.executions.service import WorkflowExecutionsService

WORKFLOW_ACTIVITY_WINDOW = timedelta(days=7)
CURSOR_CLOCK_SKEW = timedelta(hours=1)
UPDATE_GROUP_WINDOW = timedelta(minutes=5)
"""Consecutive updates by one actor this close to the group's newest show as one."""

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
    seq: int
    run_id: str


@dataclass(frozen=True, slots=True)
class _EventEntry:
    position: _ActivityPosition
    event: WorkflowEvent
    change_set: ChangeSet | None


@dataclass(frozen=True, slots=True)
class _RunEntry:
    position: _ActivityPosition
    item: RunStartedActivity


type _Entry = _EventEntry | _RunEntry


class _ActivityCursor(BaseModel):
    """The last returned item's position, tied to the workflow it was issued for.

    Stored events are referenced by public ID, since write sequence numbers
    are shared by every workflow.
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
    return _RunEntry(
        position=_ActivityPosition(
            created_at=execution.start_time,
            is_event=False,
            seq=0,
            run_id=execution.run_id,
        ),
        item=_run_started_activity(execution),
    )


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
        if entry.position.created_at >= since
        and (before is None or entry.position < before)
    ]


def _merge_settings(
    older: WorkflowSettingsChange | None, newer: WorkflowSettingsChange | None
) -> WorkflowSettingsChange | None:
    """Each setting's earliest old value and latest new value; None if they match."""
    if older is None:
        return newer
    if newer is None:
        return older
    return settings_change({**newer.old, **older.old}, {**older.new, **newer.new})


def _merge_definition(
    older: WorkflowDefinitionChange | None, newer: WorkflowDefinitionChange | None
) -> WorkflowDefinitionChange | None:
    if older is None:
        return newer
    if newer is None:
        return older
    added = {*older.actions_added, *newer.actions_added}
    removed = {*older.actions_removed, *newer.actions_removed}
    edited = {*older.actions_edited, *newer.actions_edited} - added - removed
    return WorkflowDefinitionChange(
        actions_added=sorted(added),
        actions_removed=sorted(removed),
        actions_edited=sorted(edited),
        settings=list(dict.fromkeys([*older.settings, *newer.settings])),
    )


def _merge_schedules(
    older: Sequence[WorkflowScheduleChange], newer: Sequence[WorkflowScheduleChange]
) -> list[WorkflowScheduleChange]:
    merged = {change.schedule_id: change for change in older}
    for change in newer:
        prior = merged.pop(change.schedule_id, None)
        if prior is None:
            merged[change.schedule_id] = change
            continue
        # Null old means it was added, null new that it was removed.
        old = None if prior.old is None else {**(change.old or {}), **prior.old}
        new = None if change.new is None else {**(prior.new or {}), **change.new}
        if old is not None and new is not None:
            if (diff := settings_change(old, new)) is None:
                continue
            old, new = diff.old, diff.new
        elif old is None and new is None:
            continue
        merged[change.schedule_id] = WorkflowScheduleChange(
            schedule_id=change.schedule_id, old=old, new=new
        )
    return sorted(merged.values(), key=lambda change: str(change.schedule_id))


def merge_workflow_updates(
    older: WorkflowUpdatedEvent, newer: WorkflowUpdatedEvent
) -> WorkflowUpdatedEvent:
    """One update with the net effect of two consecutive ones."""
    return WorkflowUpdatedEvent(
        metadata=_merge_settings(older.metadata, newer.metadata),
        definition=_merge_definition(older.definition, newer.definition),
        schedules=_merge_schedules(older.schedules, newer.schedules),
        case_trigger=_merge_settings(older.case_trigger, newer.case_trigger),
    )


def _actor_identity(
    change_set: ChangeSet,
) -> tuple[str, uuid.UUID | None, uuid.UUID | None, str | None]:
    return (
        change_set.actor_type,
        change_set.actor_id,
        change_set.on_behalf_of_user_id,
        change_set.via,
    )


def _joins_group(group: list[_Entry], entry: _Entry) -> bool:
    """Whether an entry is another update by the group's actor, close enough to its newest."""
    newest = group[0]
    if not (isinstance(newest, _EventEntry) and isinstance(entry, _EventEntry)):
        return False
    if (
        newest.event.type != WorkflowEventType.WORKFLOW_UPDATED
        or entry.event.type != WorkflowEventType.WORKFLOW_UPDATED
        or newest.change_set is None
        or entry.change_set is None
    ):
        return False
    return _actor_identity(newest.change_set) == _actor_identity(entry.change_set) and (
        newest.position.created_at - entry.position.created_at <= UPDATE_GROUP_WINDOW
    )


def _group(entries: Sequence[_Entry]) -> list[list[_Entry]]:
    """Feed items, newest first: each entry alone, except runs of grouped updates."""
    groups: list[list[_Entry]] = []
    for entry in entries:
        if groups and _joins_group(groups[-1], entry):
            groups[-1].append(entry)
        else:
            groups.append([entry])
    return groups


def _event_item(
    group: list[_Entry], actors: dict[uuid.UUID, ChangeSetRead]
) -> WorkflowActivityRead:
    """A feed item for one entry, or for a group of updates merged."""
    newest = group[0]
    if isinstance(newest, _RunEntry):
        return newest.item
    actor = actors.get(newest.change_set.id) if newest.change_set else None
    if len(group) == 1:
        return _StoredActivityAdapter.validate_python(
            {
                **newest.event.data,
                "type": newest.event.type,
                "actor": actor,
                "created_at": newest.event.created_at,
            }
        )
    updates = [
        WorkflowUpdatedEvent.model_validate(entry.event.data)
        for entry in reversed(group)
        if isinstance(entry, _EventEntry)
    ]
    merged = updates[0]
    for update in updates[1:]:
        merged = merge_workflow_updates(merged, update)
    return WorkflowUpdatedActivity(
        metadata=merged.metadata,
        definition=merged.definition,
        schedules=merged.schedules,
        case_trigger=merged.case_trigger,
        actor=actor,
        created_at=newest.event.created_at,
    )


class WorkflowActivityService(BaseWorkspaceService):
    """Read a workflow's stored events merged with its recent runs."""

    service_name = "workflow_activity"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.events = WorkflowEventsService(session, role=self.role)
        self.change_sets = ChangeSetService(session=self.session, role=self.role)

    async def _list_events(
        self,
        workflow_id: WorkflowID,
        *,
        since: datetime,
        before: _ActivityPosition | None,
        limit: int,
    ) -> list[_EventEntry]:
        before_created_at: datetime | None = None
        before_seq = 0
        if before is not None:
            before_created_at = before.created_at
            # Sequence numbers start at 1, so 0 skips every event at a run's time.
            before_seq = before.seq if before.is_event else 0
        rows = await self.events.list_events(
            workflow_id,
            since=since,
            before_created_at=before_created_at,
            before_seq=before_seq,
            limit=limit,
        )
        return [
            _EventEntry(
                position=_ActivityPosition(
                    created_at=event.created_at,
                    is_event=True,
                    seq=event.seq,
                    run_id="",
                ),
                event=event,
                change_set=change_set,
            )
            for event, change_set in rows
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
    ) -> list[_RunEntry]:
        """The ``limit`` newest open runs.

        Temporal lists open runs newest start first, but its order within a
        start-time tie can differ from the feed's, so read past the tie.
        """
        newest: list[_RunEntry] = []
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
    ) -> list[_RunEntry]:
        """The ``limit`` newest closed runs by start time.

        Temporal lists closed runs by close time descending, so a run's place
        in that order is not its start-time place.
        """
        newest: list[_RunEntry] = []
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
    ) -> list[_RunEntry]:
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

    async def _list_groups(
        self,
        workflow_id: WorkflowID,
        *,
        since: datetime,
        before: _ActivityPosition | None,
        limit: int,
    ) -> tuple[list[list[_Entry]], bool]:
        """The ``limit`` newest feed items older than ``before``, and whether more remain.

        Reads events in batches until the last item returned is complete, so
        a group of updates is never split across pages.
        """
        runs = await self._list_runs(
            workflow_id, since=since, before=before, limit=limit + 1
        )
        events: list[_EventEntry] = []
        events_before = before
        while True:
            batch = await self._list_events(
                workflow_id, since=since, before=events_before, limit=limit + 1
            )
            events.extend(batch)
            entries: list[_Entry] = sorted(
                [*events, *runs], key=lambda entry: entry.position, reverse=True
            )
            if len(batch) <= limit:
                groups = _group(entries)
                return groups[:limit], len(groups) > limit
            # Unread events are older than the last one read, so only the
            # entries down to it are in final order, and its group may go on.
            horizon = events[-1].position
            groups = _group([entry for entry in entries if entry.position >= horizon])
            if len(groups) > limit:
                return groups[:limit], True
            events_before = horizon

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
                seq=0,
                run_id=cursor.run_id,
            )
        seq = await self.events.get_event_seq(workflow_id, cursor.event_id)
        if seq is None:
            raise PaginationError(
                "Cursor event not found", code=PaginationErrorCode.INVALID_CURSOR
            )
        return _ActivityPosition(
            created_at=cursor.created_at, is_event=True, seq=seq, run_id=""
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
        groups, has_more = await self._list_groups(
            workflow_id, since=since, before=before, limit=page.limit
        )
        actors = await self.change_sets.named_actors(
            [
                entry.change_set
                for group in groups
                for entry in group
                if isinstance(entry, _EventEntry) and entry.change_set is not None
            ]
        )
        items = [_event_item(group, actors) for group in groups]
        users = await self.change_sets.users_named(
            item.actor for item in items if item.actor is not None
        )
        next_cursor: str | None = None
        if has_more:
            last = groups[-1][-1]
            next_cursor = _encode_cursor(
                workflow_id,
                last.position,
                event_id=last.event.id if isinstance(last, _EventEntry) else None,
            )
        return WorkflowActivityPage(
            items=items,
            next_cursor=next_cursor,
            has_more=has_more,
            users=users,
            since=since,
        )
