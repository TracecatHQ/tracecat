import uuid
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import WorkflowExecutionStatus

from tracecat.auth.types import Role
from tracecat.cases.event_schemas import ResponseRunEvent
from tracecat.cases.schemas import CaseCreate, CaseTaskCreate
from tracecat.cases.service import CasesService, CaseTasksService
from tracecat.db.models import CaseEvent, ResponseAction, Workflow
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.expressions.common import ExprContext
from tracecat.expressions.eval import eval_templated_object
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.pagination import PageParams
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.calls import (
    build_action_call,
    build_call_inputs,
    reads_run_result,
    validate_call_args,
    validate_prompt,
)
from tracecat.response_actions.case_events import record_response_dispatch
from tracecat.response_actions.check_runs import start_check_run
from tracecat.response_actions.enums import ResponseActionCallKind
from tracecat.response_actions.revert_runs import start_revert_run
from tracecat.response_actions.schemas import (
    ResponseActionCall,
    ResponseActionCheckRunCreate,
    ResponseActionCreate,
    ResponseActionUpdate,
)
from tracecat.response_actions.service import ResponseActionsService
from tracecat.response_actions.types import (
    ResponseActionRunTarget,
    ResponseActionTarget,
)
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.executions.service import (
    WorkflowExecutionNotFoundError,
    WorkflowExecutionsService,
)

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

ACTION_NAME = "core.transform.reshape"
REVERT_ARGS = {
    "db_instance_id": "${{ TRIGGER.db_instance_id }}",
    "snapshot_id": "${{ RUN.result.final_snapshot_id }}",
}
# Reads the result of a finished run, and the inputs before there is one
FALLBACK = "${{ RUN.result.final_snapshot_id || TRIGGER.snapshot_id }}"
CALLS = [ResponseActionCallKind.REVERT, ResponseActionCallKind.CHECK]


@pytest.mark.parametrize("call", CALLS)
def test_call_args_read_the_run_inputs_and_result(call: ResponseActionCallKind) -> None:
    assert build_call_inputs(
        {**REVERT_ARGS, "note": "from ${{ FN.uppercase(TRIGGER.db_instance_id) }}"},
        call=call,
        inputs={"db_instance_id": "db-1"},
        result={"final_snapshot_id": "snap-1"},
    ) == {"db_instance_id": "db-1", "snapshot_id": "snap-1", "note": "from DB-1"}


@pytest.mark.parametrize(
    ("expression", "reads_result"),
    [
        ("${{ TRIGGER.db_instance_id }}", False),
        ("${{ TRIGGER }}", False),
        ("${{ RUN.result.final_snapshot_id }}", True),
        ('${{ RUN["result"].final_snapshot_id }}', True),
        ("${{ TRIGGER.a + RUN.result.b }}", True),
        (FALLBACK, True),
    ],
)
def test_call_args_that_read_the_result_are_detected(
    expression: str, reads_result: bool
) -> None:
    assert reads_run_result({"value": expression}) is reads_result
    assert not reads_run_result(None)


@pytest.mark.parametrize("call", CALLS)
def test_without_call_args_a_workflow_gets_the_run_inputs(
    call: ResponseActionCallKind,
) -> None:
    inputs = {"host_id": "host-1"}
    assert build_call_inputs(None, call=call, inputs=inputs) == inputs
    assert build_call_inputs({}, call=call, inputs=inputs) == inputs


@pytest.mark.parametrize("result", [None, {"other": 1}, "text"])
def test_a_run_without_what_revert_args_read_is_rejected(result: Any) -> None:
    with pytest.raises(TracecatValidationError, match="RUN.result.final_snapshot_id"):
        build_call_inputs(
            REVERT_ARGS,
            call=ResponseActionCallKind.REVERT,
            inputs={"db_instance_id": "db-1"},
            result=result,
        )
    with pytest.raises(TracecatValidationError, match="TRIGGER.db_instance_id"):
        build_call_inputs(
            REVERT_ARGS,
            call=ResponseActionCallKind.REVERT,
            inputs={},
            result={"final_snapshot_id": "snap-1"},
        )


