"""Case duration move and background sandbox decoding/determinism tests."""

import ast
import asyncio
import dataclasses
import inspect
import sys
import textwrap
import typing
import uuid
from dataclasses import dataclass
from typing import Any, TypeAliasType

import pytest
from pydantic import BaseModel
from temporalio import activity, workflow
from temporalio.api.failure.v1 import Failure
from temporalio.client import Client, WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from temporalio.worker._workflow_instance import (
    WorkflowInstance,
    WorkflowInstanceDetails,
)
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner
from temporalio.worker.workflow_sandbox._importer import Importer
from temporalio.worker.workflow_sandbox._restrictions import RestrictionContext
from temporalio.worker.workflow_sandbox._runner import _Instance

from tracecat.background import worker as background_worker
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
BACKFILL_TYPES_MODULE = "tracecat.cases.change_line_backfill.types"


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


@dataclass(frozen=True)
class _WithoutTypesModuleRunner(SandboxedWorkflowRunner):
    """Simulate a pre-fix worker whose sandbox never imported the report's module."""

    missing_module: str = BACKFILL_TYPES_MODULE

    def create_instance(self, det: WorkflowInstanceDetails) -> WorkflowInstance:
        instance = super().create_instance(det)
        assert isinstance(instance, _Instance)
        instance.importer.new_modules.pop(self.missing_module, None)
        return instance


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
        async with worker(env.client, queue, activities, new_sandbox_runner()):
            handle = await env.client.start_workflow(
                CaseDurationMoveWorkflow.run,
                id=str(uuid.uuid4()),
                task_queue=queue,
            )
            report = await _await_result(handle)
            assert await failed_workflow_tasks(handle) == []

    assert_moved(report, activities)
    # One backfill before the rollback window and one after it.
    assert activities.backfills == 2


async def test_run_stuck_on_pre_fix_worker_resumes() -> None:
    """A run that kept failing workflow tasks on a pre-fix worker finishes on a fixed one."""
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
        pre_fix = _WithoutTypesModuleRunner(
            restrictions=new_sandbox_runner().restrictions
        )
        async with worker(env.client, queue, activities, pre_fix):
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


def _decoded_types_for_workflow(
    cls: type[Any], activities_by_name: dict[str, Any]
) -> list[Any]:
    """Collect run/signal/update/query and activity-result types a workflow decodes."""
    defn = workflow._Definition.must_from_class(cls)
    hints: list[Any] = [*(defn.arg_types or ()), defn.ret_type]
    for handler in (
        *defn.signals.values(),
        *defn.updates.values(),
        *defn.queries.values(),
    ):
        hints.extend(handler.arg_types or ())
        if (ret := getattr(handler, "ret_type", None)) is not None:
            hints.append(ret)

    mod_globals = vars(sys.modules[cls.__module__])
    for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(cls)))):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in activities_by_name
        ):
            hints.append(activities_by_name[node.value].ret_type)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute_activity", "start_activity"}
        ):
            for kw in node.keywords:
                if kw.arg == "result_type" and isinstance(kw.value, ast.Name):
                    hints.append(mod_globals.get(kw.value.id))
            if node.args and isinstance(node.args[0], ast.Name):
                target = mod_globals.get(node.args[0].id)
                if callable(target) and (
                    act := activity._Definition.from_callable(target)
                ):
                    hints.append(act.ret_type)
    return [h for h in hints if h is not None]


def _resolve_hints_in_sandbox(hint: Any, visited: set[Any]) -> None:
    """Resolve dataclass annotations inside the sandbox, matching value_to_type."""
    if hint is None or hint is type(None):
        return
    try:
        if hint in visited:
            return
        visited.add(hint)
    except TypeError:
        pass
    if isinstance(hint, TypeAliasType):
        _resolve_hints_in_sandbox(hint.__value__, visited)
    elif dataclasses.is_dataclass(hint) and isinstance(hint, type):
        for field_hint in typing.get_type_hints(hint).values():
            _resolve_hints_in_sandbox(field_hint, visited)
    elif isinstance(hint, type) and issubclass(hint, BaseModel):
        for field_info in hint.model_fields.values():
            _resolve_hints_in_sandbox(field_info.annotation, visited)
    else:
        for arg in typing.get_args(hint):
            _resolve_hints_in_sandbox(arg, visited)


def test_all_background_workflow_decoded_types_resolve_in_sandbox() -> None:
    """Every decoded type across BACKGROUND_WORKFLOWS resolves inside the sandbox."""
    restrictions = new_sandbox_runner().restrictions
    activities_by_name = {
        defn.name: defn
        for obj in (
            *vars(background_worker).values(),
            *background_worker.CASE_TRANSFER_ACTIVITIES,
        )
        if callable(obj)
        and (defn := activity._Definition.from_callable(obj)) is not None
        and defn.name is not None
    }
    discovered_backfill_report = False

    for cls in background_worker.BACKGROUND_WORKFLOWS:
        hints = _decoded_types_for_workflow(cls, activities_by_name)
        if cls is CaseDurationMoveWorkflow:
            discovered_backfill_report = CaseEventChangeBackfillReport in hints
        importer = Importer(restrictions, RestrictionContext())
        with importer.applied():
            __import__(cls.__module__)
            visited: set[Any] = set()
            for hint in hints:
                _resolve_hints_in_sandbox(hint, visited)

    assert discovered_backfill_report


def test_background_sandbox_does_not_pass_through_tracecat_modules() -> None:
    # Passing tracecat or tracecat_ee through switches off Temporal's
    # determinism check for our own background workflow modules.
    passthrough = new_sandbox_runner().restrictions.passthrough_modules
    assert "tracecat" not in passthrough
    assert "tracecat_ee" not in passthrough
