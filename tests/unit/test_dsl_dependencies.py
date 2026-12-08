from asyncio import CancelledError, to_thread
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from cachetools import TTLCache
from temporalio.api.common.v1 import Payload
from temporalio.common import RawValue
from temporalio.exceptions import (
    ApplicationError,
)
from temporalio.exceptions import (
    CancelledError as TemporalCancelledError,
)

from tracecat.auth.types import Role
from tracecat.dsl._converter import PydanticORJSONPayloadConverter
from tracecat.dsl.action import (
    DSLActivities,
    EvaluateTemplatedObjectActivityInput,
    clear_dsl_dependency_plan_cache,
)
from tracecat.dsl.common import DSLEntrypoint, DSLInput
from tracecat.dsl.compiler import (
    compile_dsl_dependencies_from_mapping,
    compile_dsl_dependencies_payload,
)
from tracecat.dsl.scheduler import DSLScheduler
from tracecat.dsl.schemas import (
    ROOT_STREAM,
    ActionStatement,
    DSLDependencyPlan,
    ExecutionContext,
    RunContext,
    StreamID,
    TaskResult,
)
from tracecat.dsl.types import Task
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.dsl.workflow_logging import get_workflow_logger
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.runtime.errors import RuntimeErrorKind, RuntimeErrorOwner
from tracecat.storage.object import ExternalObject, InlineObject, ObjectRef
from tracecat.temporal.errors import extract_error_classification
from tracecat.temporal.patches import WorkflowPatch


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def context() -> ExecutionContext:
    return ExecutionContext(
        ACTIONS={
            "first": TaskResult.from_result({"value": 3}),
            "second": TaskResult.from_result({"value": 7}),
            "unused": TaskResult.from_result({"value": 11}),
        },
        TRIGGER=InlineObject(data={"value": 5}),
        VARS={"label": "summary"},
    )


def _to_raw_dsl(dsl: DSLInput) -> RawValue:
    payload = PydanticORJSONPayloadConverter().to_payload(dsl)
    assert payload is not None
    return RawValue(payload)


def _compile_plan(dsl: DSLInput) -> DSLDependencyPlan:
    """Compile ``dsl`` through the payload path the activity uses."""
    return compile_dsl_dependencies_payload(_to_raw_dsl(dsl).payload.data)


def make_dsl(returns: Any) -> DSLInput:
    return DSLInput(
        title="Dependency compilation",
        entrypoint=DSLEntrypoint(ref="first"),
        description="Synthetic expression dependencies",
        actions=[
            ActionStatement(ref=ref, action="core.noop")
            for ref in ("first", "second", "unused")
        ],
        returns=returns,
    )


@pytest.mark.parametrize(
    "returns",
    [
        "${{ ACTIONS.*.result }}",
        "${{ ACTIONS..value }}",
        "${{ ACTIONS['first'].result }}",
        "${{ ACTIONS.first.`parent`.second.result }}",
        "${{ ACTIONS.first.result.`parent`.`parent`.second.result }}",
        "${{ ACTIONS.missing.result }}",
        "${{ ACTIONS.first.result + }}",
    ],
)
def test_compile_activity_falls_back_for_unsupported_references(
    returns: str,
) -> None:
    clear_dsl_dependency_plan_cache()
    assert (
        DSLActivities.compile_dsl_dependencies_activity(_to_raw_dsl(make_dsl(returns)))
        is None
    )


@pytest.mark.parametrize("cancel_exc", [CancelledError, TemporalCancelledError])
def test_compile_activity_preserves_cancellation(
    cancel_exc: type[BaseException],
) -> None:
    clear_dsl_dependency_plan_cache()
    raw_dsl = _to_raw_dsl(make_dsl(None))
    with (
        patch(
            "tracecat.dsl.compiler.compile_dsl_dependencies_from_mapping",
            side_effect=cancel_exc,
        ),
        pytest.raises(cancel_exc),
    ):
        DSLActivities.compile_dsl_dependencies_activity(raw_dsl)