@pytest.mark.parametrize(
    ("result", "snapshot_id", "bare"),
    [
        # Before a run there is no result: RUN.result is empty
        (None, "snap-in", None),
        # A finished run that returned something else
        ({"other": 1}, "snap-in", None),
        ("text", "snap-in", None),
        ({"final_snapshot_id": "snap-out"}, "snap-out", "snap-out"),
    ],
)
def test_a_check_reads_an_empty_result_before_the_run(
    result: Any, snapshot_id: str, bare: str | None
) -> None:
    args = {
        "snapshot_id": FALLBACK,
        "bare": "${{ RUN.result.final_snapshot_id }}",
        "whole": "${{ RUN.result }}",
    }
    inputs = {"snapshot_id": "snap-in"}
    expected = {"snapshot_id": snapshot_id, "bare": bare, "whole": result}
    assert (
        build_call_inputs(
            args, call=ResponseActionCallKind.CHECK, inputs=inputs, result=result
        )
        == expected
    )
    # An action or agent evaluates the same args when it runs
    action_args, payload = build_action_call(
        args, call=ResponseActionCallKind.CHECK, inputs=inputs, result=result
    )
    assert payload == {"inputs": inputs, "result": result}
    assert (
        eval_templated_object(action_args, operand={ExprContext.TRIGGER: payload})
        == expected
    )


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("${{ SECRETS.aws.KEY }}", "SECRETS"),
        ("${{ ACTIONS.step.result }}", "ACTIONS"),
        ("${{ VARS.aws.region }}", "VARS"),
        ("${{ RUN. }}", "Invalid expression"),
        # The inputs of the run are TRIGGER, in every call
        ("${{ RUN.inputs.db_instance_id }}", "RUN.inputs.db_instance_id"),
        ("${{ RUN['inputs'] }}", "Read the inputs of the run from TRIGGER"),
        ("${{ RUN.results }}", "RUN.results"),
    ],
)
def test_workflow_call_args_read_only_the_trigger_and_the_run_result(
    call: ResponseActionCallKind, expression: str, message: str
) -> None:
    validate_call_args(REVERT_ARGS, call=call, is_action=False)
    validate_call_args(
        {"a": FALLBACK, "b": "${{ TRIGGER }}"}, call=call, is_action=False
    )
    with pytest.raises(TracecatValidationError, match=message):
        validate_call_args(
            {"nested": [{"value": expression}]}, call=call, is_action=False
        )


@pytest.mark.parametrize(
    "expr",
    [
        '${{ RUN["result"].id }}',
        "${{ RUN['result']['id'] }}",
        '${{ RUN.result["id"] }}',
        "${{ RUN.result }}",
    ],
)
def test_the_run_result_is_read_in_either_notation(expr: str) -> None:
    validate_call_args({"a": expr}, call=ResponseActionCallKind.CHECK, is_action=False)
    assert build_call_inputs(
        {"a": expr},
        call=ResponseActionCallKind.REVERT,
        inputs={},
        result={"id": 1},
    )["a"] in (1, {"id": 1})


@pytest.mark.parametrize(
    "expr", ['${{ RUN["inputs"].id }}', "${{ RUN.results.id }}", "${{ RUN.resulted }}"]
)
def test_only_the_run_result_is_read_in_either_notation(expr: str) -> None:
    with pytest.raises(TracecatValidationError, match="from TRIGGER"):
        validate_call_args(
            {"a": expr}, call=ResponseActionCallKind.CHECK, is_action=True
        )


@pytest.mark.parametrize("call", CALLS)
def test_action_args_also_read_secrets(call: ResponseActionCallKind) -> None:
    secret = {"token": "${{ SECRETS.aws.KEY }}", "region": "${{ VARS.aws.region }}"}
    validate_call_args({**REVERT_ARGS, **secret}, call=call, is_action=True)
    with pytest.raises(TracecatValidationError, match="ACTIONS"):
        validate_call_args(
            {"a": "${{ ACTIONS.step.result }}"}, call=call, is_action=True
        )
    with pytest.raises(TracecatValidationError, match="RUN.inputs.a"):
        validate_call_args({"a": "${{ RUN.inputs.a }}"}, call=call, is_action=True)


def test_prompts_read_the_trigger_and_never_secrets() -> None:
    # The prompt of the run itself has no finished run to read
    validate_prompt("Delete ${{ TRIGGER.db_instance_id }}.")
    with pytest.raises(TracecatValidationError, match="RUN"):
        validate_prompt("Delete ${{ RUN.result.output }}.")
    for call in CALLS:
        validate_prompt(f"Look up {FALLBACK}.", call=call)
        with pytest.raises(TracecatValidationError, match="SECRETS"):
            validate_prompt("Use ${{ SECRETS.aws.KEY }}.", call=call)
        with pytest.raises(TracecatValidationError, match="RUN.inputs.a"):
            validate_prompt("Use ${{ RUN.inputs.a }}.", call=call)
    with pytest.raises(TracecatValidationError, match="SECRETS"):
        validate_prompt("Use ${{ SECRETS.aws.KEY }}.")


