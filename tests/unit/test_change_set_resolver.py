"""Who a change set credits, for each kind of request."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from tracecat.auth.types import Role
from tracecat.change_sets.enums import ChangeActorType, ChangeChannel
from tracecat.change_sets.service import resolve_actor
from tracecat.contexts import ExecutorProvenance
from tracecat.dsl.schemas import RunContext
from tracecat.identifiers import InternalServiceID
from tracecat.identifiers.workflow import WorkflowUUID

WORKSPACE_ID = uuid.uuid4()
ORGANIZATION_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
WORKFLOW_UUID = WorkflowUUID.new(uuid.uuid4())
WF_ID = WORKFLOW_UUID.short()
WF_EXEC_ID = f"{WF_ID}/exec_1"


def _user_role(service_id: InternalServiceID = "tracecat-api") -> Role:
    return Role(
        type="user",
        user_id=USER_ID,
        workspace_id=WORKSPACE_ID,
        organization_id=ORGANIZATION_ID,
        service_id=service_id,
    )


def _executor_role(user_id: uuid.UUID | None = USER_ID) -> Role:
    return Role(
        type="service",
        user_id=user_id,
        workspace_id=WORKSPACE_ID,
        organization_id=ORGANIZATION_ID,
        service_id="tracecat-executor",
    )


def _workflow_provenance() -> ExecutorProvenance:
    return ExecutorProvenance(
        wf_id=WF_ID,
        wf_exec_id=WF_EXEC_ID,
        execution_origin="workflow",
        agent_session_id=None,
        tool_call_id=None,
    )


def test_signed_in_user_is_the_actor() -> None:
    actor = resolve_actor(
        _user_role(), provenance=None, run_context=None, trigger_chain=()
    )

    assert actor.actor_type is ChangeActorType.USER
    assert actor.actor_id == USER_ID
    assert actor.on_behalf_of_user_id == USER_ID
    assert actor.channel is ChangeChannel.UI


def test_external_mcp_client_is_an_external_agent_for_the_user() -> None:
    actor = resolve_actor(
        _user_role("tracecat-mcp"),
        provenance=None,
        run_context=None,
        trigger_chain=(),
    )

    assert actor.actor_type is ChangeActorType.EXTERNAL_AGENT
    assert actor.actor_id is None
    assert actor.on_behalf_of_user_id == USER_ID
    assert actor.channel is ChangeChannel.MCP


def test_service_account_key_is_the_actor() -> None:
    service_account_id = uuid.uuid4()
    role = Role(
        type="service_account",
        service_id="tracecat-api",
        workspace_id=WORKSPACE_ID,
        organization_id=ORGANIZATION_ID,
        service_account_id=service_account_id,
    )

    actor = resolve_actor(role, provenance=None, run_context=None, trigger_chain=())

    assert actor.actor_type is ChangeActorType.SERVICE_ACCOUNT
    assert actor.actor_id == service_account_id
    assert actor.on_behalf_of_user_id is None
    assert actor.channel is ChangeChannel.API


def test_agent_tool_call_is_the_agent_on_behalf_of_the_user() -> None:
    session_id = uuid.uuid4()
    provenance = ExecutorProvenance(
        wf_id="wf_synthetic",
        wf_exec_id="wf_synthetic/exec_synthetic",
        execution_origin="agent",
        agent_session_id=session_id,
        tool_call_id="toolu_1",
    )

    actor = resolve_actor(
        _executor_role(), provenance=provenance, run_context=None, trigger_chain=()
    )

    assert actor.actor_type is ChangeActorType.AGENT
    assert actor.actor_id == session_id
    assert actor.on_behalf_of_user_id == USER_ID
    assert actor.channel is ChangeChannel.AGENT_TOOL
    assert actor.agent_session_id == session_id
    assert actor.tool_call_id == "toolu_1"
    # The tool call's run context is made up per call, so it is not recorded.
    assert actor.wf_exec_id is None


def test_manual_workflow_run_is_the_workflow_on_behalf_of_the_user() -> None:
    actor = resolve_actor(
        _executor_role(),
        provenance=_workflow_provenance(),
        run_context=None,
        trigger_chain=(),
    )

    assert actor.actor_type is ChangeActorType.WORKFLOW
    assert actor.actor_id == uuid.UUID(int=WORKFLOW_UUID.int)
    assert actor.on_behalf_of_user_id == USER_ID
    assert actor.channel is ChangeChannel.WORKFLOW_ACTION
    assert actor.wf_id == WF_ID
    assert actor.wf_exec_id == WF_EXEC_ID


def test_trigger_started_run_acts_on_behalf_of_nobody() -> None:
    """A scheduled run keeps its creator's role, but credits no person."""
    actor = resolve_actor(
        _executor_role(),
        provenance=_workflow_provenance(),
        run_context=None,
        trigger_chain=(uuid.uuid4(),),
    )

    assert actor.actor_type is ChangeActorType.WORKFLOW
    assert actor.on_behalf_of_user_id is None


def test_code_inside_a_run_uses_the_run_context() -> None:
    run_context = RunContext(
        wf_id=WORKFLOW_UUID,
        wf_exec_id=WF_EXEC_ID,
        wf_run_id=uuid.uuid4(),
        environment="default",
        logical_time=datetime.now(UTC),
    )

    actor = resolve_actor(
        _executor_role(user_id=None),
        provenance=None,
        run_context=run_context,
        trigger_chain=(),
    )

    assert actor.actor_type is ChangeActorType.WORKFLOW
    assert actor.wf_exec_id == WF_EXEC_ID
    assert actor.on_behalf_of_user_id is None


def test_internal_service_without_a_run_is_the_system() -> None:
    actor = resolve_actor(
        _executor_role(user_id=None),
        provenance=None,
        run_context=None,
        trigger_chain=(),
    )

    assert actor.actor_type is ChangeActorType.SYSTEM
    assert actor.channel is ChangeChannel.INTERNAL


def test_system_marked_change_is_the_system_even_for_a_user() -> None:
    actor = resolve_actor(
        _user_role(), provenance=None, run_context=None, trigger_chain=(), system=True
    )

    assert actor.actor_type is ChangeActorType.SYSTEM
    assert actor.on_behalf_of_user_id is None
