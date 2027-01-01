"""Durable orchestration of a case's triage run.

One workflow per case. Triggers that arrive while it runs are coalesced into
a single extra pass instead of a second concurrent run. Each pass runs the
agent turn as a child workflow, which is where the organization's agent
concurrency limit applies.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

from temporalio import workflow
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from tracecat.concurrency import drain_future_through_cancellation
    from tracecat.dsl.common import RETRY_POLICIES
    from tracecat.logger import logger
    from tracecat.runtime.errors import (
        RuntimeErrorOwner,
        select_error_classification,
    )
    from tracecat.temporal.errors import extract_error_classifications
    from tracecat.triage.agent.activities import (
        complete_triage_pass_activity,
        fail_triage_pass_activity,
        prepare_triage_pass_activity,
    )
    from tracecat.triage.agent.schemas import (
        CASE_TRIAGE_WORKFLOW,
        REQUEST_TRIAGE_PASS_SIGNAL,
        CaseTriageWorkflowInput,
        CaseTriageWorkflowResult,
        CompleteTriagePassInput,
        FailTriagePassInput,
        FinishTriagePassResult,
        PrepareTriagePassInput,
    )

MAX_PASSES_PER_EXECUTION = 10
"""Passes before the workflow continues as new, to bound its history."""


def _failure_message(error: BaseException) -> str:
    """Show a user-owned failure's message instead of Temporal's wrapper text."""
    if classifications := extract_error_classifications(
        error, include_implicit_context=False
    ):
        classification = select_error_classification(classifications)
        if classification.owner is RuntimeErrorOwner.USER:
            return classification.message
    cause = error.__cause__
    return str(cause) if cause is not None and str(cause) else str(error)


@workflow.defn(name=CASE_TRIAGE_WORKFLOW)
class CaseTriageWorkflow:
    """Run the triage agent on a case, once per coalesced batch of triggers."""

    def __init__(self) -> None:
        # Starting the workflow is itself a request for one pass.
        self._pass_requested = True
        # Whether the current pass got as far as claiming the triage row.
        self._prepared = False

    @workflow.signal(name=REQUEST_TRIAGE_PASS_SIGNAL)
    def request_pass(self) -> None:
        """Ask for another pass; requests made during a pass merge into one."""
        self._pass_requested = True

    @workflow.run
    async def run(self, input: CaseTriageWorkflowInput) -> CaseTriageWorkflowResult:
        passes = 0
        failed = 0
        while self._pass_requested:
            if passes >= MAX_PASSES_PER_EXECUTION:
                workflow.continue_as_new(input)
            self._pass_requested = False
            passes += 1
            if not await self._run_pass(input):
                failed += 1
        return CaseTriageWorkflowResult(passes=passes, failed_passes=failed)

    async def _run_pass(self, input: CaseTriageWorkflowInput) -> bool:
        """Run one pass. Returns whether it completed."""
        session_id = workflow.uuid4()
        self._prepared = False
        try:
            finished = await self._run_turn(input, session_id, problems=None)
            if finished is None:
                return True
            if finished.problems:
                # One correction turn; a second invalid answer fails the pass.
                finished = await self._run_turn(
                    input, session_id, problems=finished.problems
                )
                if finished is None:
                    return True
            return finished.error is None
        except (Exception, asyncio.CancelledError) as exc:
            cancelled = is_cancelled_exception(exc)
            message = "Triage run was cancelled" if cancelled else _failure_message(exc)
            await self._record_failure(
                input, session_id, message, prepared=self._prepared
            )
            if cancelled:
                raise
            # The failure is on the case; a later trigger starts a fresh pass.
            return False

    async def _run_turn(
        self,
        input: CaseTriageWorkflowInput,
        session_id: uuid.UUID,
        *,
        problems: list[str] | None,
    ) -> FinishTriagePassResult | None:
        """Run one agent turn of the pass and check its final answer.

        Args:
            problems: None for the pass's first turn; for the correction
                turn, why the first answer was rejected.

        Returns:
            None when there is nothing to run: the case or its triage is gone.
        """
        preparation = await workflow.execute_activity(
            prepare_triage_pass_activity,
            PrepareTriagePassInput(
                role=input.role,
                case_id=input.case_id,
                session_id=session_id,
                problems=problems,
            ),
            start_to_close_timeout=timedelta(seconds=120),
            retry_policy=RETRY_POLICIES["activity:fail_slow"],
        )
        if (turn := preparation.turn) is None:
            return None
        self._prepared = True
        # Started by type name: the selected backend's workflow and
        # output types are never imported here.
        output = await workflow.execute_child_workflow(
            turn.workflow_type,
            turn.args,
            id=turn.workflow_id,
            task_queue=turn.task_queue,
            retry_policy=turn.retry_policy,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            priority=turn.priority,
        )
        return await workflow.execute_activity(
            complete_triage_pass_activity,
            CompleteTriagePassInput(
                role=input.role,
                case_id=input.case_id,
                session_id=session_id,
                backend_id=turn.backend_id,
                output=output,
                correctable=problems is None,
            ),
            start_to_close_timeout=timedelta(seconds=120),
            retry_policy=RETRY_POLICIES["activity:fail_slow"],
        )

    async def _record_failure(
        self,
        input: CaseTriageWorkflowInput,
        session_id: uuid.UUID,
        error: str,
        *,
        prepared: bool,
    ) -> None:
        """Persist the failure, also when the workflow is being cancelled."""
        handle = workflow.start_activity(
            fail_triage_pass_activity,
            FailTriagePassInput(
                role=input.role,
                case_id=input.case_id,
                session_id=session_id,
                error=error,
                prepared=prepared,
            ),
            start_to_close_timeout=timedelta(seconds=120),
            retry_policy=RETRY_POLICIES["activity:fail_slow"],
        )
        cleanup_error = await drain_future_through_cancellation(handle)
        if cleanup_error is not None:
            logger.error(
                "Failed to persist case triage failure",
                case_id=str(input.case_id),
                error=repr(cleanup_error),
            )