def test_dependency_plan_cache_skips_oversized_payloads() -> None:
    raw_a = _to_raw_dsl(make_dsl("${{ ACTIONS.first.result }}")).payload.data
    cache = TTLCache(maxsize=512, ttl=3600.0)
    calls = 0

    def _counting_compile(raw: dict[str, Any]) -> DSLDependencyPlan:
        nonlocal calls
        calls += 1
        return compile_dsl_dependencies_from_mapping(raw)

    with (
        patch("tracecat.dsl.compiler._dependency_plan_cache", cache),
        patch("tracecat.dsl.compiler._MAX_CACHED_PAYLOAD_BYTES", len(raw_a) - 1),
        patch(
            "tracecat.dsl.compiler.compile_dsl_dependencies_from_mapping",
            side_effect=_counting_compile,
        ),
    ):
        assert compile_dsl_dependencies_payload(raw_a).returns == ["first"]
        assert compile_dsl_dependencies_payload(raw_a).returns == ["first"]
    assert calls == 2
    assert len(cache) == 0


def test_compile_activity_falls_back_on_unsupported_encoding_or_malformed_json() -> (
    None
):
    clear_dsl_dependency_plan_cache()
    bad_encoding = RawValue(Payload(metadata={"encoding": b"binary/zstd"}, data=b"{}"))
    assert DSLActivities.compile_dsl_dependencies_activity(bad_encoding) is None
    malformed = RawValue(
        Payload(metadata={"encoding": b"json/plain"}, data=b"{not-json")
    )
    assert DSLActivities.compile_dsl_dependencies_activity(malformed) is None


@pytest.mark.anyio
async def test_compiler_fallback_does_not_suppress_invalid_return(
    context: ExecutionContext,
) -> None:
    expression = "${{ ACTIONS.first.result + }}"
    assert (
        DSLActivities.compile_dsl_dependencies_activity(
            _to_raw_dsl(make_dsl(expression))
        )
        is None
    )
    with pytest.raises(ApplicationError) as exc:
        await to_thread(
            DSLActivities.resolve_return_expression_activity,
            EvaluateTemplatedObjectActivityInput(
                obj=expression, operand=context, key="test/invalid-return"
            ),
        )
    classification = extract_error_classification(exc.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.kind is RuntimeErrorKind.WORKFLOW_EXPRESSION_INVALID
    assert exc.value.non_retryable


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("failed", [True, False])
async def test_compilation_is_patch_gated(enabled: bool, failed: bool) -> None:
    workflow = object.__new__(DSLWorkflow)
    workflow.dsl = make_dsl("${{ ACTIONS.first.result }}")
    workflow.start_to_close_timeout = timedelta(seconds=60)
    plan = None if failed else _compile_plan(workflow.dsl)
    execute = AsyncMock(return_value=plan)
    with (
        patch(
            "tracecat.dsl.workflow.workflow.patched", return_value=enabled
        ) as patched,
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute),
    ):
        await workflow._compile_dependencies()
    patched.assert_called_once_with(WorkflowPatch.COMPILE_DSL_DEPENDENCIES)
    if enabled:
        assert workflow.dependency_plan is plan
        execute.assert_awaited_once()
        assert execute.call_args.args == (
            DSLActivities.compile_dsl_dependencies_activity,
        )
        assert execute.call_args.kwargs["args"] == [workflow.dsl]
    else:
        assert workflow.dependency_plan is None
        execute.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("compiled", [True, False])
async def test_return_context_uses_plan_and_preserves_stored_objects(
    context: ExecutionContext, compiled: bool
) -> None:
    stored = ExternalObject(
        ref=ObjectRef(
            bucket="test-results",
            key="test/result.json",
            size_bytes=3 * 1024 * 1024,
            sha256="0" * 64,
        ),
        typename="dict",
    )
    context["ACTIONS"]["first"] = TaskResult(result=stored, result_typename="dict")
    workflow = object.__new__(DSLWorkflow)
    workflow.dsl = make_dsl("${{ ACTIONS.first.result }}")
    workflow.dependency_plan = _compile_plan(workflow.dsl) if compiled else None
    workflow.context = context
    workflow.workspace_id = UUID(int=1)
    workflow.wf_exec_id = "test-return-execution"
    workflow.start_to_close_timeout = timedelta(seconds=60)
    workflow.logger = get_workflow_logger()
    execute = AsyncMock(return_value=InlineObject(data=None))
    with (
        patch.object(workflow, "_set_logical_time_context"),
        patch("tracecat.dsl.workflow.workflow.execute_activity", new=execute),
        patch(
            "tracecat.expressions.parser.core.parser.parse",
            side_effect=AssertionError("must not parse at return"),
        ),
    ):
        await workflow._handle_return()
    operand = execute.call_args.kwargs["arg"].operand
    assert set(operand["ACTIONS"]) == (
        {"first"} if compiled else set(context["ACTIONS"])
    )
    assert operand["ACTIONS"]["first"].result is stored
    assert operand["TRIGGER"] is context["TRIGGER"]
    assert operand.get("VARS") == context.get("VARS")
    assert len(context["ACTIONS"]) == 3