@pytest.mark.parametrize("call", CALLS)
def test_a_call_action_reads_the_run_when_it_runs(call: ResponseActionCallKind) -> None:
    args, payload = build_action_call(
        {
            "service_name": "rds",
            "params": {
                "DBInstanceIdentifier": "${{ TRIGGER.db_instance_id }}",
                "DBSnapshotIdentifier": "${{ RUN.result.final_snapshot_id }}",
                "Tags": ["${{ FN.uppercase(TRIGGER['db_instance_id']) }}"],
                "All": "${{ TRIGGER }}",
            },
            "token": "${{ SECRETS.aws.KEY }}",
            "note": "${{ 'RUN.result and TRIGGER.x stay text' }} for ${{ TRIGGER.db_instance_id }}",
        },
        call=call,
        inputs={"db_instance_id": "db-1"},
        # A value that looks like an expression stays data
        result={"final_snapshot_id": "${{ SECRETS.other.KEY }}"},
    )
    assert args == {
        "service_name": "rds",
        "params": {
            "DBInstanceIdentifier": "${{ TRIGGER.inputs.db_instance_id }}",
            "DBSnapshotIdentifier": "${{ TRIGGER.result.final_snapshot_id }}",
            "Tags": ["${{ FN.uppercase(TRIGGER.inputs['db_instance_id']) }}"],
            "All": "${{ TRIGGER.inputs }}",
        },
        "token": "${{ SECRETS.aws.KEY }}",
        "note": "${{ 'RUN.result and TRIGGER.x stay text' }} for ${{ TRIGGER.inputs.db_instance_id }}",
    }
    assert payload == {
        "inputs": {"db_instance_id": "db-1"},
        "result": {"final_snapshot_id": "${{ SECRETS.other.KEY }}"},
    }
    assert build_action_call(None, call=call, inputs={"a": 1}) == (
        {},
        {"inputs": {"a": 1}, "result": None},
    )


def test_a_revert_action_is_rejected_when_the_run_lacks_what_it_reads() -> None:
    with pytest.raises(TracecatValidationError, match="RUN.result.final_snapshot_id"):
        build_action_call(
            REVERT_ARGS,
            call=ResponseActionCallKind.REVERT,
            inputs={"db_instance_id": "db-1"},
            result=None,
        )


def test_a_check_is_of_a_finished_run_or_of_inputs() -> None:
    assert ResponseActionCheckRunCreate(wf_exec_id="wf/exec").wf_exec_id == "wf/exec"
    assert ResponseActionCheckRunCreate(inputs={"a": 1}).wf_exec_id is None
    for extra in ({"inputs": {"a": 1}}, {"case_task_id": str(uuid.uuid4())}):
        with pytest.raises(ValueError, match="cannot be combined"):
            ResponseActionCheckRunCreate.model_validate(
                {"wf_exec_id": "wf/exec", **extra}
            )


@pytest.fixture
def service(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> ResponseActionsService:
    service = ResponseActionsService(session=session, role=svc_role)

    async def resolve_lock(action_name: str) -> RegistryLock:
        return RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={action_name: "tracecat_registry"},
        )

    async def workflow_target(
        response_action: ResponseAction, target: ResponseActionTarget, **kwargs: Any
    ) -> ResponseActionRunTarget:
        if target.workflow_id is None:
            return await build_target(response_action, target, **kwargs)
        # A workflow target needs a published definition, which is not under test
        return ResponseActionRunTarget(
            dsl=cast(DSLInput, None),
            wf_id=WorkflowUUID.new(target.workflow_id),
            registry_lock=None,
            title="Workflow",
            alias=None,
        )

    build_target = service._build_target
    monkeypatch.setattr(service, "_resolve_lock", resolve_lock)
    monkeypatch.setattr(service, "_build_target", workflow_target)
    return service


async def _workflow(service: ResponseActionsService, title: str) -> Workflow:
    workflow = Workflow(
        title=title, description="", status="offline", workspace_id=service.workspace_id
    )
    service.session.add(workflow)
    await service.session.flush()
    return workflow


async def _delete_database(
    service: ResponseActionsService, revert_args: dict[str, Any] | None = REVERT_ARGS
) -> tuple[ResponseAction, Workflow]:
    """A response action that a workflow reverts and an action checks."""
    restore = await _workflow(service, "Restore database")
    delete = await service.create_response_action(
        ResponseActionCreate(
            action_name=ACTION_NAME,
            ref="delete_database",
            revert=ResponseActionCall(
                workflow_id=WorkflowUUID.new(restore.id), args=revert_args
            ),
            check=ResponseActionCall(
                action_name="core.http_request",
                args={"url": "https://example.com/${{ TRIGGER.db_instance_id }}"},
            ),
        )
    )
    return delete, restore


