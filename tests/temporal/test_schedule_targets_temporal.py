"""Schedules with several targets, against a real Temporal server.

- The action switch: a schedule's action goes to the starter workflow and
  back, and the action it comes back to is the one ``create_schedule`` makes.
- An own-workflow-only schedule fires ``DSLWorkflow`` as it always has.
- A schedule on the starter: one fire runs the starter on the background
  queue, which starts each target once with a fixed ID linked to the trigger;
  the runs list finds them.

No DSL worker runs, so the target runs stay open; the agent start is recorded
instead of run.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncGenerator, Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.api.common.v1 import Payloads
from temporalio.client import (
    Client,
    ScheduleActionStartWorkflow,
    WorkflowExecutionStatus,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from tracecat import config
from tracecat.auth.types import Role
from tracecat.background.sandbox import new_sandbox_runner
from tracecat.db.models import (
    AgentPreset,
    Schedule,
    TriggerBinding,
    Workflow,
    WorkflowDefinition,
    Workspace,
)
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.common import DSLInput, DSLRunArgs
from tracecat.identifiers.schedules import ScheduleUUID
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import CursorPaginationParams
from tracecat.triggers.enums import TriggerKind, TriggerStatus, TriggerTargetType
from tracecat.triggers.runs.service import TriggerRunsService
from tracecat.triggers.schemas import ScheduleTriggerConfig, TriggerCreate
from tracecat.triggers.service import TriggersService
from tracecat.triggers.start import trigger_exec_id
from tracecat.workflow.executions import service as executions_service
from tracecat.workflow.executions.common import extract_first
from tracecat.workflow.executions.enums import TemporalSearchAttr
from tracecat.workflow.schedules import bridge, starter
from tracecat.workflow.schedules.schemas import ScheduleTriggerArgs, ScheduleUpdate

pytestmark = [
    pytest.mark.temporal,
    pytest.mark.integration,
    pytest.mark.anyio,
    pytest.mark.usefixtures("db"),
]


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[a.key for a in TemporalSearchAttr],
        dev_server_log_level="error",
    ) as environment:
        yield environment


@pytest.fixture
def agent_starts() -> list[dict[str, Any]]:
    return []


@pytest.fixture
def closed() -> SimpleNamespace:
    """Whether the starter's session is closed (set by ``wired``)."""
    return SimpleNamespace(active=False)


@pytest.fixture
def wired(
    env: WorkflowEnvironment,
    session: AsyncSession,
    agent_starts: list[dict[str, Any]],
    closed: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Client]:
    """Point the bridge, the starts and the runs list at ``env``.

    The starter's activity reads through the test's session; bridge calls the
    services queue after commit are left out, so each test drives the bridge
    itself.
    """

    @contextlib.asynccontextmanager
    async def _session() -> AsyncGenerator[AsyncSession]:
        # The activity reads everything, closes its session, then starts the
        # targets. Any database use after that fails the test.
        closed.active = False
        try:
            yield session
        finally:
            closed.active = True

    def _guard(name: str) -> None:
        real = getattr(session, name)

        async def _checked(*args: Any, **kwargs: Any) -> Any:
            assert not closed.active, f"session.{name} used after it was closed"
            return await real(*args, **kwargs)

        monkeypatch.setattr(session, name, _checked)

    for name in ("execute", "scalar", "scalars", "flush", "commit", "get"):
        _guard(name)

    async def _agent(_: Any, **kwargs: Any) -> str:
        agent_starts.append(kwargs)
        return "started"

    @contextlib.asynccontextmanager
    async def _sessions(*, role: Role) -> AsyncGenerator[Any]:
        del role
        yield object()

    client = AsyncMock(return_value=env.client)
    monkeypatch.setattr(executions_service, "get_temporal_client", client)
    monkeypatch.setattr(bridge, "get_temporal_client", client)
    monkeypatch.setattr("tracecat.triggers.runs.service.get_temporal_client", client)
    monkeypatch.setattr(
        starter, "get_async_session_bypass_rls_context_manager", _session
    )
    monkeypatch.setattr(starter, "start_agent_target", _agent)
    monkeypatch.setattr(starter.AgentSessionService, "with_session", _sessions)
    monkeypatch.setattr(starter, "is_org_entitled", AsyncMock(return_value=True))
    monkeypatch.setattr(starter, "get_temporal_client", client)
    with patch(
        "tracecat.workflow.schedules.service.AfterCommitQueue.of"
    ) as after_commit:
        after_commit.return_value.add = lambda _: None
        yield env.client


def _definition(title: str) -> dict[str, Any]:
    dsl = DSLInput.model_validate(
        {
            "title": title,
            "description": "",
            "entrypoint": {"ref": "start"},
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                }
            ],
        }
    )
    return dsl.model_dump(exclude_unset=True)


