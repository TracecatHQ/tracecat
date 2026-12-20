"""Durable orchestration of case export and import jobs."""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from tracecat_ee.cases.transfer.types import TransferRef

_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=5,
)
_FINISH_RETRY = RetryPolicy(maximum_interval=timedelta(minutes=1))


@workflow.defn
class CaseTransferWorkflow:
    """Run one export, import, or import undo, then expire an export's bundle.

    The activity does the work and is safe to retry: an export rebuilds its
    bundle, and an import skips rows it already wrote. A failure that survives
    the retries is recorded on the job instead of being lost with the run.
    """

    @workflow.run
    async def run(self, ref: TransferRef) -> None:
        try:
            retention_seconds = await workflow.execute_activity(
                "case_transfer_run",
                ref,
                start_to_close_timeout=timedelta(hours=6),
                schedule_to_close_timeout=timedelta(hours=24),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=_RETRY,
                result_type=int,
            )
        except ActivityError as exc:
            message = None
            if (
                isinstance(exc.cause, ApplicationError)
                and exc.cause.type == "CaseTransferValidationError"
            ):
                message = exc.cause.message
            await workflow.execute_activity(
                "case_transfer_fail",
                args=[ref, message],
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=_FINISH_RETRY,
            )
            return
        if retention_seconds <= 0:
            return
        # A durable timer: the bundle is deleted on time even across restarts.
        await workflow.sleep(timedelta(seconds=retention_seconds))
        await workflow.execute_activity(
            "case_transfer_expire",
            ref,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=_FINISH_RETRY,
        )