async def test_revert_and_check_are_saved_validated_and_removed(
    service: ResponseActionsService,
) -> None:
    delete, restore = await _delete_database(service)
    read = (await service.to_read([delete]))[0]
    assert read.revertible
    assert read.revert is not None and read.check is not None
    assert read.revert.workflow_id == WorkflowUUID.new(restore.id).short()
    assert (read.revert.workflow_title, read.revert.args) == (
        "Restore database",
        REVERT_ARGS,
    )
    assert read.check.action_name == "core.http_request"

    page = PageParams(limit=10)
    plain = await service.create_response_action(
        ResponseActionCreate(action_name="core.workflow.execute", ref="plain")
    )
    revertible = await service.list_response_actions(page=page, revertible=True)
    assert [item.ref for item in revertible.items] == ["delete_database"]
    rest = await service.list_response_actions(page=page, revertible=False)
    assert [item.ref for item in rest.items] == ["plain"]

    with pytest.raises(TracecatValidationError, match="SECRETS"):
        await service.update_response_action(
            delete.id,
            ResponseActionUpdate(
                revert=ResponseActionCall(
                    workflow_id=WorkflowUUID.new(restore.id),
                    args={"a": "${{ SECRETS.a.B }}"},
                )
            ),
        )
    with pytest.raises(TracecatValidationError, match="Revert workflow not found"):
        await service.update_response_action(
            plain.id,
            ResponseActionUpdate(
                revert=ResponseActionCall(workflow_id=WorkflowUUID.new(uuid.uuid4()))
            ),
        )
    with pytest.raises(ValueError, match="exactly one"):
        ResponseActionCall(args=REVERT_ARGS)

    # An edit that leaves them out keeps them; a new one replaces the whole call
    await service.update_response_action(delete.id, ResponseActionUpdate(title="Drop"))
    assert delete.revert_workflow_id == restore.id
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            revert=ResponseActionCall(action_name="core.http_request")
        ),
    )
    assert (delete.revert_workflow_id, delete.revert_action_name) == (
        None,
        "core.http_request",
    )
    assert delete.revert_args is None
    await service.update_response_action(
        delete.id, ResponseActionUpdate(revert=None, check=None)
    )
    read = (await service.to_read([delete]))[0]
    assert (read.revert, read.check, read.revertible) == (None, None, False)


@dataclass
class _Execution:
    status: WorkflowExecutionStatus = WorkflowExecutionStatus.COMPLETED
    correlation_id: str | None = None
    run_id: str = "run-1"

    @property
    def typed_search_attributes(self) -> dict[Any, str | None]:
        return {TemporalSearchAttr.CORRELATION_ID.key: self.correlation_id}


@dataclass
class _Executions:
    """Stands in for the Temporal-backed executions service."""

    runs: dict[str, _Execution] = field(default_factory=dict)
    inputs: Any = None
    result: Any = None
    result_expired: bool = False
    started: list[dict[str, Any]] = field(default_factory=list)

    async def get_execution(self, wf_exec_id: str) -> _Execution | None:
        return self.runs.get(wf_exec_id)

    async def require_execution(self, wf_exec_id: str) -> _Execution:
        if (run := self.runs.get(wf_exec_id)) is None:
            raise WorkflowExecutionNotFoundError(wf_exec_id)
        return run

    async def get_run_inputs_and_result(
        self, wf_exec_id: str, *, with_result: bool = True
    ) -> tuple[Any, Any]:
        if self.runs[wf_exec_id].status is not WorkflowExecutionStatus.COMPLETED:
            raise ValueError("Only a completed run has inputs and a result to read.")
        if not with_result:
            return self.inputs, None
        if self.result_expired:
            raise ValueError("The run's result can no longer be read.")
        return self.inputs, self.result

    def create_workflow_execution_nowait(self, **kwargs: Any) -> dict[str, Any]:
        wf_exec_id = kwargs.get("wf_exec_id") or generate_exec_id(kwargs["wf_id"])
        self.runs[wf_exec_id] = _Execution(status=WorkflowExecutionStatus.RUNNING)
        self.started.append(kwargs)
        return {
            "message": "Workflow execution started",
            "wf_id": kwargs["wf_id"],
            "wf_exec_id": wf_exec_id,
        }


async def _revert(
    service: ResponseActionsService, executions: _Executions, wf_exec_id: str
) -> str:
    response = await start_revert_run(
        service, cast(WorkflowExecutionsService, executions), wf_exec_id
    )
    return response["wf_exec_id"]


