"""Handler for ``schedule`` triggers."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Coroutine, Sequence
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction
from temporalio.service import RPCError, RPCStatusCode

from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.locks import lock_trigger_config
from tracecat.db.models import Schedule, Trigger, TriggerBinding
from tracecat.db.session_events import AfterCommitQueue
from tracecat.dsl.client import get_temporal_client
from tracecat.exceptions import TracecatConflictError, TracecatNotFoundError
from tracecat.identifiers.schedules import ScheduleUUID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.logger import logger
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
from tracecat.workflow.executions.trigger_link import trigger_id_registered
from tracecat.workflow.schedules import bridge
from tracecat.workflow.schedules.schemas import ScheduleCreate, ScheduleUpdate
from tracecat.workflow.schedules.service import WorkflowSchedulesService

# Without ``trigger_targets`` a schedule runs its own workflow only, and its
# bindings stay as they are, with today's refusal.
_SCHEDULE_TARGET_FIXED = (
    "A schedule trigger runs its schedule's workflow only, so its target"
    " cannot be added, changed or removed. Create another schedule for"
    " another workflow."
)


_ROLLBACK_SWITCHES: set[asyncio.Task[None]] = set()
"""Switch-backs scheduled by a rollback, held so they finish."""

# A Temporal schedule not found yet is waited for this long in all, about 2 s,
# while the trigger config lock is held.
_SWITCH_NOT_FOUND_ATTEMPTS = 4
_SWITCH_NOT_FOUND_DELAY_SECONDS = 0.5


class ScheduleTriggerHandler(BaseTriggerHandler):
    """Trigger handler for ``schedule`` triggers."""

    kind: TriggerKind = TriggerKind.SCHEDULE
    entitlement: Entitlement | None = None
    read_scope: str | None = "schedule:read"
    source_kinds: frozenset[EventSourceKind] = frozenset()
    fixed_target_message: str | None = None
    targets_locked_message: str | None = _SCHEDULE_TARGET_FIXED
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
        """Schedules query Temporal by ``TemporalScheduledById``.

        Runs the schedule's own action started carry it. Runs the starter
        workflow started (``tracecat.workflow.schedules.starter``) carry the
        trigger's ``TracecatTriggerId`` instead, so the runs service matches
        either one.
        """
        if not isinstance(config, ScheduleTriggerConfigRead):
            raise TypeError(f"Expected ScheduleTriggerConfigRead, got {type(config)}")
        return RunsQueryFilter(
            scheduled_by=config.schedule_id,
            workflows_only=True,
            allow_missing_search_attr=False,
        )


async def sync_schedule_action(ctx: HandlerContext, trigger: Trigger) -> None:
    """Keep a schedule's Temporal action in step with its targets.

    Called after a binding write is flushed and before it commits, under the
    workspace's trigger config lock. A schedule whose only target is its own
    workflow starts it directly, as it always has; any other set of targets
    (online or not) needs the starter workflow, which reads them when the
    schedule fires.

    - Switching to the starter happens now. The starter reads the database,
      so it is right for any set of targets even if the commit then fails.
      If the switch fails, the change is refused.
    - Switching back happens after the commit (``_switch_back_after_commit``).
      Done before, a failed commit would leave the other targets saved but
      never started.

    Raises:
        TriggerError: ``not_found`` without a schedule row; ``conflict`` if
            Temporal refused the switch to the starter.
    """
    schedule = await ctx.session.scalar(
        select(Schedule).where(
            Schedule.workspace_id == ctx.workspace_id,
            Schedule.trigger_id == trigger.id,
        )
    )
    if schedule is None:
        raise not_found("Trigger settings")
    if await _own_workflow_only(ctx.session, ctx.workspace_id, schedule):
        AfterCommitQueue.of(ctx.session).add(
            _switch_back_after_commit(ctx.workspace_id, trigger.id)
        )
        return
    # The starter's runs are linked to the schedule by TracecatTriggerId
    # alone; without it they would be missing from its runs.
    if not await trigger_id_registered(await get_temporal_client()):
        raise TriggerError(
            TriggerErrorCode.CONFLICT,
            "This Temporal namespace can't link runs to triggers yet, so the"
            " schedule can't start other targets. Try again later.",
        )
    try:
        await _switch_to_starter(schedule.id)
    except Exception as e:
        logger.warning(
            "Couldn't switch the schedule to start several targets",
            schedule_id=str(schedule.id),
            error_type=type(e).__name__,
        )
        raise TriggerError(
            TriggerErrorCode.CONFLICT,
            "The schedule couldn't be switched to start several targets."
            " Nothing was changed; try again.",
        ) from e
    _switch_back_on_rollback(ctx.session, ctx.workspace_id, trigger.id)


def _switch_back_on_rollback(
    session: AsyncSession, workspace_id: uuid.UUID, trigger_id: uuid.UUID
) -> None:
    """If this transaction rolls back, put the schedule's action back in step.

    The action was switched to the starter before the commit. If the commit
    then fails, the targets the switch was for were never saved, so the
    switch back runs: it reads the bindings again under the config lock and
    switches only if the schedule's own workflow is its only target. Fires
    once, for whichever of commit or rollback ends the transaction first.
    """
    loop = asyncio.get_running_loop()
    done = False

    def _on_commit(_: Session) -> None:
        nonlocal done
        done = True

    def _on_rollback(_: Session, previous_transaction: SessionTransaction) -> None:
        nonlocal done
        # Only the outermost transaction: a savepoint rollback keeps the rest.
        if done or previous_transaction.parent is not None:
            return
        done = True
        task = loop.create_task(_switch_back_after_commit(workspace_id, trigger_id)())
        _ROLLBACK_SWITCHES.add(task)
        task.add_done_callback(_ROLLBACK_SWITCHES.discard)

    event.listen(session.sync_session, "after_commit", _on_commit, once=True)
    event.listen(session.sync_session, "after_soft_rollback", _on_rollback)


async def _switch_to_starter(schedule_id: uuid.UUID) -> None:
    """Switch the action, waiting up to about 2 s for a schedule being created.

    A new schedule's Temporal schedule is created after its commit, so a
    target added right after the schedule was created can arrive first.
    """
    for attempt in range(_SWITCH_NOT_FOUND_ATTEMPTS):
        try:
            await bridge.use_starter_action(schedule_id)
            return
        except RPCError as e:
            if (
                e.status != RPCStatusCode.NOT_FOUND
                or attempt == _SWITCH_NOT_FOUND_ATTEMPTS - 1
            ):
                raise
        await asyncio.sleep(_SWITCH_NOT_FOUND_DELAY_SECONDS)


async def _own_workflow_only(
    session: AsyncSession, workspace_id: uuid.UUID, schedule: Schedule
) -> bool:
    """Whether the schedule's only binding is its own workflow's."""
    rows = await session.execute(
        select(TriggerBinding.target_type, TriggerBinding.workflow_id).where(
            TriggerBinding.workspace_id == workspace_id,
            TriggerBinding.trigger_id == schedule.trigger_id,
        )
    )
    bindings = rows.tuples().all()
    return schedule.workflow_id is not None and bindings == [
        (TriggerTargetType.WORKFLOW.value, schedule.workflow_id)
    ]


def _switch_back_after_commit(
    workspace_id: uuid.UUID, trigger_id: uuid.UUID
) -> Callable[[], Coroutine[Any, Any, None]]:
    """A callback that points the schedule's action back at its own workflow.

    It takes the trigger config lock and reads the bindings again first: a
    target added since this change committed has already switched the action
    to the starter, and must keep it. A failure is logged; the starter is
    right for any set of targets, so the schedule keeps working.
    """

    async def _switch_back() -> None:
        try:
            async with get_async_session_bypass_rls_context_manager() as session:
                await lock_trigger_config(session, workspace_id)
                # Locked, so a settings update can't commit between this read
                # and the switch and leave the action with a stale timeout.
                schedule = await session.scalar(
                    select(Schedule)
                    .where(
                        Schedule.workspace_id == workspace_id,
                        Schedule.trigger_id == trigger_id,
                    )
                    .with_for_update()
                )
                if (
                    schedule is None
                    or schedule.workflow_id is None
                    or not await _own_workflow_only(session, workspace_id, schedule)
                ):
                    return
                await bridge.use_workflow_action(
                    schedule.id,
                    WorkflowUUID.new(schedule.workflow_id),
                    timeout=schedule.timeout,
                )
                # Ends the transaction, and with it the lock.
                await session.commit()
        except Exception as e:
            logger.error(
                "Couldn't switch the schedule back to its own workflow; the"
                " starter keeps running it",
                trigger_id=str(trigger_id),
                error_type=type(e).__name__,
            )

    return _switch_back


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
