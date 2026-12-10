"""Persist case response dispatches and reconcile their authoritative outcomes."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import (
    Client,
    WorkflowExecutionDescription,
    WorkflowExecutionStatus,
)
from temporalio.service import RPCError, RPCStatusCode

from tracecat.auth.types import Role
from tracecat.cases.enums import ResponseActivityOutcome
from tracecat.cases.event_schemas import ResponseActivityVariant, ResponseRunEvent
from tracecat.cases.events import enqueue_case_event_duration_sync
from tracecat.change_sets.service import ChangeSetService
from tracecat.contexts import ctx_run
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.models import CaseEvent, CaseResponseExecution, CaseTask
from tracecat.identifiers import WorkspaceID
from tracecat.identifiers.workflow import (
    WorkflowExecutionID,
    WorkflowID,
    generate_exec_id,
)
from tracecat.logger import logger
from tracecat.workflow.executions.correlation import CASE_TASK_CORRELATION_KIND
from tracecat.workflow.executions.enums import TemporalSearchAttr

_INTERVAL = timedelta(seconds=30)
_START_GRACE = timedelta(minutes=10)
_RESPONSE_ACTIVITY_ADAPTER: TypeAdapter[ResponseActivityVariant] = TypeAdapter(
    ResponseActivityVariant
)
_OUTCOMES = {
    WorkflowExecutionStatus.COMPLETED: ResponseActivityOutcome.SUCCEEDED,
    WorkflowExecutionStatus.FAILED: ResponseActivityOutcome.FAILED,
    WorkflowExecutionStatus.CANCELED: ResponseActivityOutcome.CANCELED,
    WorkflowExecutionStatus.TERMINATED: ResponseActivityOutcome.TERMINATED,
    WorkflowExecutionStatus.TIMED_OUT: ResponseActivityOutcome.TIMED_OUT,
}


async def record_response_dispatch(
    session: AsyncSession,
    role: Role,
    case_id: uuid.UUID,
    event: ResponseActivityVariant,
    *,
    origin: CaseEvent | None = None,
    start_failed_at: datetime | None = None,
) -> None:
    """Add an append-only dispatch event and durable cursor in one transaction."""
    workspace_id = role.workspace_id
    if workspace_id is None:
        raise ValueError("Response activity requires a workspace")
    event_id = uuid.uuid4()
    inserted = await session.scalar(
        insert(CaseResponseExecution)
        .values(
            workspace_id=workspace_id,
            execution_id=event.execution_id,
            case_id=case_id,
            event_id=event_id,
            next_check_at=datetime.now(UTC) if start_failed_at is None else None,
        )
        .on_conflict_do_nothing(index_elements=["workspace_id", "execution_id"])
        .returning(CaseResponseExecution.surrogate_id)
    )
    if inserted is None:
        return
    if origin is not None:
        change_set_id, user_id = origin.change_set_id, origin.user_id
    else:
        change_set = await ChangeSetService(session, role=role).current()
        change_set_id, user_id = change_set.id, role.user_id
    if (run := ctx_run.get()) is not None:
        event = event.model_copy(update={"wf_exec_id": run.wf_exec_id})
    dispatch = CaseEvent(
        id=event_id,
        workspace_id=workspace_id,
        case_id=case_id,
        type=event.type,
        data=event.model_dump(mode="json", exclude={"type"}),
        change_set_id=change_set_id,
        user_id=user_id,
    )
    if start_failed_at is not None:
        dispatch.created_at = start_failed_at
    session.add(dispatch)
    if start_failed_at is not None:
        _append_response_outcome(
            session,
            dispatch,
            outcome=ResponseActivityOutcome.FAILED,
            observed_at=start_failed_at,
            finished_at=start_failed_at,
        )
    enqueue_case_event_duration_sync(session, workspace_id, case_id, event.type.value)


async def prepare_case_response_run(
    session: AsyncSession,
    role: Role,
    wf_id: WorkflowID,
    case_id: uuid.UUID,
    response_action_id: uuid.UUID,
) -> WorkflowExecutionID:
    """Persist the case association before handing the run to Temporal."""
    execution_id = generate_exec_id(wf_id)
    await record_response_dispatch(
        session,
        role,
        case_id,
        ResponseRunEvent(
            response_action_id=response_action_id, execution_id=execution_id
        ),
    )
    await session.commit()
    return execution_id


async def case_of_response_run(
    session: AsyncSession,
    workspace_id: WorkspaceID,
    execution_id: str,
    correlation_id: str | None,
) -> uuid.UUID | None:
    """Resolve a source case from a recorded dispatch or a verified legacy task."""
    case_id = await session.scalar(
        select(CaseResponseExecution.case_id).where(
            CaseResponseExecution.workspace_id == workspace_id,
            CaseResponseExecution.execution_id == execution_id,
        )
    )
    if case_id is not None or correlation_id is None:
        return case_id
    kind, _, ref = correlation_id.partition(":")
    if kind != CASE_TASK_CORRELATION_KIND:
        return None
    try:
        task_id = uuid.UUID(ref)
    except ValueError:
        return None
    return await session.scalar(
        select(CaseTask.case_id).where(
            CaseTask.workspace_id == workspace_id, CaseTask.id == task_id
        )
    )


def _append_response_outcome(
    session: AsyncSession,
    dispatch: CaseEvent,
    *,
    outcome: ResponseActivityOutcome,
    observed_at: datetime,
    run_id: str | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> None:
    event = _RESPONSE_ACTIVITY_ADAPTER.validate_python(
        {**dispatch.data, "type": dispatch.type}
    )
    updated = event.model_copy(
        update={
            "run_id": run_id,
            "outcome": outcome,
            "started_at": started_at,
            "finished_at": finished_at,
        }
    )
    session.add(
        CaseEvent(
            workspace_id=dispatch.workspace_id,
            case_id=dispatch.case_id,
            type=dispatch.type,
            data={
                **dispatch.data,
                **updated.model_dump(mode="json", include={"run_id", "outcome"}),
                "started_at": updated.started_at.isoformat()
                if updated.started_at is not None
                else None,
                "finished_at": updated.finished_at.isoformat()
                if updated.finished_at is not None
                else None,
            },
            user_id=dispatch.user_id,
            change_set_id=dispatch.change_set_id,
            created_at=max(dispatch.created_at, finished_at or observed_at),
        )
    )


async def _reconcile(
    client: Client,
    cursor: CaseResponseExecution,
) -> None:
    async def describe(
        run_id: str | None = None,
    ) -> WorkflowExecutionDescription | None:
        try:
            execution = await client.get_workflow_handle(
                cursor.execution_id, run_id=run_id
            ).describe(rpc_timeout=timedelta(seconds=5))
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return None
            raise
        if execution.typed_search_attributes.get(
            TemporalSearchAttr.WORKSPACE_ID.key
        ) == str(cursor.workspace_id):
            return execution
        return None

    execution = await describe()
    now = datetime.now(UTC)
    started_at = cursor.started_at
    finished_at = None
    run_id = None
    outcome = None
    if execution is not None:
        run_id = execution.run_id
        if started_at is None:
            started_at = execution.start_time
            first_run_id = (
                execution.raw_description.workflow_execution_info.first_run_id
            )
            if first_run_id and first_run_id != run_id:
                first_run = await describe(first_run_id)
                if first_run is not None:
                    started_at = first_run.start_time
        outcome = _OUTCOMES.get(execution.status)
        finished_at = execution.close_time
    elif started_at is None and now - cursor.created_at >= _START_GRACE:
        outcome = ResponseActivityOutcome.START_UNCONFIRMED

    async with get_async_session_bypass_rls_context_manager() as session:
        locked = await session.get(
            CaseResponseExecution, cursor.surrogate_id, with_for_update=True
        )
        if locked is None or locked.next_check_at != cursor.next_check_at:
            return
        locked.started_at = started_at
        locked.next_check_at = now + _INTERVAL
        if outcome is not None:
            event = (
                await session.scalars(
                    select(CaseEvent).where(
                        CaseEvent.workspace_id == locked.workspace_id,
                        CaseEvent.id == locked.event_id,
                    )
                )
            ).one()
            _append_response_outcome(
                session,
                event,
                outcome=outcome,
                observed_at=now,
                run_id=run_id,
                started_at=started_at,
                finished_at=finished_at,
            )
            enqueue_case_event_duration_sync(
                session, event.workspace_id, event.case_id, event.type.value
            )
            locked.next_check_at = None
        await session.commit()


async def _poll(client: Client) -> None:
    while True:
        try:
            async with get_async_session_bypass_rls_context_manager() as session:
                now = datetime.now(UTC)
                cursors = (
                    await session.scalars(
                        select(CaseResponseExecution)
                        .where(CaseResponseExecution.next_check_at <= now)
                        .order_by(
                            CaseResponseExecution.next_check_at,
                            CaseResponseExecution.surrogate_id,
                        )
                        .limit(20)
                        .with_for_update(skip_locked=True)
                    )
                ).all()
                for cursor in cursors:
                    cursor.next_check_at = now + _INTERVAL
                await session.commit()
                for cursor in cursors:
                    session.expunge(cursor)
            results = await asyncio.gather(
                *(_reconcile(client, cursor) for cursor in cursors),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    logger.warning(
                        "Response activity reconciliation failed",
                        error_type=type(result).__name__,
                    )
        except Exception as exc:
            logger.warning(
                "Could not poll response activities", error_type=type(exc).__name__
            )
        await asyncio.sleep(5)


@asynccontextmanager
async def response_activity_lifespan(client: Client) -> AsyncIterator[None]:
    """Reconcile due response executions while the background worker runs."""
    task = asyncio.create_task(_poll(client))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
