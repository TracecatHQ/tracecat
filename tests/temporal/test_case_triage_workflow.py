import asyncio
import uuid
from datetime import timedelta

import pytest
from temporalio import activity, workflow
from temporalio.common import Priority, RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from tracecat import config
from tracecat.agent.backends.schemas import ChildAgentTurn
from tracecat.agent.worker import new_sandbox_runner
from tracecat.auth.types import Role
from tracecat.dsl._converter import get_data_converter
from tracecat.triage import dispatch as triage_dispatch
from tracecat.triage.agent import schemas
from tracecat.triage.agent.workflows import CaseTriageWorkflow
from tracecat.triage.enums import TriageStatus, TriageTrigger

pytestmark = pytest.mark.temporal

_TURN_WORKFLOW = "FakeTriageTurnWorkflow"
_EVENTS: list[str] = []
_SESSIONS: list[uuid.UUID] = []
_PROBLEMS: list[list[str] | None] = []
_REJECT_ANSWERS = False
_CHILD_WAITING = asyncio.Event()
_RELEASE_CHILD = asyncio.Event()


def _preparer(queue: str, *, fail_turn: bool = False):
    @activity.defn(name=schemas.PREPARE_TRIAGE_PASS_ACTIVITY)
    async def prepare(
        input: schemas.PrepareTriagePassInput,
    ) -> schemas.PrepareTriagePassResult:
        _EVENTS.append("prepare")
        _SESSIONS.append(input.session_id)
        _PROBLEMS.append(input.problems)
        return schemas.PrepareTriagePassResult(
            turn=ChildAgentTurn(
                backend_id="external",
                session_id=input.session_id,
                run_id=input.session_id,
                workflow_type=_TURN_WORKFLOW,
                workflow_id=f"triage-turn/{input.session_id}/{len(_SESSIONS)}",
                task_queue=queue,
                priority=Priority(priority_key=2, fairness_key="triage"),
                retry_policy=RetryPolicy(maximum_attempts=1),
                args={"fail": fail_turn},
            )
        )

    return prepare


@activity.defn(name=schemas.COMPLETE_TRIAGE_PASS_ACTIVITY)
async def complete(
    input: schemas.CompleteTriagePassInput,
) -> schemas.FinishTriagePassResult:
    _EVENTS.append("complete")
    if _REJECT_ANSWERS and input.correctable:
        # Still running: the answer goes back for one correction turn.
        return schemas.FinishTriagePassResult(
            status=TriageStatus.RUNNING.value, problems=["made no tool call 9"]
        )
    if _REJECT_ANSWERS:
        return schemas.FinishTriagePassResult(
            status=TriageStatus.FAILED.value, error="made no tool call 9"
        )
    return schemas.FinishTriagePassResult(status=TriageStatus.COMPLETED.value)


@activity.defn(name=schemas.FAIL_TRIAGE_PASS_ACTIVITY)
async def fail(input: schemas.FailTriagePassInput) -> schemas.FinishTriagePassResult:
    _EVENTS.append(f"fail:{input.prepared}:{input.error}")
    return schemas.FinishTriagePassResult(
        status=TriageStatus.FAILED.value, error=input.error
    )


@activity.defn(name="wait_for_triage_turn_release")
async def wait_for_release() -> None:
    _CHILD_WAITING.set()
    await _RELEASE_CHILD.wait()


@workflow.defn(name=_TURN_WORKFLOW)
class FakeTriageTurnWorkflow:
    @workflow.run
    async def run(self, args: dict[str, bool]) -> dict[str, str]:
        if args["fail"]:
            raise ApplicationError("agent turn exploded", non_retryable=True)
        await workflow.execute_activity(
            wait_for_release, start_to_close_timeout=timedelta(seconds=30)
        )
        return {"kind": "completed"}


def _reset() -> None:
    global _CHILD_WAITING, _RELEASE_CHILD, _REJECT_ANSWERS
    _EVENTS.clear()
    _SESSIONS.clear()
    _PROBLEMS.clear()
    _REJECT_ANSWERS = False
    _CHILD_WAITING = asyncio.Event()
    _RELEASE_CHILD = asyncio.Event()


