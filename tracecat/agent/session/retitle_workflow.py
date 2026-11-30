"""Durable background workflow for regenerating broken chat session titles."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, Field
from temporalio import activity, workflow
from temporalio.common import (
    RetryPolicy,
    WorkflowIDConflictPolicy,
    WorkflowIDReusePolicy,
)
from temporalio.exceptions import ActivityError, WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

with workflow.unsafe.imports_passed_through():
    from temporalio.client import WorkflowExecutionStatus

    from tracecat import config
    from tracecat.agent.session.service import AgentSessionService
    from tracecat.auth.types import Role
    from tracecat.dsl.client import get_temporal_client
    from tracecat.logger import logger

RETITLE_MAX_SESSIONS_PER_RUN = 500
RETITLE_CONCURRENCY = 4
_RPC_TIMEOUT = timedelta(seconds=5)


def retitle_workflow_id(workspace_id: uuid.UUID) -> str:
    """Deterministic Temporal workflow ID for a workspace's retitle job."""
    return f"agent-session-retitle/{workspace_id}"


class BrokenSessionCandidate(BaseModel):
    """A session eligible for title regeneration."""

    session_id: uuid.UUID
    expected_title: str


class RetitleBrokenSessionsInput(BaseModel):
    """Input for RetitleBrokenSessionsWorkflow."""

    role: Role
    limit: int = Field(default=RETITLE_MAX_SESSIONS_PER_RUN)


class RetitleSingleSessionInput(BaseModel):
    """Input for retitle_single_session_activity."""

    role: Role
    session_id: uuid.UUID
    expected_title: str


class RetitleSingleSessionResult(BaseModel):
    """Outcome of regenerating a single session's title."""

    outcome: Literal["renamed", "skipped", "failed"]


class RetitleBrokenSessionsProgress(BaseModel):
    """Live or terminal progress snapshot for a workspace retitle job."""

    id: str | None = Field(default=None)
    status: Literal["idle", "running", "completed", "failed"] = Field(default="running")
    total: int = Field(default=0)
    processed: int = Field(default=0)
    renamed: int = Field(default=0)
    skipped: int = Field(default=0)
    failed: int = Field(default=0)


@activity.defn
async def list_broken_title_sessions_activity(
    input: RetitleBrokenSessionsInput,
) -> list[BrokenSessionCandidate]:
    """Discover user-visible sessions in the workspace with broken titles."""
    async with AgentSessionService.with_session(role=input.role) as svc:
        rows = await svc.list_broken_title_sessions(limit=input.limit)
    return [
        BrokenSessionCandidate(session_id=session_id, expected_title=title)
        for session_id, title in rows
    ]


@activity.defn
async def retitle_single_session_activity(
    input: RetitleSingleSessionInput,
) -> RetitleSingleSessionResult:
    """Regenerate a single broken session title with compare-and-set safety."""
    async with AgentSessionService.with_session(role=input.role) as svc:
        outcome = await svc.retitle_broken_session(
            input.session_id,
            expected_title=input.expected_title,
        )
    return RetitleSingleSessionResult(outcome=outcome)


@workflow.defn
class RetitleBrokenSessionsWorkflow:
    """Regenerate titles for all broken-name sessions in a workspace."""

    def __init__(self) -> None:
        self._progress = RetitleBrokenSessionsProgress(status="running")

    @workflow.query
    def get_progress(self) -> RetitleBrokenSessionsProgress:
        """Return the current progress counters."""
        return self._progress

    @workflow.run
    async def run(
        self, input: RetitleBrokenSessionsInput
    ) -> RetitleBrokenSessionsProgress:
        """Discover broken-title sessions and regenerate them with bounded concurrency."""
        candidates = await workflow.execute_activity(
            list_broken_title_sessions_activity,
            input,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        self._progress.total = len(candidates)
        if not candidates:
            self._progress.status = "completed"
            return self._progress

        semaphore = asyncio.Semaphore(RETITLE_CONCURRENCY)

        async def _retitle_one(candidate: BrokenSessionCandidate) -> None:
            async with semaphore:
                try:
                    result = await workflow.execute_activity(
                        retitle_single_session_activity,
                        RetitleSingleSessionInput(
                            role=input.role,
                            session_id=candidate.session_id,
                            expected_title=candidate.expected_title,
                        ),
                        start_to_close_timeout=timedelta(seconds=30),
                        retry_policy=RetryPolicy(maximum_attempts=2),
                    )
                except ActivityError:
                    self._progress.processed += 1
                    self._progress.failed += 1
                    return

                self._progress.processed += 1
                if result.outcome == "renamed":
                    self._progress.renamed += 1
                elif result.outcome == "skipped":
                    self._progress.skipped += 1
                else:
                    self._progress.failed += 1

        await asyncio.gather(*(_retitle_one(candidate) for candidate in candidates))
        self._progress.status = "completed"
        return self._progress


async def get_retitle_job_status(
    workspace_id: uuid.UUID,
    *,
    job_id: str | None = None,
) -> RetitleBrokenSessionsProgress | None:
    """Read live or terminal status for the current or specified workspace retitle job.

    When ``job_id`` is omitted, returns ``status="idle"`` if no job has run yet.
    When ``job_id`` is provided and no matching run exists, returns ``None``.
    """
    client = await get_temporal_client()
    handle = client.get_workflow_handle(
        retitle_workflow_id(workspace_id),
        run_id=job_id,
    )
    try:
        desc = await handle.describe(rpc_timeout=_RPC_TIMEOUT)
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            if job_id is not None:
                return None
            return RetitleBrokenSessionsProgress(status="idle")
        raise

    resolved_id = desc.run_id or job_id

    if desc.status == WorkflowExecutionStatus.RUNNING:
        progress = await handle.query(
            RetitleBrokenSessionsWorkflow.get_progress,
            rpc_timeout=_RPC_TIMEOUT,
        )
        return progress.model_copy(update={"id": resolved_id})

    if desc.status == WorkflowExecutionStatus.COMPLETED:
        result = await handle.result(rpc_timeout=_RPC_TIMEOUT)
        progress = (
            result
            if isinstance(result, RetitleBrokenSessionsProgress)
            else RetitleBrokenSessionsProgress.model_validate(result)
        )
        return progress.model_copy(update={"id": resolved_id})

    try:
        progress = await handle.query(
            RetitleBrokenSessionsWorkflow.get_progress,
            rpc_timeout=_RPC_TIMEOUT,
        )
        return progress.model_copy(update={"id": resolved_id, "status": "failed"})
    except RPCError:
        return RetitleBrokenSessionsProgress(id=resolved_id, status="failed")


async def start_retitle_job(
    role: Role,
) -> RetitleBrokenSessionsProgress:
    """Start (or attach to an already-running) workspace retitle background job."""
    if role.workspace_id is None:
        raise ValueError("Role must be bound to a workspace")
    client = await get_temporal_client()
    wf_id = retitle_workflow_id(role.workspace_id)
    try:
        await client.start_workflow(
            RetitleBrokenSessionsWorkflow.run,
            RetitleBrokenSessionsInput(role=role),
            id=wf_id,
            task_queue=config.TRACECAT__AGENT_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            execution_timeout=timedelta(minutes=30),
            rpc_timeout=_RPC_TIMEOUT,
        )
    except WorkflowAlreadyStartedError:
        logger.info(
            "Retitle broken sessions workflow already running",
            workspace_id=str(role.workspace_id),
            workflow_id=wf_id,
        )
    progress = await get_retitle_job_status(role.workspace_id)
    if progress is None:
        return RetitleBrokenSessionsProgress(status="running")
    return progress
