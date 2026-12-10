"""Response actions that run, check or revert with an agent."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import WorkflowExecutionStatus
from temporalio.exceptions import WorkflowAlreadyStartedError

from tests.unit.test_response_actions_revert import _Execution, _Executions
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseTaskCreate
from tracecat.cases.service import CasesService, CaseTasksService
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    CaseAgentSessionInteraction,
    ResponseAction,
    User,
)
from tracecat.dsl.enums import PlatformAction
from tracecat.exceptions import TracecatConflictError, TracecatValidationError
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.pagination import PageParams
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.check_runs import (
    build_run_inputs,
    start_check_run,
    start_run,
)
from tracecat.response_actions.enums import ResponseActionKind
from tracecat.response_actions.revert_runs import start_revert_run
from tracecat.response_actions.schemas import (
    ResponseActionCall,
    ResponseActionCheckRunCreate,
    ResponseActionCreate,
    ResponseActionRunCreate,
    ResponseActionUpdate,
)
from tracecat.response_actions.service import ResponseActionsService
from tracecat.workflow.executions.correlation import build_case_task_correlation_id
from tracecat.workflow.executions.service import WorkflowExecutionsService

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]

RUN_PROMPT = "Delete ${{ TRIGGER.db_instance_id }} after a final snapshot."
CHECK_PROMPT = (
    "Confirm ${{ TRIGGER.db_instance_id }} exists, or its snapshot"
    " ${{ RUN.result.output.snapshot || 'to come' }}."
)
REVERT_PROMPT = (
    "Restore ${{ TRIGGER.db_instance_id }} from ${{ RUN.result.output.snapshot }}."
)


@pytest.fixture
async def service(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> ResponseActionsService:
    # An agent's session is created by the user who starts the run
    session.add(
        User(
            id=svc_role.user_id,
            email=f"analyst-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="hashed",
            role=UserRole.BASIC,
            is_active=True,
            is_superuser=False,
            is_verified=True,
        )
    )
    await session.flush()
    service = ResponseActionsService(session=session, role=svc_role)

    async def resolve_lock(action_name: str) -> RegistryLock:
        return RegistryLock(
            origins={"tracecat_registry": "test"},
            actions={action_name: "tracecat_registry"},
        )

    monkeypatch.setattr(service, "_resolve_lock", resolve_lock)
    return service


async def _agent(service: ResponseActionsService, slug: str) -> AgentPreset:
    agent = AgentPreset(
        workspace_id=service.workspace_id,
        name=slug.replace("-", " ").capitalize(),
        slug=slug,
        model_name="test-model",
        model_provider="openai",
    )
    service.session.add(agent)
    await service.session.flush()
    return agent


async def _delete_database(service: ResponseActionsService) -> ResponseAction:
    """A response action that one agent runs, checks and reverts."""
    await _agent(service, "rds-operator")
    return await service.create_response_action(
        ResponseActionCreate(
            agent="rds-operator",
            prompt=RUN_PROMPT,
            ref="delete_database",
            check=ResponseActionCall(agent="rds-operator", prompt=CHECK_PROMPT),
            revert=ResponseActionCall(agent="rds-operator", prompt=REVERT_PROMPT),
        )
    )


def _step(started: dict[str, Any]) -> Any:
    (statement,) = started["dsl"].actions
    assert statement.action == PlatformAction.AI_PRESET_AGENT.value
    return statement


async def test_agent_targets_are_saved_read_and_filtered(
    service: ResponseActionsService,
) -> None:
    delete = await _delete_database(service)
    agent = await service.session.scalar(
        select(AgentPreset).where(AgentPreset.slug == "rds-operator")
    )
    assert agent is not None

    assert delete.kind == ResponseActionKind.AGENT.value
    assert (delete.agent_preset_id, delete.prompt) == (agent.id, RUN_PROMPT)
    assert delete.check_agent_preset_id == delete.revert_agent_preset_id == agent.id
    read = (await service.to_read([delete]))[0]
    assert (read.agent, read.agent_name, read.prompt) == (
        "rds-operator",
        "Rds operator",
        RUN_PROMPT,
    )
    assert read.title == "Rds operator"
    assert read.revertible and read.available
    assert read.revert is not None and read.check is not None
    assert (read.revert.agent, read.revert.prompt) == ("rds-operator", REVERT_PROMPT)
    assert (read.check.agent, read.check.prompt) == ("rds-operator", CHECK_PROMPT)

    await service.create_response_action(
        ResponseActionCreate(action_name="core.http_request", ref="plain")
    )
    agents = await service.list_response_actions(
        page=PageParams(limit=10), kind=ResponseActionKind.AGENT
    )
    assert [item.ref for item in agents.items] == ["delete_database"]


async def test_agent_targets_are_validated(service: ResponseActionsService) -> None:
    delete = await _delete_database(service)

    with pytest.raises(ValueError, match="exactly one"):
        ResponseActionCreate(agent="rds-operator", action_name="core.http_request")
    with pytest.raises(ValueError, match="needs a prompt"):
        ResponseActionCreate(agent="rds-operator")
    with pytest.raises(ValueError, match="not args"):
        ResponseActionCall(agent="rds-operator", prompt="Do it", args={"a": 1})
    with pytest.raises(ValueError, match="agent only"):
        ResponseActionCall(action_name="core.http_request", prompt="Do it")
    with pytest.raises(TracecatValidationError, match="not found"):
        await service.create_response_action(
            ResponseActionCreate(agent="missing", prompt="Do it")
        )
    # A prompt goes to a model, so it reads only the context of its call
    with pytest.raises(TracecatValidationError, match="SECRETS"):
        await service.create_response_action(
            ResponseActionCreate(
                agent="rds-operator", prompt="Use ${{ SECRETS.aws.KEY }}", ref="leak"
            )
        )
    # The run's own prompt has no finished run to read
    with pytest.raises(TracecatValidationError, match="RUN"):
        await service.create_response_action(
            ResponseActionCreate(agent="rds-operator", prompt=REVERT_PROMPT, ref="run")
        )
    # A check and a revert read the same contexts: the inputs are in TRIGGER
    for slot in ("check", "revert"):
        with pytest.raises(TracecatValidationError, match="from TRIGGER"):
            await service.update_response_action(
                delete.id,
                ResponseActionUpdate.model_validate(
                    {
                        slot: {
                            "agent": "rds-operator",
                            "prompt": "Restore ${{ RUN.inputs.db_instance_id }}.",
                        }
                    }
                ),
            )
        with pytest.raises(TracecatValidationError, match="SECRETS"):
            await service.update_response_action(
                delete.id,
                ResponseActionUpdate.model_validate(
                    {
                        slot: {
                            "agent": "rds-operator",
                            "prompt": "Use ${{ SECRETS.aws.KEY }}",
                        }
                    }
                ),
            )
        # Either prompt suits either slot
        prompt = CHECK_PROMPT if slot == "revert" else REVERT_PROMPT
        await service.update_response_action(
            delete.id,
            ResponseActionUpdate.model_validate(
                {slot: {"agent": "rds-operator", "prompt": prompt}}
            ),
        )


async def test_agent_and_prompt_are_edited_and_calls_replaced(
    service: ResponseActionsService,
) -> None:
    delete = await _delete_database(service)
    other = await _agent(service, "dba")

    await service.update_response_action(
        delete.id, ResponseActionUpdate(agent="dba", prompt="Drop it.")
    )
    assert (delete.agent_preset_id, delete.prompt) == (other.id, "Drop it.")
    await service.update_response_action(delete.id, ResponseActionUpdate(prompt="Go."))
    assert (delete.agent_preset_id, delete.prompt) == (other.id, "Go.")

    # A new call replaces the whole call, whatever it ran before
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            revert=ResponseActionCall(action_name="core.http_request"),
        ),
    )
    assert (delete.revert_agent_preset_id, delete.revert_prompt) == (None, None)
    assert delete.revert_action_name == "core.http_request"
    await service.update_response_action(
        delete.id,
        ResponseActionUpdate(
            revert=ResponseActionCall(agent="dba", prompt=REVERT_PROMPT)
        ),
    )
    assert delete.revert_action_name is None
    assert (delete.revert_agent_preset_id, delete.revert_prompt) == (
        other.id,
        REVERT_PROMPT,
    )
    await service.update_response_action(
        delete.id, ResponseActionUpdate(revert=None, check=None)
    )
    assert (delete.revert_agent_preset_id, delete.check_agent_preset_id) == (None, None)

    # Only a response action that runs an agent has an agent to edit
    plain = await service.create_response_action(
        ResponseActionCreate(action_name="core.http_request", ref="plain")
    )
    with pytest.raises(TracecatValidationError):
        await service.update_response_action(
            plain.id, ResponseActionUpdate(agent="dba", prompt="Go.")
        )


async def test_an_agent_runs_as_one_step_in_a_session_listed_under_the_case(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    delete = await _delete_database(service)
    case = await CasesService(session=session, role=svc_role).create_case(
        CaseCreate(
            summary="Database exposed",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.MEDIUM,
        )
    )

    target = await service.build_run_target(delete, case_id=case.id)

    assert target.wf_id == WorkflowUUID.new(delete.id)
    (statement,) = target.dsl.actions
    assert statement.action == PlatformAction.AI_PRESET_AGENT.value
    assert target.agent_session_id is not None
    # The prompt is evaluated against the run's inputs when the step runs
    assert statement.args == {
        "preset": "rds-operator",
        "user_prompt": RUN_PROMPT,
        "session_id": str(target.agent_session_id),
    }
    # The run returns what the step returned: the whole agent output
    assert target.dsl.returns == f"${{{{ ACTIONS.{statement.ref}.result }}}}"
    agent_session = await session.scalar(
        select(AgentSession).where(AgentSession.id == target.agent_session_id)
    )
    assert agent_session is not None
    assert (agent_session.entity_id, agent_session.agent_preset_id) == (
        delete.id,
        delete.agent_preset_id,
    )
    linked = await session.scalars(
        select(CaseAgentSessionInteraction.agent_session_id).where(
            CaseAgentSessionInteraction.case_id == case.id
        )
    )
    assert linked.all() == [target.agent_session_id]


async def test_a_run_from_a_case_task_starts_on_the_task_in_its_session(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    delete = await _delete_database(service)
    case = await CasesService(session=session, role=svc_role).create_case(
        CaseCreate(
            summary="Database exposed",
            description="",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.MEDIUM,
        )
    )
    task = await CaseTasksService(session, svc_role).create_task(
        case.id,
        CaseTaskCreate(
            title="Delete the database",
            response_action_id=delete.id,
            default_trigger_values={"db_instance_id": "db-1", "region": "us-east-1"},
        ),
    )
    executions = _Executions()

    payload, run_task = await build_run_inputs(
        service,
        delete,
        ResponseActionRunCreate(
            case_task_id=task.id, inputs={"db_instance_id": "db-2"}
        ),
    )
    assert run_task is not None
    response = await start_run(
        service,
        cast(WorkflowExecutionsService, executions),
        delete,
        payload,
        task=run_task,
    )

    (started,) = executions.started
    assert started["payload"] == {
        "db_instance_id": "db-2",
        "region": "us-east-1",
        "case_id": str(case.id),
        "task_id": str(task.id),
    }
    assert started["correlation_id"] == build_case_task_correlation_id(task.id)
    agent_session_id = response["agent_session_id"]
    runs = await service.agent_run_sessions([response["wf_exec_id"]])
    assert runs[response["wf_exec_id"]].session_id == agent_session_id
    linked = await session.scalars(
        select(CaseAgentSessionInteraction.agent_session_id).where(
            CaseAgentSessionInteraction.case_id == case.id
        )
    )
    assert linked.all() == [agent_session_id]


async def test_a_run_that_fails_to_start_leaves_no_agent_session(
    service: ResponseActionsService, session: AsyncSession
) -> None:
    delete = await _delete_database(service)

    async def session_of(target_session_id: uuid.UUID | None) -> AgentSession | None:
        return await session.scalar(
            select(AgentSession).where(AgentSession.id == target_session_id)
        )

    failed = await service.build_run_target(delete)
    with pytest.raises(RuntimeError):
        async with service.starting(failed):
            raise RuntimeError("Temporal is unreachable")
    assert await session_of(failed.agent_session_id) is None

    # The run that holds the execution ID is using the session
    taken = await service.build_run_target(delete)
    with pytest.raises(WorkflowAlreadyStartedError):
        async with service.starting(taken):
            raise WorkflowAlreadyStartedError("wf", "DSLWorkflow")
    assert await session_of(taken.agent_session_id) is not None

    started = await service.build_run_target(delete)
    async with service.starting(started):
        pass
    assert await session_of(started.agent_session_id) is not None


async def test_a_started_run_links_to_its_session_before_the_agent_starts(
    service: ResponseActionsService,
) -> None:
    delete = await _delete_database(service)
    target = await service.build_run_target(delete)
    wf_exec_id = generate_exec_id(target.wf_id)
    assert await service.agent_run_sessions([wf_exec_id]) == {}

    await service.record_agent_run(target, wf_exec_id)

    runs = await service.agent_run_sessions([wf_exec_id])
    assert runs[wf_exec_id].session_id == target.agent_session_id
    # Workflow and action targets have no session to record the run on
    plain = await service.create_response_action(
        ResponseActionCreate(action_name="core.http_request", ref="plain_run")
    )
    await service.record_agent_run(await service.build_run_target(plain), wf_exec_id)


async def test_a_background_start_that_fails_leaves_no_agent_session(
    service: ResponseActionsService, session: AsyncSession
) -> None:
    delete = await _delete_database(service)
    target = await service.build_run_target(delete)
    cleanup = service.background_start_cleanup(target)
    assert cleanup is not None

    @asynccontextmanager
    async def with_session(role: Role | None = None) -> AsyncIterator[Any]:
        # The request's database session is closed by then; the test has one
        assert role == service.role
        yield service

    with patch.object(ResponseActionsService, "with_session", with_session):
        # The run that holds the execution ID is using the session
        await cleanup(WorkflowAlreadyStartedError("wf", "DSLWorkflow"))
        assert (
            await session.scalar(
                select(AgentSession).where(AgentSession.id == target.agent_session_id)
            )
            is not None
        )
        await cleanup(RuntimeError("Temporal is unreachable"))

    assert (
        await session.scalar(
            select(AgentSession).where(AgentSession.id == target.agent_session_id)
        )
        is None
    )
    # Workflow and action targets have no session to delete
    plain = await service.create_response_action(
        ResponseActionCreate(action_name="core.http_request", ref="plain_call")
    )
    assert (
        service.background_start_cleanup(await service.build_run_target(plain)) is None
    )


async def test_agent_run_sessions_report_the_session_of_a_run(
    service: ResponseActionsService,
) -> None:
    delete = await _delete_database(service)
    target = await service.build_run_target(delete)
    wf_exec_id = generate_exec_id(target.wf_id)

    # The run is unknown until the agent starts and the session records it
    assert await service.agent_run_sessions([wf_exec_id]) == {}

    agent_session = await service.session.scalar(
        select(AgentSession).where(AgentSession.id == target.agent_session_id)
    )
    assert agent_session is not None
    agent_session.source_wf_exec_id = wf_exec_id
    await service.session.flush()
    runs = await service.agent_run_sessions([wf_exec_id, "not-an-execution-id"])
    assert list(runs) == [wf_exec_id]
    assert runs[wf_exec_id].session_id == target.agent_session_id
    assert runs[wf_exec_id].awaiting_approval is False
    # The run names the agent it ran, whatever the target is today
    other = await _agent(service, "ec2-operator")
    await service.update_response_action(
        delete.id, ResponseActionUpdate(agent="ec2-operator")
    )
    assert delete.agent_preset_id == other.id
    (run,) = (await service.agent_run_sessions([wf_exec_id])).values()
    assert (run.agent_preset_id, run.agent_name) == (
        agent_session.agent_preset_id,
        "Rds operator",
    )


async def test_a_deleted_agent_is_not_a_target(
    service: ResponseActionsService,
) -> None:
    deleted = await _agent(service, "rds-operator")
    await AgentPresetService(service.session, service.role).delete_preset(deleted)
    with pytest.raises(TracecatValidationError, match="not found"):
        await service.create_response_action(
            ResponseActionCreate(agent="rds-operator", prompt=RUN_PROMPT)
        )

    # The slug of a deleted agent names the agent that took it over
    live = await _agent(service, "rds-operator")
    created = await service.create_response_action(
        ResponseActionCreate(agent="rds-operator", prompt=RUN_PROMPT)
    )
    assert created.agent_preset_id == live.id


@pytest.mark.parametrize("prefix", ["", "revert_", "check_"])
async def test_an_agent_and_its_prompt_are_stored_together(
    service: ResponseActionsService, prefix: str
) -> None:
    delete = await _delete_database(service)
    setattr(delete, f"{prefix}prompt", None)
    with pytest.raises(IntegrityError, match=f"{prefix}agent_prompt"):
        await service.session.flush()


async def test_an_agent_check_and_revert_read_the_inputs_and_the_run(
    service: ResponseActionsService,
) -> None:
    delete = await _delete_database(service)
    executions = _Executions()
    stand_in = cast(WorkflowExecutionsService, executions)

    await start_check_run(
        service,
        stand_in,
        delete.ref,
        ResponseActionCheckRunCreate(inputs={"db_instance_id": "db-1"}),
    )
    check = executions.started[-1]
    assert check["wf_id"] == delete.id
    # The run is the check's trigger, and is never written into the prompt
    check_prompt = (
        "Confirm ${{ TRIGGER.inputs.db_instance_id }} exists, or its snapshot"
        " ${{ TRIGGER.result.output.snapshot || 'to come' }}."
    )
    assert _step(check).args["user_prompt"] == check_prompt
    # Before a run, the check has no result to read
    assert check["payload"] == {"inputs": {"db_instance_id": "db-1"}, "result": None}

    wf_exec_id = generate_exec_id(WorkflowUUID.new(delete.id))
    executions.runs[wf_exec_id] = _Execution()
    executions.inputs = {"db_instance_id": "db-1"}
    executions.result = {"output": {"snapshot": "snap-db-1"}, "session_id": "s"}
    # A check of the finished run reads what the agent answered
    await start_check_run(
        service,
        stand_in,
        delete.ref,
        ResponseActionCheckRunCreate(wf_exec_id=wf_exec_id),
    )
    check = executions.started[-1]
    assert _step(check).args["user_prompt"] == check_prompt
    assert check["payload"] == {
        "inputs": executions.inputs,
        "result": executions.result,
    }
    await start_revert_run(service, stand_in, wf_exec_id)
    revert = executions.started[-1]
    # The reverted run is the revert's trigger, and is never written into the prompt
    assert _step(revert).args["user_prompt"] == (
        "Restore ${{ TRIGGER.inputs.db_instance_id }} from"
        " ${{ TRIGGER.result.output.snapshot }}."
    )
    assert revert["payload"] == {
        "inputs": executions.inputs,
        "result": executions.result,
    }
    # Each call gets its own session
    sessions = {_step(started).args["session_id"] for started in executions.started}
    assert len(sessions) == 3

    # A run whose agent returned free text has no field to read
    executions.result = {"output": "Deleted db-1", "session_id": "s"}
    other_exec_id = generate_exec_id(WorkflowUUID.new(delete.id))
    executions.runs[other_exec_id] = _Execution(
        status=WorkflowExecutionStatus.COMPLETED
    )
    with pytest.raises(TracecatValidationError, match="RUN.result.output.snapshot"):
        await start_revert_run(service, stand_in, other_exec_id)


async def test_an_agent_in_use_cannot_be_deleted(
    service: ResponseActionsService, session: AsyncSession, svc_role: Role
) -> None:
    delete = await _delete_database(service)
    agent = await session.scalar(
        select(AgentPreset).where(AgentPreset.id == delete.agent_preset_id)
    )
    assert agent is not None
    presets = AgentPresetService(session=session, role=svc_role)

    with pytest.raises(TracecatConflictError) as exc_info:
        await presets.delete_preset(agent)
    assert exc_info.value.detail == {
        "code": "referenced_by_response_action",
        "referenced_by": ["delete_database"],
    }

    await service.delete_response_action(delete.id)
    await presets.delete_preset(agent)


async def test_unknown_response_action_has_no_agent_sessions(
    service: ResponseActionsService,
) -> None:
    wf_exec_id = generate_exec_id(WorkflowUUID.new(uuid.uuid4()))
    assert await service.agent_run_sessions([wf_exec_id]) == {}


async def test_agent_step_of_a_deleted_workflow_is_not_an_agent_run(
    service: ResponseActionsService,
) -> None:
    """A workflow files the sessions of its agent steps under its own ID."""
    workflow_id = WorkflowUUID.new(uuid.uuid4())
    wf_exec_id = generate_exec_id(workflow_id)
    service.session.add(
        AgentSession(
            workspace_id=service.workspace_id,
            title="Triage",
            entity_type=AgentSessionEntity.WORKFLOW.value,
            entity_id=workflow_id,
            source_wf_exec_id=wf_exec_id,
        )
    )
    await service.session.flush()
    assert await service.agent_run_sessions([wf_exec_id]) == {}
