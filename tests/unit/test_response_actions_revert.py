import uuid
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import WorkflowExecutionStatus

from tracecat.auth.types import Role
from tracecat.db.models import ResponseAction
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.revert import (
    build_revert_inputs,
    reads_run_result,
    validate_revert_args,
)
from tracecat.response_actions.revert_runs import start_revert_run
from tracecat.response_actions.schemas import ResponseActionCreate, ResponseActionUpdate
from tracecat.response_actions.service import ResponseActionsService
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.executions.service import (
    WorkflowExecutionNotFoundError,
    WorkflowExecutionsService,
)

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

ACTION_NAME = "core.transform.reshape"
REVERT_ARGS = {
    "db_instance_id": "${{ RUN.inputs.db_instance_id }}",
    "snapshot_id": "${{ RUN.result.final_snapshot_id }}",
}


def test_revert_args_read_the_run_inputs_and_result() -> None:
    assert build_revert_inputs(
        {**REVERT_ARGS, "note": "from ${{ FN.uppercase(RUN.inputs.db_instance_id) }}"},
        inputs={"db_instance_id": "db-1"},
        result={"final_snapshot_id": "snap-1"},
    ) == {"db_instance_id": "db-1", "snapshot_id": "snap-1", "note": "from DB-1"}


@pytest.mark.parametrize(
    ("expression", "reads_result"),
    [
        ("${{ RUN.inputs.db_instance_id }}", False),
        ("${{ RUN.inputs }}", False),
        ("${{ RUN.result.final_snapshot_id }}", True),
        ('${{ RUN["result"].final_snapshot_id }}', True),
        ("${{ RUN.inputs.a + RUN.result.b }}", True),
    ],
)
def test_revert_args_that_read_the_result_are_detected(
    expression: str, reads_result: bool
) -> None:
    assert reads_run_result({"value": expression}) is reads_result
    assert not reads_run_result(None)


def test_without_revert_args_a_revert_gets_the_run_inputs() -> None:
    inputs = {"host_id": "host-1"}
    assert build_revert_inputs(None, inputs=inputs, result=None) == inputs
    assert build_revert_inputs({}, inputs=inputs, result=None) == inputs


@pytest.mark.parametrize("result", [None, {"other": 1}, "text"])
def test_a_run_without_what_revert_args_read_is_rejected(result: Any) -> None:
    with pytest.raises(TracecatValidationError, match="RUN.result.final_snapshot_id"):
        build_revert_inputs(
            REVERT_ARGS, inputs={"db_instance_id": "db-1"}, result=result
        )


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("${{ SECRETS.aws.KEY }}", "SECRETS"),
        ("${{ FN.add(TRIGGER.count, 1) }}", "TRIGGER"),
        ("${{ ACTIONS.step.result }}", "ACTIONS"),
        ("${{ VARS.aws.region }}", "VARS"),
        ("${{ RUN. }}", "Invalid expression"),
    ],
)
def test_revert_args_read_only_the_run(expression: str, message: str) -> None:
    validate_revert_args(REVERT_ARGS)
    with pytest.raises(TracecatValidationError, match=message):
        validate_revert_args({"nested": [{"value": expression}]})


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

    monkeypatch.setattr(service, "_resolve_lock", resolve_lock)
    return service


async def _pair(
    service: ResponseActionsService, revert_args: dict[str, Any] | None = REVERT_ARGS
) -> tuple[ResponseAction, ResponseAction]:
    restore = await service.create_response_action(
        ResponseActionCreate(action_name="core.http_request", ref="restore_database")
    )
    delete = await service.create_response_action(
        ResponseActionCreate(
            action_name=ACTION_NAME,
            ref="delete_database",
            revert_action="restore_database",
            revert_args=revert_args,
        )
    )
    return delete, restore


async def test_revert_args_are_saved_validated_and_cleared(
    service: ResponseActionsService,
) -> None:
    delete, _ = await _pair(service)
    read = (await service.to_read([delete]))[0]
    assert read.revert_args == REVERT_ARGS

    with pytest.raises(TracecatValidationError, match="SECRETS"):
        await service.update_response_action(
            delete.id, ResponseActionUpdate(revert_args={"a": "${{ SECRETS.a.B }}"})
        )
    # Revert args need a revert action, and go when it goes
    with pytest.raises(TracecatValidationError, match="need a revert action"):
        await service.create_response_action(
            ResponseActionCreate(
                action_name="core.workflow.execute",
                ref="alone",
                revert_args=REVERT_ARGS,
            )
        )
    delete = await service.update_response_action(
        delete.id, ResponseActionUpdate(revert_action=None)
    )
    assert delete.revert_args is None
    with pytest.raises(TracecatValidationError, match="need a revert action"):
        await service.update_response_action(
            delete.id, ResponseActionUpdate(revert_args=REVERT_ARGS)
        )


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
        wf_exec_id = generate_exec_id(kwargs["wf_id"])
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


async def test_revert_runs_the_revert_action_once(
    service: ResponseActionsService,
) -> None:
    delete, restore = await _pair(service)
    wf_exec_id = generate_exec_id(WorkflowUUID.new(delete.id))
    executions = _Executions(
        runs={wf_exec_id: _Execution(correlation_id="case-task:" + str(uuid.uuid4()))},
        inputs={"db_instance_id": "db-1", "case_id": "c", "task_id": "t"},
        result={"final_snapshot_id": "snap-1"},
    )
    run, reset_run = (wf_exec_id, "run-1"), (wf_exec_id, "run-2")
    assert (await service.revert_states([run]))[run].has_revert_action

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
    assert not states[revert_run_key].has_revert_action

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
    delete, restore = await _pair(service)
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

    # The response action has no revert action
    restore_exec_id = generate_exec_id(WorkflowUUID.new(restore.id))
    executions.runs[restore_exec_id] = _Execution()
    with pytest.raises(TracecatValidationError, match="no revert action"):
        await _revert(service, executions, restore_exec_id)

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
            revert_args={"db_instance_id": "${{ RUN.inputs.db_instance_id }}"}
        ),
    )
    await _revert(service, executions, wf_exec_id)
    assert executions.started[0]["payload"] == {"db_instance_id": "db-1"}
