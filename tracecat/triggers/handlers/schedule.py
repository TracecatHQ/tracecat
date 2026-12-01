"""Handler for ``schedule`` triggers."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select

from tracecat.db.models import Schedule, Trigger
from tracecat.exceptions import TracecatConflictError, TracecatNotFoundError
from tracecat.identifiers.schedules import ScheduleUUID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    EventSourceKind,
    TriggerErrorCode,
    TriggerKind,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.handlers.base import (
    BaseTriggerHandler,
    HandlerContext,
    RunsQueryFilter,
    check_can_run,
    get_trigger_row,
    not_found,
)
from tracecat.triggers.schemas import (
    ScheduleTriggerConfig,
    ScheduleTriggerConfigRead,
    TriggerConfigRead,
    TriggerCreate,
    TriggerUpdate,
)
from tracecat.workflow.executions.enums import TriggerType
from tracecat.workflow.schedules.schemas import ScheduleCreate, ScheduleUpdate
from tracecat.workflow.schedules.service import WorkflowSchedulesService

# Until schedules start their targets through bindings, the Temporal schedule
# runs the schedule's workflow and ignores every binding.
_SCHEDULE_TARGET_FIXED = (
    "A schedule trigger runs its schedule's workflow only, so its target"
    " cannot be added, changed or removed. Create another schedule for"
    " another workflow."
)


class ScheduleTriggerHandler(BaseTriggerHandler):
    """Trigger handler for ``schedule`` triggers."""

    kind: TriggerKind = TriggerKind.SCHEDULE
    entitlement: Entitlement | None = None
    read_scope: str | None = "schedule:read"
    source_kinds: frozenset[EventSourceKind] = frozenset()
    fixed_target_message: str | None = _SCHEDULE_TARGET_FIXED
    trigger_type: TriggerType = TriggerType.SCHEDULED
    agent_event_notice: str | None = None

    async def read_configs(
        self, ctx: HandlerContext, trigger_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, TriggerConfigRead]:
        """Hydrate ``schedule`` trigger configs from ``schedule`` rows."""
        schedules = await ctx.session.scalars(
            select(Schedule).where(
                Schedule.workspace_id == ctx.workspace_id,
                Schedule.trigger_id.in_(trigger_ids),
            )
        )
        return {
            schedule.trigger_id: _schedule_config(schedule)
            for schedule in schedules
            if schedule.trigger_id is not None
        }

    async def create(self, ctx: HandlerContext, params: TriggerCreate) -> Trigger:
        """Create a schedule, its trigger row and its workflow binding.

        The schedule service writes all three. Creating the schedule needs
        ``schedule:create``, as ``POST /schedules`` does; the binding makes
        the schedule run the workflow, so it also needs ``workflow:execute``.
        """
        config = params.config
        if not isinstance(config, ScheduleTriggerConfig):
            raise TypeError(f"Expected ScheduleTriggerConfig, got {type(config)}")
        check_can_run(ctx.role, TriggerTargetType.WORKFLOW)
        schedules = WorkflowSchedulesService(ctx.session, ctx.role)
        try:
            schedule = await schedules.create_trigger_schedule(
                ScheduleCreate(
                    workflow_id=config.workflow_id,
                    status=params.status.value,
                    **_schedule_settings(config),
                ),
                trigger_name=params.name,
            )
        except TracecatNotFoundError as e:
            await ctx.session.rollback()
            raise not_found("Workflow") from e
        except TracecatConflictError as e:
            await ctx.session.rollback()
            raise TriggerError(TriggerErrorCode.CONFLICT, str(e)) from e
        except BaseException:
            await ctx.session.rollback()
            raise
        if schedule.trigger_id is None:
            raise RuntimeError(f"Schedule {schedule.id} was created without a trigger")
        return await get_trigger_row(ctx, schedule.trigger_id)

    async def update(
        self, ctx: HandlerContext, trigger: Trigger, params: TriggerUpdate
    ) -> Trigger:
        """Send a trigger update to its schedule, which commits it.

        The schedule service writes the name, status and settings and commits.
        It locks the workflow before the trigger row, the same order as
        ``/schedules``, so the header must not be dirtied (and flushed) before
        this call. A config replaces every schedule setting; its workflow must
        stay the schedule's.
        """
        update: dict[str, Any] = {}
        if isinstance(params.config, ScheduleTriggerConfig):
            workflow_id = await ctx.session.scalar(
                select(Schedule.workflow_id).where(
                    Schedule.workspace_id == ctx.workspace_id,
                    Schedule.trigger_id == trigger.id,
                )
            )
            if workflow_id != WorkflowUUID.new(params.config.workflow_id):
                raise TriggerError(
                    TriggerErrorCode.INVALID,
                    "A schedule's workflow cannot change. Create a schedule for"
                    " the other workflow instead.",
                )
            update |= _schedule_settings(params.config)
        if params.status is not None:
            update["status"] = params.status.value
        schedules = WorkflowSchedulesService(ctx.session, ctx.role)
        try:
            await schedules.update_trigger_schedule(
                trigger.id, ScheduleUpdate(**update), trigger_name=params.name
            )
        except TracecatNotFoundError as e:
            raise not_found("Trigger") from e
        # Committed: nothing after this may fail and report the change as
        # failed. Callers read the trigger back themselves.
        return trigger

    async def delete(self, ctx: HandlerContext, trigger: Trigger) -> None:
        """Delete the schedule (Temporal schedule included); DB trigger removes header."""
        schedules = WorkflowSchedulesService(ctx.session, ctx.role)
        try:
            # Commits. The schedule's database trigger deletes the trigger row.
            await schedules.delete_trigger_schedule(trigger.id)
        except TracecatNotFoundError as e:
            await ctx.session.rollback()
            raise not_found("Trigger") from e
        except BaseException:
            await ctx.session.rollback()
            raise

    async def own_workflow_id(
        self, ctx: HandlerContext, trigger: Trigger
    ) -> uuid.UUID | None:
        """Return the schedule's workflow ID, failing closed if the row is missing."""
        row = (
            await ctx.session.execute(
                select(Schedule.workflow_id).where(
                    Schedule.workspace_id == ctx.workspace_id,
                    Schedule.trigger_id == trigger.id,
                )
            )
        ).one_or_none()
        if row is None:
            raise not_found("Trigger settings")
        return row[0]

    def runs_query_filter(self, config: TriggerConfigRead) -> RunsQueryFilter:
        """Schedules query Temporal by ``TemporalScheduledById`` for workflow runs."""
        if not isinstance(config, ScheduleTriggerConfigRead):
            raise TypeError(f"Expected ScheduleTriggerConfigRead, got {type(config)}")
        return RunsQueryFilter(
            scheduled_by=config.schedule_id,
            workflows_only=True,
            allow_missing_search_attr=False,
        )


def _schedule_settings(config: ScheduleTriggerConfig) -> dict[str, Any]:
    """A schedule trigger config's schedule settings: all but kind and workflow."""
    return config.model_dump(exclude={"kind", "workflow_id"})


def _schedule_config(schedule: Schedule) -> ScheduleTriggerConfigRead:
    """The trigger view of a schedule row.

    Built without validation: a row the ``/schedules`` routes wrote is shown
    as it is, even one an update left without cron or interval.
    """
    return ScheduleTriggerConfigRead.model_construct(
        kind=TriggerKind.SCHEDULE,
        workflow_id=WorkflowUUID.new(schedule.workflow_id),
        schedule_id=ScheduleUUID.new(schedule.id),
        cron=schedule.cron,
        every=schedule.every,
        offset=schedule.offset,
        start_at=schedule.start_at,
        end_at=schedule.end_at,
        timeout=schedule.timeout or 0,
        inputs=schedule.inputs,
    )
