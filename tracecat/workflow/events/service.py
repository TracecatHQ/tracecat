"""Workflow events: one row per thing someone did to a workflow.

Events are written in the same transaction as the change, with the change
set (who made it, and how) of that transaction. Rows are only ever inserted.
Updates keep old and new settings, and only the refs of the draft actions
that changed, never their definitions.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from tracecat.auth.types import Role
from tracecat.change_sets.enums import ChangeActorType
from tracecat.change_sets.service import ChangeSetService
from tracecat.change_sets.values import cap_jsonable, json_equal
from tracecat.db.models import (
    Action,
    CaseTrigger,
    ChangeSet,
    Schedule,
    Workflow,
    WorkflowEvent,
)
from tracecat.identifiers import action as action_identifiers
from tracecat.identifiers.workflow import WorkflowID
from tracecat.service import BaseWorkspaceService
from tracecat.workflow.events.enums import WorkflowEventType
from tracecat.workflow.events.schemas import (
    RunViewedEvent,
    WorkflowDefinitionChange,
    WorkflowEventVariant,
    WorkflowScheduleChange,
    WorkflowSettingsChange,
    WorkflowUpdatedEvent,
)
from tracecat.workflow.events.types import WorkflowState

RUN_VIEW_EVENT_DEDUP_WINDOW = timedelta(minutes=5)

_METADATA_COLUMNS = (
    Workflow.title,
    Workflow.description,
    Workflow.status,
    Workflow.alias,
    Workflow.error_handler,
    Workflow.icon_url,
    Workflow.version,
)
_DEFINITION_COLUMNS = (
    Workflow.entrypoint,
    Workflow.expects,
    Workflow.expects_order,
    Workflow.returns,
    Workflow.config,
)
_ACTION_COLUMNS = (
    Action.type,
    Action.title,
    Action.description,
    Action.inputs,
    Action.control_flow,
    Action.is_interactive,
    Action.interaction,
    Action.environment,
)
_SCHEDULE_COLUMNS = (
    Schedule.status,
    Schedule.inputs,
    Schedule.cron,
    Schedule.every,
    Schedule.offset,
    Schedule.start_at,
    Schedule.end_at,
    Schedule.timeout,
)
_CASE_TRIGGER_COLUMNS = (
    CaseTrigger.status,
    CaseTrigger.event_types,
    CaseTrigger.tag_filters,
)


def _settings(
    columns: Sequence[InstrumentedAttribute[Any]], values: Sequence[Any]
) -> dict[str, Any]:
    """Column values as capped JSON, by column name."""
    return {
        column.key: cap_jsonable(value)
        for column, value in zip(columns, values, strict=True)
    }


def _changed_keys(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    return [
        key
        for key in dict.fromkeys([*old, *new])
        if not json_equal(old.get(key), new.get(key))
    ]


def settings_change(
    old: Mapping[str, Any], new: Mapping[str, Any]
) -> WorkflowSettingsChange | None:
    """The settings whose value changed, or None if none did."""
    keys = _changed_keys(old, new)
    if not keys:
        return None
    return WorkflowSettingsChange(
        old={key: old.get(key) for key in keys},
        new={key: new.get(key) for key in keys},
    )


def _definition_change(
    before: WorkflowState, after: WorkflowState
) -> WorkflowDefinitionChange | None:
    kept = before.actions.keys() & after.actions.keys()
    change = WorkflowDefinitionChange(
        actions_added=sorted(after.actions.keys() - before.actions.keys()),
        actions_removed=sorted(before.actions.keys() - after.actions.keys()),
        actions_edited=sorted(
            ref
            for ref in kept
            if not json_equal(before.actions[ref], after.actions[ref])
        ),
        settings=_changed_keys(before.definition, after.definition),
    )
    if not (
        change.actions_added
        or change.actions_removed
        or change.actions_edited
        or change.settings
    ):
        return None
    return change


def _schedule_changes(
    before: Mapping[uuid.UUID, dict[str, Any]],
    after: Mapping[uuid.UUID, dict[str, Any]],
) -> list[WorkflowScheduleChange]:
    changes: list[WorkflowScheduleChange] = []
    for schedule_id in sorted(before.keys() | after.keys(), key=str):
        old = before.get(schedule_id)
        new = after.get(schedule_id)
        if old is None or new is None:
            changes.append(
                WorkflowScheduleChange(schedule_id=schedule_id, old=old, new=new)
            )
        elif change := settings_change(old, new):
            changes.append(
                WorkflowScheduleChange(
                    schedule_id=schedule_id, old=change.old, new=change.new
                )
            )
    return changes


def workflow_updated_event(
    before: WorkflowState, after: WorkflowState
) -> WorkflowUpdatedEvent | None:
    """What changed between two states of a workflow, or None if nothing did."""
    event = WorkflowUpdatedEvent(
        metadata=settings_change(before.metadata, after.metadata),
        definition=_definition_change(before, after),
        schedules=_schedule_changes(before.schedules, after.schedules),
        case_trigger=settings_change(before.case_trigger, after.case_trigger),
    )
    if (
        event.metadata is None
        and event.definition is None
        and not event.schedules
        and event.case_trigger is None
    ):
        return None
    return event


class WorkflowEventsService(BaseWorkspaceService):
    """Record and list stored workflow events."""

    service_name = "workflow_events"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.change_sets = ChangeSetService(session=self.session, role=self.role)

    async def add_event(
        self, workflow_id: WorkflowID, event: WorkflowEventVariant
    ) -> None:
        """Write one event in the caller's transaction, with its change set."""
        change_set_id = await self.change_sets.current_id()
        await self.session.execute(
            sa.insert(WorkflowEvent).values(
                id=uuid.uuid4(),
                workspace_id=self.workspace_id,
                workflow_id=workflow_id,
                type=event.type,
                data=event.model_dump(exclude={"type"}, mode="json"),
                change_set_id=change_set_id,
                # Not now(): events of one transaction keep the order they
                # were written in.
                created_at=sa.func.clock_timestamp(),
            )
        )

    async def capture(self, workflow_id: WorkflowID) -> WorkflowState:
        """Read the settings an update event compares, as the database holds them now.

        Reads columns, not loaded objects, so pending writes are flushed and
        bulk updates are seen.
        """
        workflow = (
            await self.session.execute(
                sa.select(*_METADATA_COLUMNS, *_DEFINITION_COLUMNS).where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.id == workflow_id,
                )
            )
        ).one_or_none()
        actions = (
            await self.session.execute(
                sa.select(Action.id, Action.upstream_edges, *_ACTION_COLUMNS).where(
                    Action.workspace_id == self.workspace_id,
                    Action.workflow_id == workflow_id,
                )
            )
        ).all()
        schedules = (
            await self.session.execute(
                sa.select(Schedule.id, *_SCHEDULE_COLUMNS).where(
                    Schedule.workspace_id == self.workspace_id,
                    Schedule.workflow_id == workflow_id,
                )
            )
        ).all()
        case_trigger = (
            await self.session.execute(
                sa.select(*_CASE_TRIGGER_COLUMNS).where(
                    CaseTrigger.workspace_id == self.workspace_id,
                    CaseTrigger.workflow_id == workflow_id,
                )
            )
        ).one_or_none()

        metadata_size = len(_METADATA_COLUMNS)
        # Edges name their source by ID, which a definition rewrite changes.
        refs_by_id = {str(row.id): action_identifiers.ref(row.title) for row in actions}
        return WorkflowState(
            metadata=(
                _settings(_METADATA_COLUMNS, workflow[:metadata_size])
                if workflow is not None
                else {}
            ),
            definition=(
                _settings(_DEFINITION_COLUMNS, workflow[metadata_size:])
                if workflow is not None
                else {}
            ),
            actions={
                refs_by_id[str(row.id)]: {
                    **_settings(_ACTION_COLUMNS, row[2:]),
                    "upstream_edges": [
                        {
                            **edge,
                            "source_id": refs_by_id.get(
                                edge.get("source_id", ""), edge.get("source_id")
                            ),
                        }
                        for edge in row.upstream_edges or []
                    ],
                }
                for row in actions
            },
            schedules={
                row.id: _settings(_SCHEDULE_COLUMNS, row[1:]) for row in schedules
            },
            case_trigger=(
                _settings(_CASE_TRIGGER_COLUMNS, case_trigger)
                if case_trigger is not None
                else {}
            ),
        )

    async def record_workflow_updated(
        self, workflow_id: WorkflowID, before: WorkflowState
    ) -> bool:
        """Write a ``workflow_updated`` event for what changed since ``before``.

        Call it after the writes, before the commit. Writes nothing when no
        recorded setting changed, such as for a layout-only edit.

        Returns:
            Whether an event was written.
        """
        event = workflow_updated_event(before, await self.capture(workflow_id))
        if event is None:
            return False
        await self.add_event(workflow_id, event)
        return True

    async def record_run_viewed(self, workflow_id: WorkflowID, wf_exec_id: str) -> bool:
        """Write a ``run_viewed`` event in the caller's transaction.

        Returns:
            Whether an event was written: not when the actor is not a user,
            the workflow does not exist, or the same user already viewed this
            run within the dedupe window.
        """
        user_id = self.role.user_id
        if user_id is None:
            return False
        cutoff = datetime.now(UTC) - RUN_VIEW_EVENT_DEDUP_WINDOW
        workflow_exists = (
            sa.select(Workflow.id)
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id == workflow_id,
            )
            .exists()
        )
        already_viewed = (
            sa.select(WorkflowEvent.id)
            .join(
                ChangeSet,
                (ChangeSet.id == WorkflowEvent.change_set_id)
                & (ChangeSet.workspace_id == WorkflowEvent.workspace_id),
            )
            .where(
                WorkflowEvent.workspace_id == self.workspace_id,
                WorkflowEvent.workflow_id == workflow_id,
                WorkflowEvent.type == WorkflowEventType.RUN_VIEWED,
                WorkflowEvent.data["wf_exec_id"].astext == wf_exec_id,
                WorkflowEvent.created_at >= cutoff,
                sa.or_(
                    (ChangeSet.actor_type == ChangeActorType.USER)
                    & (ChangeSet.actor_id == user_id),
                    ChangeSet.on_behalf_of_user_id == user_id,
                ),
            )
            .exists()
        )
        result = await self.session.execute(sa.select(workflow_exists, already_viewed))
        exists, viewed = result.tuples().one()
        if not exists or viewed:
            return False
        await self.add_event(workflow_id, RunViewedEvent(wf_exec_id=wf_exec_id))
        return True

    async def get_event_seq(
        self, workflow_id: WorkflowID, event_id: uuid.UUID
    ) -> int | None:
        """The write sequence number of one of a workflow's events, if it exists."""
        statement = sa.select(WorkflowEvent.seq).where(
            WorkflowEvent.workspace_id == self.workspace_id,
            WorkflowEvent.workflow_id == workflow_id,
            WorkflowEvent.id == event_id,
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def list_events(
        self,
        workflow_id: WorkflowID,
        *,
        since: datetime,
        limit: int,
        before_created_at: datetime | None = None,
        before_seq: int = 0,
    ) -> Sequence[tuple[WorkflowEvent, ChangeSet | None]]:
        """A workflow's stored events since ``since``, newest first, each with its change set.

        Reads by ID only, so it also returns a deleted workflow's events.

        Args:
            workflow_id: The workflow, live or deleted.
            since: Oldest ``created_at`` to include.
            limit: Maximum events to return.
            before_created_at: Only events strictly older than the
                ``(before_created_at, before_seq)`` position.
            before_seq: Write-order tiebreak at ``before_created_at``.
        """
        statement = (
            sa.select(WorkflowEvent, ChangeSet)
            .outerjoin(
                ChangeSet,
                (ChangeSet.id == WorkflowEvent.change_set_id)
                & (ChangeSet.workspace_id == WorkflowEvent.workspace_id),
            )
            .where(
                WorkflowEvent.workspace_id == self.workspace_id,
                WorkflowEvent.workflow_id == workflow_id,
                WorkflowEvent.created_at >= since,
            )
        )
        if before_created_at is not None:
            statement = statement.where(
                sa.tuple_(WorkflowEvent.created_at, WorkflowEvent.seq)
                < (before_created_at, before_seq)
            )
        statement = statement.order_by(
            WorkflowEvent.created_at.desc(), WorkflowEvent.seq.desc()
        ).limit(limit)
        return (await self.session.execute(statement)).tuples().all()
