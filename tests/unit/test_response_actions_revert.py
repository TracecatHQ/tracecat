import uuid
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import WorkflowExecutionStatus

from tracecat.auth.types import Role
from tracecat.db.models import ResponseAction, Workflow
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.pagination import PageParams
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.calls import (
    build_check_inputs,
    build_revert_action_call,
    build_revert_inputs,
    reads_run_result,
    validate_call_args,
)
from tracecat.response_actions.check_runs import start_check_run
from tracecat.response_actions.enums import ResponseActionCallKind
from tracecat.response_actions.revert_runs import start_revert_run
from tracecat.response_actions.schemas import (
    ResponseActionCall,
    ResponseActionCreate,
    ResponseActionRunCreate,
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
def test_revert_workflow_args_read_only_the_run(expression: str, message: str) -> None:
    validate_call_args(REVERT_ARGS, call=ResponseActionCallKind.REVERT, is_action=False)
    with pytest.raises(TracecatValidationError, match=message):
        validate_call_args(
            {"nested": [{"value": expression}]},
            call=ResponseActionCallKind.REVERT,
            is_action=False,
        )


def test_action_args_also_read_secrets_and_check_args_read_the_trigger() -> None:
    secret = {"token": "${{ SECRETS.aws.KEY }}", "region": "${{ VARS.aws.region }}"}
    validate_call_args(
        {**REVERT_ARGS, **secret}, call=ResponseActionCallKind.REVERT, is_action=True
    )
    trigger = {"db_instance_id": "${{ TRIGGER.db_instance_id }}"}
    validate_call_args(
        {**trigger, **secret}, call=ResponseActionCallKind.CHECK, is_action=True
    )
    validate_call_args(trigger, call=ResponseActionCallKind.CHECK, is_action=False)
    # No run exists when a check starts, and a revert has no trigger of its own
    with pytest.raises(TracecatValidationError, match="RUN"):
        validate_call_args(
            REVERT_ARGS, call=ResponseActionCallKind.CHECK, is_action=True
        )
    with pytest.raises(TracecatValidationError, match="TRIGGER"):
        validate_call_args(trigger, call=ResponseActionCallKind.REVERT, is_action=True)
    with pytest.raises(TracecatValidationError, match="ACTIONS"):
        validate_call_args(
            {"a": "${{ ACTIONS.step.result }}"},
            call=ResponseActionCallKind.CHECK,
            is_action=True,
        )


def test_a_revert_action_reads_the_run_when_it_runs() -> None:
    args, payload = build_revert_action_call(
        {
            "service_name": "rds",
            "params": {
                "DBInstanceIdentifier": "${{ RUN.inputs.db_instance_id }}",
                "DBSnapshotIdentifier": "${{ RUN.result.final_snapshot_id }}",
                "Tags": ["${{ FN.uppercase(RUN['inputs'].db_instance_id) }}"],
            },
            "token": "${{ SECRETS.aws.KEY }}",
            "note": "${{ 'RUN.inputs stays text' }} for ${{ RUN.inputs.db_instance_id }}",
        },
        inputs={"db_instance_id": "db-1"},
        # A value that looks like an expression stays data
        result={"final_snapshot_id": "${{ SECRETS.other.KEY }}"},
    )
    assert args == {
        "service_name": "rds",
        "params": {
            "DBInstanceIdentifier": "${{ TRIGGER.inputs.db_instance_id }}",
            "DBSnapshotIdentifier": "${{ TRIGGER.result.final_snapshot_id }}",
            "Tags": ["${{ FN.uppercase(TRIGGER['inputs'].db_instance_id) }}"],
        },
        "token": "${{ SECRETS.aws.KEY }}",
        "note": "${{ 'RUN.inputs stays text' }} for ${{ TRIGGER.inputs.db_instance_id }}",
    }
    assert payload == {
        "inputs": {"db_instance_id": "db-1"},
        "result": {"final_snapshot_id": "${{ SECRETS.other.KEY }}"},
    }
    with pytest.raises(TracecatValidationError, match="RUN.result.final_snapshot_id"):
        build_revert_action_call(
            REVERT_ARGS, inputs={"db_instance_id": "db-1"}, result=None
        )


def test_check_workflow_inputs_come_from_the_inputs_of_the_run() -> None:
    inputs = {"db_instance_id": "db-1", "region": "us-east-1"}
    assert build_check_inputs(None, inputs=inputs) == inputs
    assert build_check_inputs(
        {"id": "${{ TRIGGER.db_instance_id }}", "dry_run": True}, inputs=inputs
    ) == {"id": "db-1", "dry_run": True}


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
                args={"db_instance_id": "${{ RUN.inputs.db_instance_id }}"},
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


async def test_check_runs_the_check_without_the_run(
    service: ResponseActionsService,
) -> None:
    delete, restore = await _delete_database(service)
    executions = _Executions()
    params = ResponseActionRunCreate(inputs={"db_instance_id": "db-1"})

    response = await start_check_run(
        service, cast(WorkflowExecutionsService, executions), delete.ref, params
    )

    (started,) = executions.started
    assert started["wf_id"] == delete.id
    (statement,) = started["dsl"].actions
    assert statement.action == "core.http_request"
    assert started["payload"] == {"db_instance_id": "db-1"}
    # A check lists as one and cannot be reverted
    check_exec_id = response["wf_exec_id"]
    executions.runs[check_exec_id].status = WorkflowExecutionStatus.COMPLETED
    check_run = (check_exec_id, "run-1")
    state = (await service.revert_states([check_run]))[check_run]
    assert (state.is_check, state.has_revert) == (True, False)
    with pytest.raises(TracecatValidationError, match="cannot be reverted"):
        await _revert(service, executions, check_exec_id)

    # A check workflow starts with its args evaluated against the inputs
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            check=ResponseActionCall(
                workflow_id=WorkflowUUID.new(restore.id),
                args={"id": "${{ TRIGGER.db_instance_id }}"},
            )
        ),
    )
    await start_check_run(
        service, cast(WorkflowExecutionsService, executions), delete.id, params
    )
    assert executions.started[-1]["wf_id"] == restore.id
    assert executions.started[-1]["payload"] == {"id": "db-1"}

    await service.update_response_action(delete.id, ResponseActionUpdate(check=None))
    with pytest.raises(TracecatValidationError, match="no check"):
        await start_check_run(
            service, cast(WorkflowExecutionsService, executions), delete.id, params
        )
