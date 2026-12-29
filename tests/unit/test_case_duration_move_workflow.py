"""Case duration move and background sandbox decoding/determinism tests."""

import ast
import asyncio
import dataclasses
import importlib
import importlib.abc
import importlib.machinery
import inspect
import sys
import textwrap
import types
import typing
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, TypeAliasType

import pytest
from pydantic import BaseModel
from temporalio import activity, workflow
from temporalio.api.failure.v1 import Failure
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowHandle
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
        # Drop the module from the sandbox's sys.modules, matching the state
        # before move_workflow imported CaseEventChangeBackfillReport under
        # workflow.unsafe.imports_passed_through().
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


async def test_run_stuck_on_pre_fix_worker_resumes() -> None:
    """A run that kept failing workflow tasks on a pre-fix worker (whose sandbox
    lacked ``CaseEventChangeBackfillReport``'s module) finishes on a fixed worker."""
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
        pre_fix_runner = _WithoutTypesModuleRunner(
            restrictions=new_sandbox_runner().restrictions
        )
        async with worker(env.client, queue, activities, pre_fix_runner):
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


def _background_activities_by_name() -> dict[str, Any]:
    """Map registered Temporal activity names to their callables from worker.py."""
    by_name: dict[str, Any] = {}
    candidates: list[Any] = list(vars(background_worker).values())
    candidates.extend(background_worker.CASE_TRANSFER_ACTIVITIES)
    for obj in candidates:
        defn = activity._Definition.from_callable(obj)
        if defn is not None and defn.name is not None:
            by_name[defn.name] = obj
    return by_name


def _decoded_types_for_workflow(
    cls: type[Any], activities_by_name: dict[str, Any]
) -> list[Any]:
    """Collect run/signal/update/query and activity-result types a workflow decodes."""
    defn = workflow._Definition.must_from_class(cls)
    hints: list[Any] = []
    if defn.arg_types:
        hints.extend(defn.arg_types)
    if defn.ret_type is not None:
        hints.append(defn.ret_type)
    for signal in defn.signals.values():
        if signal.arg_types:
            hints.extend(signal.arg_types)
    for update in defn.updates.values():
        if update.arg_types:
            hints.extend(update.arg_types)
        if update.ret_type is not None:
            hints.append(update.ret_type)
    for query in defn.queries.values():
        if query.arg_types:
            hints.extend(query.arg_types)
        if query.ret_type is not None:
            hints.append(query.ret_type)

    module_globals = vars(sys.modules[cls.__module__])
    tree = ast.parse(textwrap.dedent(inspect.getsource(cls)))
    for node in ast.walk(tree):
        # String activity names (including conditional expressions / local vars).
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in activities_by_name
        ):
            act_defn = activity._Definition.must_from_callable(
                activities_by_name[node.value]
            )
            if act_defn.ret_type is not None:
                hints.append(act_defn.ret_type)
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr in {"execute_activity", "start_activity"}
        ):
            continue
        for kw in node.keywords:
            if kw.arg == "result_type" and isinstance(kw.value, ast.Name):
                if kw.value.id in module_globals:
                    hints.append(module_globals[kw.value.id])
        if node.args and isinstance(node.args[0], ast.Name):
            target = module_globals.get(node.args[0].id)
            if callable(target):
                act_defn = activity._Definition.from_callable(target)
                if act_defn is not None and act_defn.ret_type is not None:
                    hints.append(act_defn.ret_type)
    return hints


def _resolve_hints_in_sandbox(hint: Any, visited: set[Any]) -> None:
    """Resolve dataclass annotations inside the active sandbox, matching value_to_type."""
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
        return
    if dataclasses.is_dataclass(hint) and isinstance(hint, type):
        # Mirrors temporalio.converter.value_to_type(): fails with NameError if
        # hint.__module__ is missing from the sandbox's sys.modules.
        field_hints = typing.get_type_hints(hint)
        for field_hint in field_hints.values():
            _resolve_hints_in_sandbox(field_hint, visited)
        return
    if isinstance(hint, type) and issubclass(hint, BaseModel):
        for field_info in hint.model_fields.values():
            _resolve_hints_in_sandbox(field_info.annotation, visited)
        return
    for arg in typing.get_args(hint):
        _resolve_hints_in_sandbox(arg, visited)


def test_all_background_workflow_decoded_types_resolve_in_sandbox() -> None:
    """Every decoded type across BACKGROUND_WORKFLOWS resolves inside the sandbox."""
    restrictions = new_sandbox_runner().restrictions
    activities_by_name = _background_activities_by_name()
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

    assert discovered_backfill_report, (
        "Expected discovery to include CaseEventChangeBackfillReport for "
        "CaseDurationMoveWorkflow"
    )


_DETERMINISM_PROBE_MODULE = "tracecat._sandbox_determinism_probe"
_DETERMINISM_PROBE_SOURCE = textwrap.dedent("""\
    from datetime import datetime
    from temporalio import workflow

    @workflow.defn
    class DeterminismProbeWorkflow:
        @workflow.run
        async def run(self) -> str:
            return datetime.now().isoformat()
""")


class _InMemoryModuleLoader(importlib.abc.Loader):
    def __init__(self, source: str) -> None:
        self._source = source

    def create_module(
        self, spec: importlib.machinery.ModuleSpec
    ) -> types.ModuleType | None:
        return None

    def exec_module(self, module: types.ModuleType) -> None:
        exec(compile(self._source, f"<{module.__name__}>", "exec"), module.__dict__)


class _InMemoryModuleFinder(importlib.abc.MetaPathFinder):
    def __init__(self, name: str, source: str) -> None:
        self._name = name
        self._loader = _InMemoryModuleLoader(source)

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: types.ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname != self._name:
            return None
        return importlib.machinery.ModuleSpec(fullname, self._loader)


async def test_background_sandbox_still_blocks_datetime_now_in_tracecat_module() -> (
    None
):
    """new_sandbox_runner() must keep Temporal's determinism guard on tracecat.* modules."""
    finder = _InMemoryModuleFinder(_DETERMINISM_PROBE_MODULE, _DETERMINISM_PROBE_SOURCE)
    sys.meta_path.insert(0, finder)
    try:
        probe_mod = importlib.import_module(_DETERMINISM_PROBE_MODULE)
        probe_cls = probe_mod.DeterminismProbeWorkflow

        async with await WorkflowEnvironment.start_time_skipping(
            data_converter=get_data_converter(),
            test_server_download_version=TEST_SERVER_VERSION,
        ) as env:
            queue = f"determinism-probe-{uuid.uuid4()}"
            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[probe_cls],
                workflow_runner=new_sandbox_runner(),
                max_cached_workflows=0,
            ):
                handle = await env.client.start_workflow(
                    probe_cls.run,
                    id=str(uuid.uuid4()),
                    task_queue=queue,
                )
                async with asyncio.timeout(30):
                    while not (failures := await failed_workflow_tasks(handle)):
                        desc = await handle.describe()
                        if desc.status != WorkflowExecutionStatus.RUNNING:
                            raise AssertionError(
                                "DeterminismProbeWorkflow completed instead of being "
                                "blocked by the sandbox"
                            )
                        await asyncio.sleep(0.1)
        assert "Cannot access datetime.datetime.now" in failures[0], (
            f"Expected sandbox determinism restriction, got: {failures[0]}"
        )
    finally:
        sys.meta_path.remove(finder)
        sys.modules.pop(_DETERMINISM_PROBE_MODULE, None)