async def test_case_response_calls_record_phase_and_source(
    service: ResponseActionsService,
) -> None:
    action, _ = await _delete_database(service)
    case = await CasesService(service.session, role=service.role).create_case(
        CaseCreate(
            summary="Case with a response",
            description="",
            status="new",
            priority="unknown",
            severity="unknown",
        )
    )
    case_id = case.id
    task = await CaseTasksService(service.session, role=service.role).create_task(
        case_id, CaseTaskCreate(title="Respond", response_action_id=action.id)
    )
    # A comment-started source has no task correlation. Its verified case
    # association was recorded by the comment outbox.
    source_id = generate_exec_id(WorkflowUUID.new(action.id))
    await record_response_dispatch(
        service.session,
        service.role,
        case_id,
        ResponseRunEvent(response_action_id=action.id, execution_id=source_id),
    )
    await service.session.commit()
    executions = _Executions(
        runs={source_id: _Execution()},
        inputs={"db_instance_id": "db-1"},
        result={"final_snapshot_id": "snap-1"},
    )
    pre_check_id = await _check(
        service,
        executions,
        action,
        ResponseActionCheckRunCreate(
            case_task_id=task.id, inputs={"db_instance_id": "db-1"}
        ),
    )
    check_id = await _check(
        service, executions, action, ResponseActionCheckRunCreate(wf_exec_id=source_id)
    )
    revert_id = await _revert(service, executions, source_id)
    rows = (
        await service.session.scalars(
            select(CaseEvent).where(CaseEvent.case_id == case_id)
        )
    ).all()
    dispatches = {row.type.value: row.data for row in rows}
    assert dispatches["response_action_pre_check"]["execution_id"] == pre_check_id
    assert "source_execution_id" not in dispatches["response_action_pre_check"]
    assert dispatches["response_action_post_check"]["execution_id"] == check_id
    assert dispatches["response_action_post_check"]["source_execution_id"] == source_id
    assert dispatches["response_action_post_check"]["source_run_id"] == "run-1"
    assert dispatches["response_action_revert"]["execution_id"] == revert_id
    assert dispatches["response_action_revert"]["source_execution_id"] == source_id
    assert dispatches["response_action_revert"]["attempt"] == 1


async def test_revert_runs_the_revert_workflow_once(
    service: ResponseActionsService,
) -> None:
    delete, restore = await _delete_database(service)
    wf_exec_id = generate_exec_id(WorkflowUUID.new(delete.id))
    executions = _Executions(
        runs={wf_exec_id: _Execution(correlation_id="case-task:" + str(uuid.uuid4()))},
        inputs={"db_instance_id": "db-1", "case_id": "c", "task_id": "t"},
        result={"final_snapshot_id": "snap-1"},
    )
    run, reset_run = (wf_exec_id, "run-1"), (wf_exec_id, "run-2")
    assert (await service.revert_states([run]))[run].has_revert

    revert_exec_id = await _revert(service, executions, wf_exec_id)

    (started,) = executions.started
    assert started["wf_id"] == restore.id
    # The revert stays on the case task the run was started from
    assert started["payload"] == {
        "db_instance_id": "db-1",
        "snapshot_id": "snap-1",
        "case_id": "c",
        "task_id": "t",
    }
    assert started["correlation_id"] == executions.runs[wf_exec_id].correlation_id
    revert_run_key = (revert_exec_id, "run-1")
    states = await service.revert_states([run, revert_run_key])
    assert states[run].reverted_by == revert_exec_id
    assert states[revert_run_key].reverts == wf_exec_id
    assert not states[revert_run_key].has_revert

    # Running or completed, the revert blocks another
    for status in (WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.COMPLETED):
        executions.runs[revert_exec_id].status = status
        with pytest.raises(TracecatConflictError):
            await _revert(service, executions, wf_exec_id)
    # So does one Temporal has not accepted yet
    revert_run = executions.runs.pop(revert_exec_id)
    with pytest.raises(TracecatConflictError):
        await _revert(service, executions, wf_exec_id)
    executions.runs[revert_exec_id] = revert_run
    # A revert that failed can be retried
    executions.runs[revert_exec_id].status = WorkflowExecutionStatus.FAILED
    retry_exec_id = await _revert(service, executions, wf_exec_id)
    states = await service.revert_states([run])
    assert states[run].reverted_by == retry_exec_id
    # The failed attempt is still known as a revert of the run
    states = await service.revert_states([(revert_exec_id, "run-1")])
    assert states[revert_exec_id, "run-1"].reverts == wf_exec_id
    assert states[revert_exec_id, "run-1"].reverts_run_id == "run-1"

    # A reset gives the run a new run ID, which the earlier revert does not cover
    executions.runs[retry_exec_id].status = WorkflowExecutionStatus.COMPLETED
    executions.runs[wf_exec_id].run_id = "run-2"
    states = await service.revert_states([run, reset_run])
    assert states[run].reverted_by == retry_exec_id
    assert states[reset_run].reverted_by is None
    reset_revert_exec_id = await _revert(service, executions, wf_exec_id)
    # Each run keeps its own revert
    states = await service.revert_states([run, reset_run])
    assert states[run].reverted_by == retry_exec_id
    assert states[reset_run].reverted_by == reset_revert_exec_id


