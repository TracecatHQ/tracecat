"""The shared trigger start step: one workflow run or agent turn per target.

The services are mocks; what matters is the fixed IDs each start sends, which
make a repeated start count as done. The dispatcher tests cover these
starts end to end through object storage dispatch.
"""

from __future__ import annotations

import uuid
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from temporalio.exceptions import WorkflowAlreadyStartedError

from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl.common import DSLInput
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.triggers.dispatch_types import (
    AgentTarget,
    PublishedWorkflow,
    WorkflowTarget,
)
from tracecat.triggers.start import (
    TriggerSessionConflictError,
    build_agent_message,
    start_agent_target,
    start_workflow_target,
    trigger_exec_id,
    trigger_run_uuid,
    trigger_service_role,
)
from tracecat.workflow.executions.enums import TriggerType

pytestmark = pytest.mark.anyio

KEY = "a" * 64


def _published() -> PublishedWorkflow:
    dsl = DSLInput.model_validate(
        {
            "title": "On event",
            "description": "",
            "entrypoint": {"ref": "start"},
            "actions": [
                {"ref": "start", "action": "core.transform.reshape", "args": {}}
            ],
        }
    )
    return PublishedWorkflow(dsl=dsl, registry_lock=None)


def _workflow_target() -> WorkflowTarget:
    return WorkflowTarget(
        binding_id=uuid.uuid4(), workflow_id=uuid.uuid4(), trigger_id=uuid.uuid4()
    )


def _agent_target() -> AgentTarget:
    return AgentTarget(
        binding_id=uuid.uuid4(),
        agent_preset_id=uuid.uuid4(),
        instruction="Look",
        trigger_name="t" * 300,
        trigger_id=uuid.uuid4(),
    )


def _sessions(agent_session: Any, *, created: bool) -> MagicMock:
    sessions = MagicMock()
    sessions.get_or_create_session = AsyncMock(return_value=(agent_session, created))
    sessions.start_message = AsyncMock()
    return sessions


async def test_a_workflow_start_sends_its_fixed_id_and_trigger() -> None:
    executions = MagicMock()
    executions.create_workflow_execution_wait_for_start = AsyncMock()
    target = _workflow_target()
    published = _published()
    wf_exec_id = trigger_exec_id(target.binding_id, KEY, target.workflow_id)

    outcome = await start_workflow_target(
        executions,
        target=target,
        published=published,
        wf_exec_id=wf_exec_id,
        payload={"k": "v"},
        trigger_type=TriggerType.WEBHOOK,
    )

    assert outcome == "started"
    executions.create_workflow_execution_wait_for_start.assert_awaited_once_with(
        dsl=published.dsl,
        wf_id=WorkflowUUID.new(target.workflow_id),
        wf_exec_id=wf_exec_id,
        payload={"k": "v"},
        trigger_type=TriggerType.WEBHOOK,
        registry_lock=None,
        trigger_id=target.trigger_id,
        # A kind that starts no chain passes none.
        trigger_chain=(),
    )


async def test_starts_pass_the_trigger_chain_through() -> None:
    chain = [uuid.uuid4(), uuid.uuid4()]
    executions = MagicMock()
    executions.create_workflow_execution_wait_for_start = AsyncMock()
    target = _workflow_target()
    await start_workflow_target(
        executions,
        target=target,
        published=_published(),
        wf_exec_id=trigger_exec_id(target.binding_id, KEY, target.workflow_id),
        payload={},
        trigger_type=TriggerType.OBJECT_STORAGE,
        trigger_chain=chain,
    )
    call = executions.create_workflow_execution_wait_for_start.await_args
    assert call.kwargs["trigger_chain"] == chain  # ty: ignore[missing-union-attribute]

    sessions = _sessions(object(), created=True)
    await start_agent_target(
        sessions,
        target=_agent_target(),
        occurrence_key=KEY,
        message="hello",
        trigger_chain=chain,
    )
    assert sessions.get_or_create_session.await_args.kwargs["trigger_chain"] == chain
    assert sessions.start_message.await_args.kwargs["trigger_chain"] == chain


async def test_a_repeated_workflow_start_counts_as_done() -> None:
    executions = MagicMock()
    executions.create_workflow_execution_wait_for_start = AsyncMock(
        side_effect=WorkflowAlreadyStartedError("wf", "DSLWorkflow")
    )
    target = _workflow_target()

    outcome = await start_workflow_target(
        executions,
        target=target,
        published=_published(),
        wf_exec_id=trigger_exec_id(target.binding_id, KEY, target.workflow_id),
        payload={},
        trigger_type=TriggerType.OBJECT_STORAGE,
    )

    assert outcome == "already_started"


async def test_an_agent_start_uses_the_bindings_session_and_request_id() -> None:
    target = _agent_target()
    sessions = _sessions(object(), created=True)

    outcome = await start_agent_target(
        sessions, target=target, occurrence_key=KEY, message="hello"
    )

    assert outcome == "started"
    session_id = trigger_run_uuid(target.binding_id, KEY)
    [create] = sessions.get_or_create_session.await_args.args
    assert create.id == session_id
    assert create.entity_type == AgentSessionEntity.AGENT_PRESET
    assert create.entity_id == target.agent_preset_id
    assert create.agent_preset_id == target.agent_preset_id
    assert create.title == target.trigger_name[:200]
    sessions.start_message.assert_awaited_once_with(
        session_id,
        text="hello",
        request_id=KEY,
        origin=UserMessageOrigin.TRACECAT,
        trigger_id=target.trigger_id,
        trigger_chain=(),
    )


async def test_an_existing_trigger_session_takes_the_turn() -> None:
    target = _agent_target()
    existing = MagicMock(
        created_by=None,
        entity_type=AgentSessionEntity.AGENT_PRESET.value,
        entity_id=target.agent_preset_id,
    )
    sessions = _sessions(existing, created=False)

    assert (
        await start_agent_target(
            sessions, target=target, occurrence_key=KEY, message="hello"
        )
        == "started"
    )
    sessions.start_message.assert_awaited_once()


async def test_someone_elses_session_under_the_id_is_refused() -> None:
    target = _agent_target()
    foreign = MagicMock(
        created_by=uuid.uuid4(),
        entity_type=AgentSessionEntity.AGENT_PRESET.value,
        entity_id=target.agent_preset_id,
    )
    sessions = _sessions(foreign, created=False)

    with pytest.raises(TriggerSessionConflictError):
        await start_agent_target(
            sessions, target=target, occurrence_key=KEY, message="hello"
        )
    sessions.start_message.assert_not_awaited()


def test_the_service_role_is_the_trigger_service() -> None:
    workspace_id, organization_id = uuid.uuid4(), uuid.uuid4()
    role = trigger_service_role(workspace_id, organization_id)
    assert (role.type, role.service_id, role.user_id) == (
        "service",
        "tracecat-triggers",
        None,
    )
    assert (role.workspace_id, role.organization_id) == (workspace_id, organization_id)
    assert role.scopes == SERVICE_PRINCIPAL_SCOPES["tracecat-triggers"]


def test_build_agent_message_accepts_non_dict_mapping() -> None:
    msg = build_agent_message("Inspect", MappingProxyType({"b": 2, "a": "<tag>"}))
    assert '{"a":"&lt;tag&gt;","b":2}' in msg