@pytest.mark.anyio
async def test_triggers_during_a_run_coalesce_into_one_more_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset()
    case_id = uuid.uuid4()
    queue = f"case-triage-{case_id}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_QUEUE", queue)
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )

    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=get_data_converter()
    ) as env:

        async def client() -> object:
            return env.client

        monkeypatch.setattr(triage_dispatch, "get_temporal_client", client)
        async with Worker(
            env.client,
            task_queue=queue,
            activities=[_preparer(queue), complete, fail, wait_for_release],
            workflows=[CaseTriageWorkflow, FakeTriageTurnWorkflow],
            workflow_runner=new_sandbox_runner(),
        ):
            await triage_dispatch.dispatch_triage(
                role, case_id, TriageTrigger.CASE_CREATED
            )
            await asyncio.wait_for(_CHILD_WAITING.wait(), timeout=30)
            for trigger in (
                TriageTrigger.PAYLOAD_CHANGED,
                TriageTrigger.ANALYST_HYPOTHESIS,
                TriageTrigger.PAYLOAD_CHANGED,
            ):
                await triage_dispatch.dispatch_triage(role, case_id, trigger)
            assert _EVENTS == ["prepare"]
            _RELEASE_CHILD.set()
            handle = env.client.get_workflow_handle(
                schemas.case_triage_workflow_id(case_id)
            )
            result = await handle.result()

    assert result == {"passes": 2, "failed_passes": 0}
    assert _EVENTS == ["prepare", "complete", "prepare", "complete"]
    assert len(set(_SESSIONS)) == 2


@pytest.mark.anyio
async def test_failed_turn_is_recorded_and_the_workflow_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset()
    case_id = uuid.uuid4()
    queue = f"case-triage-{case_id}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_QUEUE", queue)
    role = Role(type="service", service_id="tracecat-api")

    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=get_data_converter()
    ) as env:
        async with Worker(
            env.client,
            task_queue=queue,
            activities=[_preparer(queue, fail_turn=True), complete, fail],
            workflows=[CaseTriageWorkflow, FakeTriageTurnWorkflow],
            workflow_runner=new_sandbox_runner(),
        ):
            result = await env.client.execute_workflow(
                CaseTriageWorkflow.run,
                schemas.CaseTriageWorkflowInput(role=role, case_id=case_id),
                id=schemas.case_triage_workflow_id(case_id),
                task_queue=queue,
            )

    assert result.passes == 1 and result.failed_passes == 1
    assert _EVENTS == ["prepare", "fail:True:agent turn exploded"]


@pytest.mark.anyio
async def test_rejected_answer_gets_one_correction_turn_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global _REJECT_ANSWERS
    _reset()
    _REJECT_ANSWERS = True
    _RELEASE_CHILD.set()
    case_id = uuid.uuid4()
    queue = f"case-triage-{case_id}"
    monkeypatch.setattr(config, "TRACECAT__AGENT_QUEUE", queue)
    role = Role(type="service", service_id="tracecat-api")

    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=get_data_converter()
    ) as env:
        async with Worker(
            env.client,
            task_queue=queue,
            activities=[_preparer(queue), complete, fail, wait_for_release],
            workflows=[CaseTriageWorkflow, FakeTriageTurnWorkflow],
            workflow_runner=new_sandbox_runner(),
        ):
            result = await env.client.execute_workflow(
                CaseTriageWorkflow.run,
                schemas.CaseTriageWorkflowInput(role=role, case_id=case_id),
                id=schemas.case_triage_workflow_id(case_id),
                task_queue=queue,
            )

    assert result.passes == 1 and result.failed_passes == 1
    # Two turns on one session; the second is told what was wrong.
    assert _EVENTS == ["prepare", "complete", "prepare", "complete"]
    assert len(set(_SESSIONS)) == 1
    assert _PROBLEMS == [None, ["made no tool call 9"]]