async def test_revert_rejects_runs_it_cannot_revert(
    service: ResponseActionsService,
) -> None:
    delete, restore = await _delete_database(service)
    plain = await service.create_response_action(
        ResponseActionCreate(action_name="core.workflow.execute", ref="plain")
    )
    executions = _Executions(inputs={"db_instance_id": "db-1"}, result=None)

    # Not a response action's run, or a run that is not visible
    with pytest.raises(TracecatNotFoundError):
        await _revert(
            service, executions, generate_exec_id(WorkflowUUID.new(uuid.uuid4()))
        )
    with pytest.raises(TracecatNotFoundError):
        await _revert(service, executions, "not-an-execution-id")
    with pytest.raises(TracecatNotFoundError):
        await _revert(
            service, executions, generate_exec_id(WorkflowUUID.new(delete.id))
        )

    # The response action has no revert
    plain_exec_id = generate_exec_id(WorkflowUUID.new(plain.id))
    executions.runs[plain_exec_id] = _Execution()
    with pytest.raises(TracecatValidationError, match="no revert"):
        await _revert(service, executions, plain_exec_id)

    # The run failed, or returned nothing the revert args can read
    wf_exec_id = generate_exec_id(WorkflowUUID.new(delete.id))
    executions.runs[wf_exec_id] = _Execution(status=WorkflowExecutionStatus.FAILED)
    with pytest.raises(TracecatValidationError, match="completed"):
        await _revert(service, executions, wf_exec_id)
    executions.runs[wf_exec_id].status = WorkflowExecutionStatus.COMPLETED
    with pytest.raises(TracecatValidationError, match="RUN.result.final_snapshot_id"):
        await _revert(service, executions, wf_exec_id)

    # Its result is gone from object storage
    executions.result_expired = True
    with pytest.raises(TracecatValidationError, match="no longer be read"):
        await _revert(service, executions, wf_exec_id)

    assert executions.started == []
    assert await service.get_revert(wf_exec_id, "run-1") is None

    # Revert args that read only the inputs do not need the result
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            revert=ResponseActionCall(
                workflow_id=WorkflowUUID.new(restore.id),
                args={"db_instance_id": "${{ TRIGGER.db_instance_id }}"},
            )
        ),
    )
    await _revert(service, executions, wf_exec_id)
    assert executions.started[0]["payload"] == {"db_instance_id": "db-1"}


async def test_a_revert_action_runs_under_the_response_action_and_is_not_revertible(
    service: ResponseActionsService,
) -> None:
    delete, _ = await _delete_database(service)
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            revert=ResponseActionCall(
                action_name="core.http_request",
                args={"url": "https://example.com/${{ RUN.result.final_snapshot_id }}"},
            )
        ),
    )
    wf_exec_id = generate_exec_id(WorkflowUUID.new(delete.id))
    executions = _Executions(
        runs={wf_exec_id: _Execution()},
        inputs={"db_instance_id": "db-1"},
        result={"final_snapshot_id": "snap-db-1"},
    )

    revert_exec_id = await _revert(service, executions, wf_exec_id)

    (started,) = executions.started
    assert started["wf_id"] == delete.id
    (statement,) = started["dsl"].actions
    assert statement.action == "core.http_request"
    assert statement.args == {
        "url": "https://example.com/${{ TRIGGER.result.final_snapshot_id }}"
    }
    assert started["payload"] == {
        "inputs": {"db_instance_id": "db-1"},
        "result": {"final_snapshot_id": "snap-db-1"},
    }
    # It runs under the response action's ID, and is still not a run to revert
    executions.runs[revert_exec_id].status = WorkflowExecutionStatus.COMPLETED
    revert_run = (revert_exec_id, "run-1")
    assert not (await service.revert_states([revert_run]))[revert_run].has_revert
    with pytest.raises(TracecatValidationError, match="cannot be reverted"):
        await _revert(service, executions, revert_exec_id)


async def _check(
    service: ResponseActionsService,
    executions: _Executions,
    response_action: ResponseAction,
    params: ResponseActionCheckRunCreate,
) -> str:
    response = await start_check_run(
        service, cast(WorkflowExecutionsService, executions), response_action.id, params
    )
    return response["wf_exec_id"]