def test_plan_selects_live_stream_results_without_parsing(
    context: ExecutionContext,
) -> None:
    scheduler = object.__new__(DSLScheduler)
    scheduler.dependency_plan = DSLDependencyPlan(
        actions={"consumer": ["first", "second", "skipped"]}, returns=[]
    )
    scheduler.logger = get_workflow_logger()
    scheduler._root_context = context
    child = StreamID("child")
    scheduler.streams = {
        ROOT_STREAM: context,
        child: ExecutionContext(
            ACTIONS={"first": TaskResult.from_result("child-value")}, TRIGGER=None
        ),
    }
    scheduler.stream_hierarchy = {ROOT_STREAM: None, child: ROOT_STREAM}
    task = ActionStatement(ref="consumer", action="core.noop")
    with patch(
        "tracecat.dsl.scheduler.extract_expressions",
        side_effect=AssertionError("must use compiled dependencies"),
    ):
        operand = scheduler.build_stream_aware_context(task, child)
        assert set(operand["ACTIONS"]) == {"first", "second"}
        assert operand["ACTIONS"]["first"].result == InlineObject(data="child-value")
        assert operand["ACTIONS"]["second"] is context["ACTIONS"]["second"]
        assert operand["TRIGGER"] is context["TRIGGER"]
        scheduler.streams[child]["ACTIONS"]["first"] = TaskResult.from_result(
            "next-iteration"
        )
        updated = scheduler.build_stream_aware_context(task, child)
        assert updated["ACTIONS"]["first"].result == InlineObject(data="next-iteration")


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["scatter", "gather"])
@pytest.mark.parametrize("compiled", [True, False])
async def test_collection_activity_inputs_use_consumer_dependencies(
    context: ExecutionContext, kind: str, compiled: bool
) -> None:
    scheduler = object.__new__(DSLScheduler)
    scheduler.logger = get_workflow_logger()
    scheduler.role = Role(
        type="service", service_id="tracecat-runner", workspace_id=UUID(int=1)
    )
    wf_id = WorkflowUUID.new_uuid4()
    scheduler.run_context = RunContext(
        wf_id=wf_id,
        wf_exec_id=f"{wf_id.short()}/exec_test",
        wf_run_id=uuid4(),
        environment="test",
        logical_time=datetime(2026, 1, 1, tzinfo=UTC),
    )
    scheduler._root_context = context
    child = StreamID.new("scatter", 0)
    scheduler.streams = {ROOT_STREAM: context, child: context}
    scheduler.stream_hierarchy = {ROOT_STREAM: None, child: ROOT_STREAM}
    args = {
        "collection" if kind == "scatter" else "items": "${{ ACTIONS.first.result }}"
    }
    stmt = ActionStatement(ref=kind, action=f"core.{kind}", args=args)
    scheduler.dependency_plan = None
    if compiled:
        scheduler.dependency_plan = DSLDependencyPlan(
            actions={kind: ["first"]}, returns=[]
        )
    stream_id = ROOT_STREAM if kind == "scatter" else child
    task = Task(ref=kind, stream_id=stream_id)
    execute = AsyncMock(side_effect=CancelledError("stop after recording the input"))
    with (
        patch("tracecat.dsl.scheduler.workflow.execute_activity", new=execute),
        pytest.raises(CancelledError),
    ):
        if kind == "scatter":
            await scheduler._handle_scatter(task, stmt)
        else:
            await scheduler._handle_gather(task, stmt)
    execute.assert_awaited_once()
    operand = execute.call_args.kwargs["arg"].operand
    assert set(operand["ACTIONS"]) == (
        {"first"} if compiled else set(context["ACTIONS"])
    )
    assert len(context["ACTIONS"]) == 3