async def _workflow(
    session: AsyncSession, workspace_id: uuid.UUID, title: str
) -> uuid.UUID:
    workflow = Workflow(
        workspace_id=workspace_id, title=title, description="", version=1
    )
    session.add(workflow)
    await session.flush()
    session.add(
        WorkflowDefinition(
            workspace_id=workspace_id,
            workflow_id=workflow.id,
            version=1,
            content=_definition(title),
        )
    )
    await session.commit()
    return workflow.id


async def _schedule(
    session: AsyncSession, svc_role: Role, workspace: Workspace
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A schedule trigger on its own workflow; the Temporal schedule made here.

    Returns the trigger ID, the schedule ID and the own workflow's ID.
    """
    own = await _workflow(session, workspace.id, "Nightly")
    triggers = TriggersService(session, svc_role)
    created = await triggers.create_trigger(
        TriggerCreate(
            name="Nightly schedule",
            status=TriggerStatus.ONLINE,
            config=ScheduleTriggerConfig(
                kind=TriggerKind.SCHEDULE,
                workflow_id=WorkflowUUID.new(own),
                every=timedelta(hours=1),
                inputs={"region": "eu"},
            ),
        )
    )
    trigger_id = created.id
    schedule = await session.scalar(
        select(Schedule).where(Schedule.trigger_id == trigger_id)
    )
    assert schedule is not None
    await bridge.create_schedule(
        workflow_id=WorkflowUUID.new(own),
        schedule_id=schedule.id,
        role=svc_role.model_copy(
            update={
                "type": "service",
                "service_id": "tracecat-schedule-runner",
                "user_id": None,
            }
        ),
        every=timedelta(hours=1),
        timeout=30,
    )
    return trigger_id, schedule.id, own


async def _action(
    client: Client, schedule_id: uuid.UUID
) -> ScheduleActionStartWorkflow:
    handle = client.get_schedule_handle(ScheduleUUID.new(schedule_id).to_legacy())
    action = (await handle.describe()).schedule.action
    assert isinstance(action, ScheduleActionStartWorkflow)
    return action


async def _args(action: ScheduleActionStartWorkflow) -> Any:
    return await extract_first(Payloads(payloads=[action.args[0]]))


async def test_the_action_switches_to_the_starter_and_back_unchanged(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace, wired: Client
) -> None:
    _, schedule_id, own = await _schedule(session, svc_role, svc_workspace)
    original = await _action(wired, schedule_id)
    assert original.workflow == "DSLWorkflow"
    original_args = DSLRunArgs.model_validate(await _args(original))

    await bridge.use_starter_action(schedule_id)
    await bridge.use_starter_action(schedule_id)  # already there: no change
    on_starter = await _action(wired, schedule_id)
    assert on_starter.workflow == bridge.SCHEDULE_TRIGGER_WORKFLOW
    assert on_starter.task_queue == config.TRACECAT__BACKGROUND_QUEUE
    assert on_starter.execution_timeout == bridge.STARTER_EXECUTION_TIMEOUT
    assert on_starter.typed_search_attributes.search_attributes == []
    assert on_starter.priority == original.priority
    starter_args = ScheduleTriggerArgs.model_validate(await _args(on_starter))
    assert starter_args.role == original_args.role
    assert starter_args.schedule_id == schedule_id

    # A settings update on the starter changes the spec and state only.
    await bridge.update_schedule(
        schedule_id, ScheduleUpdate(status="offline", timeout=99, inputs={"a": 1})
    )
    handle = wired.get_schedule_handle(ScheduleUUID.new(schedule_id).to_legacy())
    assert (await handle.describe()).schedule.state.paused
    assert (
        await _action(wired, schedule_id)
    ).workflow == bridge.SCHEDULE_TRIGGER_WORKFLOW

    await bridge.use_workflow_action(schedule_id, WorkflowUUID.new(own), timeout=30)
    back = await _action(wired, schedule_id)
    assert back.workflow == original.workflow
    assert back.id == original.id
    assert back.task_queue == original.task_queue
    assert back.execution_timeout == original.execution_timeout
    assert back.task_timeout == original.task_timeout
    assert back.priority == original.priority
    assert (
        back.typed_search_attributes.search_attributes
        == original.typed_search_attributes.search_attributes
    )
    assert DSLRunArgs.model_validate(await _args(back)) == original_args


async def _wait_closed(client: Client, query: str) -> list[Any]:
    for _ in range(100):
        found = [e async for e in client.list_workflows(query)]
        if found and all(e.status != WorkflowExecutionStatus.RUNNING for e in found):
            return found
        await asyncio.sleep(0.2)
    raise AssertionError(f"No closed workflow for {query}")


async def _described(client: Client, wf_exec_id: str) -> dict[str, Any]:
    for _ in range(50):
        with contextlib.suppress(Exception):
            description = await client.get_workflow_handle(wf_exec_id).describe()
            return {
                pair.key.name: pair.value
                for pair in description.typed_search_attributes.search_attributes
            } | {"_type": description.workflow_type}
        await asyncio.sleep(0.2)
    raise AssertionError(f"No run {wf_exec_id}")


async def test_an_own_workflow_only_schedule_fires_dsl_workflow_directly(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace, wired: Client
) -> None:
    _, schedule_id, own = await _schedule(session, svc_role, svc_workspace)
    temporal_id = ScheduleUUID.new(schedule_id).to_legacy()

    await wired.get_schedule_handle(temporal_id).trigger()

    runs: list[Any] = []
    for _ in range(50):
        runs = [
            e
            async for e in wired.list_workflows(
                f"TemporalScheduledById = '{temporal_id}'"
            )
        ]
        if runs:
            break
        await asyncio.sleep(0.2)
    [run] = runs
    assert run.workflow_type == "DSLWorkflow"
    assert run.id.startswith(f"{WorkflowUUID.new(own).short()}/{temporal_id}")
    assert not [
        e
        async for e in wired.list_workflows(
            f"WorkflowType = '{bridge.SCHEDULE_TRIGGER_WORKFLOW}'"
        )
    ]


async def test_a_fire_on_the_starter_starts_each_target_once(
    session: AsyncSession,
    svc_role: Role,
    svc_workspace: Workspace,
    wired: Client,
    agent_starts: list[dict[str, Any]],
    closed: SimpleNamespace,
) -> None:
    trigger_id, schedule_id, own = await _schedule(session, svc_role, svc_workspace)
    other = await _workflow(session, svc_workspace.id, "Report")
    preset = AgentPreset(
        workspace_id=svc_workspace.id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    session.add(preset)
    await session.flush()
    session.add_all(
        [
            TriggerBinding(
                workspace_id=svc_workspace.id,
                trigger_id=trigger_id,
                target_type=TriggerTargetType.WORKFLOW.value,
                workflow_id=other,
            ),
            TriggerBinding(
                workspace_id=svc_workspace.id,
                trigger_id=trigger_id,
                target_type=TriggerTargetType.AGENT.value,
                agent_preset_id=preset.id,
                instruction="Summarize the night",
            ),
        ]
    )
    await session.commit()
    bindings = dict(
        (
            await session.execute(
                select(TriggerBinding.workflow_id, TriggerBinding.id).where(
                    TriggerBinding.trigger_id == trigger_id,
                    TriggerBinding.target_type == TriggerTargetType.WORKFLOW.value,
                )
            )
        )
        .tuples()
        .all()
    )
    await bridge.use_starter_action(schedule_id)
    temporal_id = ScheduleUUID.new(schedule_id).to_legacy()

    async with Worker(
        wired,
        task_queue=config.TRACECAT__BACKGROUND_QUEUE,
        workflows=[starter.ScheduleTriggerWorkflow],
        activities=[starter.start_schedule_targets],
        workflow_runner=new_sandbox_runner(),
    ):
        await wired.get_schedule_handle(temporal_id).trigger()
        [fire] = await _wait_closed(
            wired, f"WorkflowType = '{bridge.SCHEDULE_TRIGGER_WORKFLOW}'"
        )
    assert fire.status == WorkflowExecutionStatus.COMPLETED
    history = await wired.get_workflow_handle(
        fire.id, run_id=fire.run_id
    ).fetch_history()
    scheduled = [
        e
        for e in history.events
        if e.HasField("activity_task_scheduled_event_attributes")
    ]
    assert len(scheduled) == 1  # one activity per fire

    [agent] = agent_starts
    key = agent["occurrence_key"]
    for workflow_id in (own, other):
        attrs = await _described(
            wired, trigger_exec_id(bindings[workflow_id], key, workflow_id)
        )
        assert attrs["_type"] == "DSLWorkflow"
        assert attrs[TemporalSearchAttr.TRIGGER_ID.value] == str(trigger_id)
        assert attrs[TemporalSearchAttr.TRIGGER_TYPE.value] == "scheduled"

    # The fire's target starts used no database session after its reads.
    closed.active = False
    # The runs list reads both attributes: these runs carry the trigger ID.
    page = await TriggerRunsService(session, svc_role).list_runs(
        trigger_id, CursorPaginationParams(limit=10)
    )
    for _ in range(50):
        if len(page.items) >= 2:
            break
        await asyncio.sleep(0.2)
        page = await TriggerRunsService(session, svc_role).list_runs(
            trigger_id, CursorPaginationParams(limit=10)
        )
    assert {str(item.workflow_id) for item in page.items} == {
        str(WorkflowUUID.new(own)),
        str(WorkflowUUID.new(other)),
    }

    # The same fire again (a retried activity): nothing new starts.
    await starter.start_schedule_targets(
        starter.StartScheduleTargetsInput(
            role=svc_role,
            schedule_id=ScheduleUUID.new(schedule_id),
            scheduled_at=agent["occurrence_key"],
        )
    )
    for workflow_id in (own, other):
        wf_exec_id = trigger_exec_id(bindings[workflow_id], key, workflow_id)
        runs = [e async for e in wired.list_workflows(f"WorkflowId = '{wf_exec_id}'")]
        assert len(runs) == 1