async def test_check_runs_the_check_without_the_run(
    service: ResponseActionsService,
) -> None:
    delete, restore = await _delete_database(service)
    executions = _Executions()
    params = ResponseActionCheckRunCreate(inputs={"db_instance_id": "db-1"})

    response = await start_check_run(
        service, cast(WorkflowExecutionsService, executions), delete.ref, params
    )

    (started,) = executions.started
    assert started["wf_id"] == delete.id
    (statement,) = started["dsl"].actions
    assert statement.action == "core.http_request"
    # The action reads the inputs of the run, and no result, when it runs
    assert statement.args == {
        "url": "https://example.com/${{ TRIGGER.inputs.db_instance_id }}"
    }
    assert started["payload"] == {"inputs": {"db_instance_id": "db-1"}, "result": None}
    assert started["correlation_id"] is None
    # A check lists as one and cannot be reverted or checked
    check_exec_id = response["wf_exec_id"]
    executions.runs[check_exec_id].status = WorkflowExecutionStatus.COMPLETED
    check_run = (check_exec_id, "run-1")
    state = (await service.revert_states([check_run]))[check_run]
    assert (state.is_check, state.has_revert, state.has_check) == (True, False, False)
    with pytest.raises(TracecatValidationError, match="cannot be reverted"):
        await _revert(service, executions, check_exec_id)
    with pytest.raises(TracecatValidationError, match="cannot be reverted or checked"):
        await _check(
            service,
            executions,
            delete,
            ResponseActionCheckRunCreate(wf_exec_id=check_exec_id),
        )

    # A check workflow starts with its args evaluated against the inputs,
    # and an empty RUN.result
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            check=ResponseActionCall(
                workflow_id=WorkflowUUID.new(restore.id),
                args={
                    "id": "${{ TRIGGER.db_instance_id }}",
                    "snapshot_id": FALLBACK,
                    "bare": "${{ RUN.result.final_snapshot_id }}",
                },
            )
        ),
    )
    params = ResponseActionCheckRunCreate(
        inputs={"db_instance_id": "db-1", "snapshot_id": "snap-in"}
    )
    await _check(service, executions, delete, params)
    assert executions.started[-1]["wf_id"] == restore.id
    assert executions.started[-1]["payload"] == {
        "id": "db-1",
        "snapshot_id": "snap-in",
        "bare": None,
    }

    await service.update_response_action(delete.id, ResponseActionUpdate(check=None))
    with pytest.raises(TracecatValidationError, match="no check"):
        await _check(service, executions, delete, params)


async def test_check_of_a_finished_run_reads_its_inputs_and_result(
    service: ResponseActionsService,
) -> None:
    delete, restore = await _delete_database(service)
    wf_exec_id = generate_exec_id(WorkflowUUID.new(delete.id))
    correlation_id = "case-task:" + str(uuid.uuid4())
    executions = _Executions(
        runs={wf_exec_id: _Execution(correlation_id=correlation_id)},
        inputs={"db_instance_id": "db-1", "case_id": "c", "task_id": "t"},
        result={"final_snapshot_id": "snap-1"},
    )
    run = (wf_exec_id, "run-1")
    state = (await service.revert_states([run]))[run]
    assert (state.has_check, state.has_revert) == (True, True)
    assert state.response_action_id == delete.id
    params = ResponseActionCheckRunCreate(wf_exec_id=wf_exec_id)

    # The saved check reads only TRIGGER, so the result is not loaded
    executions.result_expired = True
    check_exec_id = await _check(service, executions, delete, params)
    executions.result_expired = False

    (started,) = executions.started
    assert started["wf_id"] == delete.id
    assert started["payload"] == {"inputs": executions.inputs, "result": None}
    # The check is listed under the case task of the run it checks
    assert started["correlation_id"] == correlation_id
    check_run = (check_exec_id, "run-1")
    states = await service.revert_states([run, check_run])
    assert states[check_run].is_check
    # A check leaves the run to be checked again, and reverted
    assert (states[run].has_check, states[run].has_revert) == (True, True)
    assert states[run].reverted_by is None

    # An action check that reads the result gets it when it runs
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            check=ResponseActionCall(
                action_name="core.http_request",
                args={"url": "https://example.com/" + FALLBACK},
            )
        ),
    )
    await _check(service, executions, delete, params)
    (statement,) = executions.started[-1]["dsl"].actions
    assert statement.args == {
        "url": "https://example.com/${{ TRIGGER.result.final_snapshot_id"
        " || TRIGGER.inputs.snapshot_id }}"
    }
    assert executions.started[-1]["payload"] == {
        "inputs": executions.inputs,
        "result": {"final_snapshot_id": "snap-1"},
    }

    # A check workflow starts with its args evaluated against the run
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            check=ResponseActionCall(
                workflow_id=WorkflowUUID.new(restore.id),
                args={"id": "${{ TRIGGER.db_instance_id }}", "snapshot_id": FALLBACK},
            )
        ),
    )
    await _check(service, executions, delete, params)
    assert executions.started[-1]["wf_id"] == restore.id
    assert executions.started[-1]["payload"] == {
        "id": "db-1",
        "snapshot_id": "snap-1",
        "case_id": "c",
        "task_id": "t",
    }
    assert executions.started[-1]["correlation_id"] == correlation_id
    # With no args, it starts with the inputs of the run
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            check=ResponseActionCall(workflow_id=WorkflowUUID.new(restore.id))
        ),
    )
    await _check(service, executions, delete, params)
    assert executions.started[-1]["payload"] == executions.inputs
    # The run can still be reverted after its checks
    await _revert(service, executions, wf_exec_id)
    states = await service.revert_states([run])
    assert states[run].reverted_by is not None
    assert states[run].has_check


