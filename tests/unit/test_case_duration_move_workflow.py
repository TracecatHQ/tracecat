"""The case duration move runs to completion in the background sandbox."""

import asyncio
import uuid
from typing import Any

import pytest
from temporalio import activity
from temporalio.api.failure.v1 import Failure
from temporalio.client import Client, WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)

from tracecat.background.sandbox import new_sandbox_runner
from tracecat.cases.change_line_backfill.types import CaseEventChangeBackfillReport
from tracecat.cases.durations.move_workflow import CaseDurationMoveWorkflow
from tracecat.cases.durations.types import CaseDurationMoveReport
from tracecat.cases.enums import CaseEventType
from tracecat.dsl._converter import get_data_converter

pytestmark = [pytest.mark.anyio, pytest.mark.temporal]

# Matches tests/unit/test_sync_lifecycle_workflow.py: a version of the test
# server known to shut down cleanly.
TEST_SERVER_VERSION = "v1.40.0"

UNPARSED = CaseEventType.PRIORITY_CHANGED


class MoveActivities:
    """Stand-ins for the move's activities, registered under their names."""

    def __init__(self) -> None:
        self.backfills = 0
        self.moved_with: list[list[CaseEventType]] = []

    @activity.defn(name="case_duration_move_done_activity")
    async def done(self) -> bool:
        return False

    @activity.defn(name="case_event_change_backfill_activity")
    async def backfill(self) -> CaseEventChangeBackfillReport:
        self.backfills += 1
        return CaseEventChangeBackfillReport(
            last_surrogate_id=10,
            batches_processed=1,
            events_scanned=10,
            events_backfilled=9,
            lines_written=9,
            parse_failure_types={UNPARSED: 1},
        )

    @activity.defn(name="move_case_duration_definitions_activity")
    async def move(self, unparsed: list[CaseEventType]) -> CaseDurationMoveReport:
        self.moved_with.append(unparsed)
        return CaseDurationMoveReport(
            definitions_seen=2, definitions_moved=2, definitions_failed=0
        )


def worker(
    client: Client,
    queue: str,
    activities: MoveActivities,
    runner: SandboxedWorkflowRunner,
) -> Worker:
    return Worker(
        client,
        task_queue=queue,
        workflows=[CaseDurationMoveWorkflow],
        workflow_runner=runner,
        # Decode from recorded history, as a restarted worker does.
        max_cached_workflows=0,
        activities=[activities.done, activities.backfill, activities.move],
    )


def _failure_chain(failure: Failure) -> str:
    messages: list[str] = []
    current: Failure | None = failure
    while current is not None:
        if current.message:
            messages.append(current.message)
        current = current.cause if current.HasField("cause") else None
    return " -> ".join(messages)


async def failed_workflow_tasks(handle: WorkflowHandle[Any, Any]) -> list[str]:
    history = await handle.fetch_history()
    return [
        _failure_chain(event.workflow_task_failed_event_attributes.failure)
        for event in history.events
        if event.HasField("workflow_task_failed_event_attributes")
    ]


async def _await_result(
    handle: WorkflowHandle[Any, CaseDurationMoveReport],
    *,
    timeout_seconds: float = 30,
) -> CaseDurationMoveReport:
    try:
        async with asyncio.timeout(timeout_seconds):
            return await handle.result()
    except TimeoutError as exc:
        failures = await failed_workflow_tasks(handle)
        raise AssertionError(
            f"CaseDurationMoveWorkflow did not finish within {timeout_seconds:g}s; "
            f"workflow task failures: {failures}"
        ) from exc


def assert_moved(report: CaseDurationMoveReport, activities: MoveActivities) -> None:
    assert report == CaseDurationMoveReport(
        definitions_seen=2, definitions_moved=2, definitions_failed=0
    )
    # The move gets the event types the backfill reported it couldn't parse.
    assert activities.moved_with == [[UNPARSED]]


async def test_move_decodes_the_backfill_report_in_the_background_sandbox() -> None:
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=get_data_converter(),
        test_server_download_version=TEST_SERVER_VERSION,
    ) as env:
        activities = MoveActivities()
        queue = f"duration-move-test-{uuid.uuid4()}"
        # The runner the background worker uses: the workflow must decode its
        # activities' results under these restrictions.
        async with worker(env.client, queue, activities, new_sandbox_runner()):
            handle = await env.client.start_workflow(
                CaseDurationMoveWorkflow.run,
                id=str(uuid.uuid4()),
                task_queue=queue,
            )
            # A workflow task that can't decode fails and retries forever.
            report = await _await_result(handle)
            assert await failed_workflow_tasks(handle) == []

    assert_moved(report, activities)
    # One backfill before the rollback window and one after it.
    assert activities.backfills == 2


async def test_run_stuck_on_a_worker_without_the_passthrough_resumes() -> None:
    """A run that kept failing its workflow task on a worker whose sandbox
    reimported Tracecat modules finishes once a fixed worker polls it."""
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=get_data_converter(),
        test_server_download_version=TEST_SERVER_VERSION,
    ) as env:
        activities = MoveActivities()
        queue = f"duration-move-test-{uuid.uuid4()}"
        handle = await env.client.start_workflow(
            CaseDurationMoveWorkflow.run,
            id=str(uuid.uuid4()),
            task_queue=queue,
        )
        # The background sandbox before Tracecat modules passed through.
        reimporting = SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                "beartype"
            )
        )
        async with worker(env.client, queue, activities, reimporting):
            async with asyncio.timeout(30):
                while not (failures := await failed_workflow_tasks(handle)):
                    await asyncio.sleep(0.1)
        assert "CaseEventChangeBackfillReport" in failures[0]
        assert activities.moved_with == []

        async with worker(env.client, queue, activities, new_sandbox_runner()):
            report = await _await_result(handle)

    assert_moved(report, activities)
    # First backfill was replayed from history; only the post-window backfill ran again.
    assert activities.backfills == 2