async def test_check_rejects_runs_it_cannot_check(
    service: ResponseActionsService,
) -> None:
    delete, _ = await _delete_database(service)
    other = await service.create_response_action(
        ResponseActionCreate(
            action_name="core.workflow.execute",
            ref="other",
            check=ResponseActionCall(action_name="core.http_request"),
        )
    )
    executions = _Executions(inputs={"db_instance_id": "db-1"})

    async def check(wf_exec_id: str) -> str:
        return await _check(
            service,
            executions,
            delete,
            ResponseActionCheckRunCreate(wf_exec_id=wf_exec_id),
        )

    # Not a response action's run, or a run that is not visible
    with pytest.raises(TracecatNotFoundError):
        await check(generate_exec_id(WorkflowUUID.new(uuid.uuid4())))
    with pytest.raises(TracecatNotFoundError):
        await check("not-an-execution-id")
    wf_exec_id = generate_exec_id(WorkflowUUID.new(delete.id))
    with pytest.raises(TracecatNotFoundError):
        await check(wf_exec_id)
    # A run of another response action
    other_exec_id = generate_exec_id(WorkflowUUID.new(other.id))
    executions.runs[other_exec_id] = _Execution()
    with pytest.raises(TracecatValidationError, match="not of this response action"):
        await check(other_exec_id)
    # A run that did not complete
    executions.runs[wf_exec_id] = _Execution(status=WorkflowExecutionStatus.RUNNING)
    with pytest.raises(TracecatValidationError, match="completed"):
        await check(wf_exec_id)
    # A revert of the run
    executions.runs[wf_exec_id].status = WorkflowExecutionStatus.COMPLETED
    executions.result = {"final_snapshot_id": "snap-1"}
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            revert=ResponseActionCall(action_name="core.http_request"),
            check=ResponseActionCall(
                action_name="core.http_request", args={"url": FALLBACK}
            ),
        ),
    )
    revert_exec_id = await _revert(service, executions, wf_exec_id)
    executions.runs[revert_exec_id].status = WorkflowExecutionStatus.COMPLETED
    started = len(executions.started)
    with pytest.raises(TracecatValidationError, match="cannot be reverted or checked"):
        await check(revert_exec_id)
    # Its result is gone from object storage
    executions.result_expired = True
    with pytest.raises(TracecatValidationError, match="no longer be read"):
        await check(wf_exec_id)
    assert len(executions.started) == started


def test_build_call_payload_returns_typed_agent_prompt() -> None:
    from tracecat.response_actions.calls import build_call_payload, call_args_of
    from tracecat.response_actions.types import BuiltCallPayload, ResponseActionTarget

    target = ResponseActionTarget(
        agent_preset_id=uuid.uuid4(),
        prompt="Verify ${{ TRIGGER.host }} with ${{ RUN.result.ticket }}",
    )
    call_args = call_args_of(target, ResponseActionCallKind.CHECK)
    built = build_call_payload(
        target,
        call_args,
        call=ResponseActionCallKind.CHECK,
        inputs={"host": "db-1"},
        result={"ticket": "INC-9"},
        keep_case_task=False,
    )
    assert isinstance(built, BuiltCallPayload)
    assert built.action_args is None
    assert (
        built.agent_prompt
        == "Verify ${{ TRIGGER.inputs.host }} with ${{ TRIGGER.result.ticket }}"
    )
    assert built.payload == {"inputs": {"host": "db-1"}, "result": {"ticket": "INC-9"}}


def test_append_response_outcome_preserves_isoformat_timestamps() -> None:
    from datetime import UTC, datetime
    from unittest.mock import MagicMock

    from tracecat.cases.enums import CaseEventType, ResponseActivityOutcome
    from tracecat.db.models import CaseEvent
    from tracecat.response_actions.case_events import _append_response_outcome

    action_id = uuid.uuid4()
    started = datetime(2026, 4, 1, 12, 0, 0, tzinfo=UTC)
    finished = datetime(2026, 4, 1, 12, 5, 0, tzinfo=UTC)
    dispatch = CaseEvent(
        workspace_id=uuid.uuid4(),
        case_id=uuid.uuid4(),
        type=CaseEventType.RESPONSE_ACTION_RUN,
        data={
            "response_action_id": str(action_id),
            "execution_id": "wf-exec-1",
            "extra_context": "keep-me",
        },
        created_at=started,
    )
    session = MagicMock()
    _append_response_outcome(
        session,
        dispatch,
        outcome=ResponseActivityOutcome.SUCCEEDED,
        observed_at=finished,
        run_id="run-1",
        started_at=started,
        finished_at=finished,
    )
    added: CaseEvent = session.add.call_args.args[0]
    assert added.data == {
        "response_action_id": str(action_id),
        "execution_id": "wf-exec-1",
        "extra_context": "keep-me",
        "run_id": "run-1",
        "outcome": "succeeded",
        "started_at": "2026-04-01T12:00:00+00:00",
        "finished_at": "2026-04-01T12:05:00+00:00",
    }
