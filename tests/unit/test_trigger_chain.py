"""The trigger chain is carried, bounded and readable; nothing acts on it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import jwt
import pytest
from pydantic import ValidationError
from starlette.requests import Request

from tracecat import config
from tracecat.agent.session.service import AgentSessionService
from tracecat.auth import credentials
from tracecat.auth.credentials import _role_dependency
from tracecat.auth.executor_tokens import (
    EXECUTOR_TOKEN_AUDIENCE,
    EXECUTOR_TOKEN_ISSUER,
    EXECUTOR_TOKEN_SUBJECT,
    mint_executor_token,
    verify_executor_token,
)
from tracecat.auth.types import Role
from tracecat.cases import internal_router as cases_internal_router
from tracecat.cases.internal_router import CaseTaskRunRequest
from tracecat.contexts import ctx_agent_session_id, ctx_run, ctx_trigger_chain
from tracecat.db.models import AgentSession
from tracecat.dsl.common import DSLRunArgs
from tracecat.dsl.schemas import (
    ActionStatement,
    ExecutionContext,
    RunActionInput,
    RunContext,
)
from tracecat.executor.service import _mint_action_executor_token
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.registry.lock.types import RegistryLock
from tracecat.triggers.chain import (
    TRIGGER_CHAIN_MAX_LENGTH,
    TriggerChainTooLongError,
    extend_trigger_chain,
)
from tracecat.triggers.chain_context import current_trigger_chain
from tracecat.workflow.executions import internal_router
from tracecat.workflow.executions.internal_router import (
    InternalWorkflowExecuteRequest,
    InternalWorkflowRunRequest,
)
from tracecat.workflow.executions.service import WorkflowExecutionsService
from tracecat.workflow.management.management import WorkflowsManagementService

SERVICE_KEY = "test-service-key"


def _ids(n: int) -> list[uuid.UUID]:
    return [uuid.uuid4() for _ in range(n)]


def _run_context(chain: list[uuid.UUID]) -> RunContext:
    wf_id = WorkflowUUID.new_uuid4()
    return RunContext(
        wf_id=wf_id,
        wf_exec_id=f"{wf_id.short()}/exec_{uuid.uuid4().hex[:22]}",
        wf_run_id=uuid.uuid4(),
        environment="default",
        logical_time=datetime.now(UTC),
        trigger_chain=chain,
    )


def _request(token: str) -> Request:
    headers = [(b"authorization", f"Bearer {token}".encode())]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers})


@pytest.fixture
def service_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TRACECAT__SERVICE_KEY", SERVICE_KEY)


# The chain itself


def test_extend_appends_the_firing_trigger_last() -> None:
    first, second = _ids(2)
    assert extend_trigger_chain([], first) == [first]
    assert extend_trigger_chain((first,), second) == [first, second]


def test_extend_refuses_past_the_maximum() -> None:
    full = _ids(TRIGGER_CHAIN_MAX_LENGTH)
    with pytest.raises(TriggerChainTooLongError):
        extend_trigger_chain(full, uuid.uuid4())


def test_run_args_and_context_default_to_an_empty_chain() -> None:
    """Runs no trigger started, and histories recorded before the field."""
    args = DSLRunArgs.model_validate(
        {
            "role": Role(type="service", service_id="tracecat-runner"),
            "wf_id": WorkflowUUID.new_uuid4(),
        }
    )
    assert args.trigger_chain == []
    context = _run_context([])
    legacy = RunContext.model_validate(
        context.model_dump(mode="json", exclude={"trigger_chain"})
    )
    assert legacy.trigger_chain == []


def test_run_context_rejects_a_chain_past_the_maximum() -> None:
    with pytest.raises(ValidationError):
        _run_context(_ids(TRIGGER_CHAIN_MAX_LENGTH + 1))


# The executor token


def test_token_carries_the_chain(service_key: None) -> None:
    chain = _ids(3)
    token = mint_executor_token(
        workspace_id=uuid.uuid4(),
        user_id=None,
        wf_id="wf-1",
        wf_exec_id="run-1",
        trigger_chain=chain,
    )
    assert verify_executor_token(token).trigger_chain == chain


def test_token_without_a_chain_has_no_claim(service_key: None) -> None:
    """Tokens of runs no trigger started stay exactly as before."""
    token = mint_executor_token(
        workspace_id=uuid.uuid4(), user_id=None, wf_id="wf-1", wf_exec_id="run-1"
    )
    assert "trigger_chain" not in jwt.decode(token, options={"verify_signature": False})
    assert verify_executor_token(token).trigger_chain == []


def test_mint_refuses_a_chain_past_the_maximum(service_key: None) -> None:
    with pytest.raises(TriggerChainTooLongError):
        mint_executor_token(
            workspace_id=uuid.uuid4(),
            user_id=None,
            wf_id="wf-1",
            wf_exec_id="run-1",
            trigger_chain=_ids(TRIGGER_CHAIN_MAX_LENGTH + 1),
        )


def test_verify_refuses_a_signed_chain_past_the_maximum(service_key: None) -> None:
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "iss": EXECUTOR_TOKEN_ISSUER,
            "aud": EXECUTOR_TOKEN_AUDIENCE,
            "sub": EXECUTOR_TOKEN_SUBJECT,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=60)).timestamp()),
            "workspace_id": str(uuid.uuid4()),
            "wf_id": "wf-1",
            "wf_exec_id": "run-1",
            "trigger_chain": [str(i) for i in _ids(TRIGGER_CHAIN_MAX_LENGTH + 1)],
        },
        SERVICE_KEY,
        algorithm="HS256",
    )
    with pytest.raises(ValueError, match="payload is invalid"):
        verify_executor_token(token)


def test_action_token_carries_the_run_chain(service_key: None) -> None:
    """An action's SDK token carries its run's chain to the API."""
    chain = _ids(2)
    role = Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )
    input = RunActionInput(
        task=ActionStatement(ref="insert", action="core.table.insert_row", args={}),
        exec_context=ExecutionContext(ACTIONS={}, TRIGGER=None),
        run_context=_run_context(chain),
        registry_lock=RegistryLock(origins={}, actions={}),
    )
    token = _mint_action_executor_token(input, role)
    assert verify_executor_token(token).trigger_chain == chain


# The API request context


async def _authenticate(token: str, workspace_id: uuid.UUID) -> None:
    await _role_dependency(
        request=_request(token),
        session=AsyncMock(),
        workspace_id=workspace_id,
        user=None,
        api_key=None,
        allow_user=False,
        allow_service=False,
        allow_executor=True,
        require_workspace="yes",
    )


@pytest.mark.anyio
async def test_api_keeps_the_token_chain_for_the_request(
    service_key: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An action's internal API call (a case or table write) can read the chain."""
    workspace_id = uuid.uuid4()
    monkeypatch.setattr(
        credentials, "_get_workspace_org_id", AsyncMock(return_value=uuid.uuid4())
    )
    chain = _ids(2)
    token = mint_executor_token(
        workspace_id=workspace_id,
        user_id=None,
        wf_id="wf-1",
        wf_exec_id="run-1",
        trigger_chain=chain,
    )
    reset = ctx_trigger_chain.set(())
    try:
        await _authenticate(token, workspace_id)
        assert ctx_trigger_chain.get() == tuple(chain)
        assert await current_trigger_chain(AsyncMock(), uuid.uuid4()) == tuple(chain)

        # A later authentication in the same context does not inherit it.
        plain = mint_executor_token(
            workspace_id=workspace_id, user_id=None, wf_id="wf-1", wf_exec_id="run-1"
        )
        await _authenticate(plain, workspace_id)
        assert ctx_trigger_chain.get() == ()
    finally:
        ctx_trigger_chain.reset(reset)


# Reading the chain


@pytest.mark.anyio
async def test_current_chain_is_empty_outside_any_trigger() -> None:
    session = AsyncMock()
    assert await current_trigger_chain(session, uuid.uuid4()) == ()
    session.scalar.assert_not_awaited()


@pytest.mark.anyio
async def test_current_chain_reads_an_agent_session_row() -> None:
    """An agent's tool call carries only its session; the row holds the chain."""
    chain = _ids(2)
    session = AsyncMock()
    session.scalar.return_value = chain
    reset = ctx_agent_session_id.set(uuid.uuid4())
    try:
        assert await current_trigger_chain(session, uuid.uuid4()) == tuple(chain)
    finally:
        ctx_agent_session_id.reset(reset)
    session.scalar.assert_awaited_once()


@pytest.mark.anyio
async def test_current_chain_prefers_the_token_over_the_session_row() -> None:
    chain = _ids(1)
    session = AsyncMock()
    resets = (
        ctx_trigger_chain.set(tuple(chain)),
        ctx_agent_session_id.set(uuid.uuid4()),
    )
    try:
        assert await current_trigger_chain(session, uuid.uuid4()) == tuple(chain)
    finally:
        ctx_trigger_chain.reset(resets[0])
        ctx_agent_session_id.reset(resets[1])
    session.scalar.assert_not_awaited()


@pytest.mark.anyio
async def test_current_chain_reads_the_run_context_inside_a_run() -> None:
    """Code in the worker or executor reads its run's chain."""
    chain = _ids(3)
    reset = ctx_run.set(_run_context(chain))
    try:
        assert await current_trigger_chain(AsyncMock(), uuid.uuid4()) == tuple(chain)
    finally:
        ctx_run.reset(reset)


@pytest.mark.anyio
async def test_current_chain_never_reads_a_session_outside_the_workspace() -> None:
    """Without a workspace there is nothing to scope the read to."""
    session = AsyncMock()
    reset = ctx_agent_session_id.set(uuid.uuid4())
    try:
        assert await current_trigger_chain(session, None) == ()
    finally:
        ctx_agent_session_id.reset(reset)
    session.scalar.assert_not_awaited()


@pytest.mark.anyio
async def test_current_chain_session_read_names_the_workspace() -> None:
    workspace_id = uuid.uuid4()
    session = AsyncMock()
    session.scalar.return_value = None
    reset = ctx_agent_session_id.set(uuid.uuid4())
    try:
        assert await current_trigger_chain(session, workspace_id) == ()
    finally:
        ctx_agent_session_id.reset(reset)
    (stmt,) = session.scalar.await_args.args
    compiled = stmt.compile()
    assert "agent_session.workspace_id" in str(compiled)
    assert workspace_id in compiled.params.values()


# Runs an action or an agent starts through the SDK


@pytest.mark.anyio
async def test_sdk_started_run_continues_the_request_chain() -> None:
    """``core.workflow.execute`` from an agent goes through the internal route."""
    chain = _ids(2)
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"workflow:execute"}),
    )
    wf_id = WorkflowUUID.new_uuid4()
    definition = SimpleNamespace(
        content={
            "title": "t",
            "description": "d",
            "entrypoint": {"ref": "a"},
            "actions": [{"ref": "a", "action": "core.transform.reshape", "args": {}}],
        },
        registry_lock=None,
    )
    executions = SimpleNamespace(
        create_workflow_execution_nowait=Mock(
            return_value={
                "wf_id": wf_id,
                "wf_exec_id": generate_exec_id(wf_id),
                "message": "ok",
            }
        )
    )
    reset = ctx_trigger_chain.set(tuple(chain))
    try:
        with (
            patch.object(
                internal_router,
                "WorkflowDefinitionsService",
                return_value=SimpleNamespace(
                    get_definition_by_workflow_id=AsyncMock(return_value=definition)
                ),
            ),
            patch.object(
                internal_router.WorkflowExecutionsService,
                "connect",
                AsyncMock(return_value=executions),
            ),
        ):
            await internal_router.execute_workflow(
                role=role,
                session=MagicMock(),
                params=InternalWorkflowExecuteRequest(workflow_id=wf_id),
            )
    finally:
        ctx_trigger_chain.reset(reset)
    call = executions.create_workflow_execution_nowait.call_args
    assert call.kwargs["trigger_chain"] == tuple(chain)


# Agent sessions continued by a triggered run


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stored", "incoming", "expected", "writes"),
    [
        pytest.param([], [1, 2], [1, 2], True, id="adopts-the-run-chain"),
        pytest.param([9], [1], [1], True, id="replaces-an-older-chain"),
        pytest.param([1], [], [1], False, id="empty-chain-leaves-it"),
        pytest.param([1, 2], [1, 2], [1, 2], False, id="same-chain-no-write"),
    ],
)
async def test_adopt_trigger_chain(
    stored: list[int], incoming: list[int], expected: list[int], writes: bool
) -> None:
    ids = {n: uuid.UUID(int=n) for n in range(10)}
    db = AsyncMock()
    db.add = Mock()
    service = AgentSessionService(
        db,
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
    )
    agent_session = AgentSession(trigger_chain=[ids[n] for n in stored])

    await service.adopt_trigger_chain(agent_session, [ids[n] for n in incoming])

    assert agent_session.trigger_chain == [ids[n] for n in expected]
    assert db.commit.await_count == int(writes)


@pytest.mark.parametrize(
    ("stored", "incoming", "expected", "changed"),
    [
        pytest.param(None, "wf_1/exec_1", "wf_1/exec_1", True, id="first-run"),
        pytest.param("wf_1/exec_1", "wf_1/exec_2", "wf_1/exec_2", True, id="later-run"),
        pytest.param("wf_1/exec_1", "wf_1/exec_1", "wf_1/exec_1", False, id="same-run"),
        pytest.param("wf_1/exec_1", None, "wf_1/exec_1", False, id="chat-turn-keeps"),
    ],
)
def test_stage_source_run(
    stored: str | None, incoming: str | None, expected: str, changed: bool
) -> None:
    db = AsyncMock()
    db.add = Mock()
    service = AgentSessionService(
        db,
        role=Role(
            type="service",
            service_id="tracecat-runner",
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
        ),
    )
    agent_session = AgentSession(source_wf_exec_id=stored)

    assert service.stage_source_run(agent_session, incoming) is changed
    assert agent_session.source_wf_exec_id == expected
    db.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_core_workflow_run_continues_the_request_chain() -> None:
    """``core.workflow.run`` from an action or agent uses the internal run route."""
    chain = _ids(2)
    role = Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"workflow:execute"}),
    )
    wf_id = WorkflowUUID.new_uuid4()
    run_workflow = AsyncMock(
        return_value={
            "wf_id": wf_id,
            "wf_exec_id": generate_exec_id(wf_id),
            "message": "ok",
        }
    )
    reset = ctx_trigger_chain.set(tuple(chain))
    try:
        with patch.object(
            internal_router,
            "WorkflowsManagementService",
            return_value=SimpleNamespace(run_workflow=run_workflow),
        ):
            await internal_router.run_workflow(
                role=role,
                session=MagicMock(),
                params=InternalWorkflowRunRequest(workflow_id=wf_id),
            )
    finally:
        ctx_trigger_chain.reset(reset)
    call = run_workflow.await_args
    assert call is not None
    assert call.kwargs["trigger_chain"] == tuple(chain)


@pytest.mark.anyio
@pytest.mark.parametrize("use_draft", [True, False])
async def test_run_workflow_passes_the_chain_to_both_start_paths(
    use_draft: bool,
) -> None:
    chain = _ids(1)
    role = Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"*"}),
    )
    executions = SimpleNamespace(
        create_draft_workflow_execution_wait_for_start=AsyncMock(),
        create_workflow_execution_wait_for_start=AsyncMock(),
    )
    service = WorkflowsManagementService(MagicMock(), role=role)
    dsl = MagicMock()
    with (
        patch.object(
            service, "_load_run_target", AsyncMock(return_value=(dsl, None, None))
        ),
        patch.object(service, "_validate_trigger_inputs"),
        patch.object(service, "locked_action_results", AsyncMock(return_value={})),
        patch.object(
            WorkflowExecutionsService, "connect", AsyncMock(return_value=executions)
        ),
    ):
        await service.run_workflow(
            WorkflowUUID.new_uuid4(), use_draft=use_draft, trigger_chain=chain
        )
    start = (
        executions.create_draft_workflow_execution_wait_for_start
        if use_draft
        else executions.create_workflow_execution_wait_for_start
    )
    assert start.await_args is not None
    assert start.await_args.kwargs["trigger_chain"] == chain


@pytest.mark.anyio
async def test_case_task_run_continues_the_request_chain() -> None:
    """``core.cases.run_task`` from an action or agent starts a chained run."""
    chain = _ids(2)
    case_id = uuid.uuid4()
    task_id = uuid.uuid4()
    wf_id = WorkflowUUID.new_uuid4()
    role = Role(
        type="service",
        service_id="tracecat-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read", "workflow:execute"}),
    )
    task = SimpleNamespace(
        case_id=case_id,
        workflow_id=wf_id,
        default_trigger_values=None,
        response_action=None,
        position=None,
    )
    definition = SimpleNamespace(
        content={
            "title": "t",
            "description": "d",
            "entrypoint": {"ref": "a"},
            "actions": [{"ref": "a", "action": "core.transform.reshape", "args": {}}],
        },
        registry_lock=None,
    )
    start = AsyncMock(
        return_value={
            "wf_id": wf_id,
            "wf_exec_id": generate_exec_id(wf_id),
            "message": "ok",
        }
    )
    reset = ctx_trigger_chain.set(tuple(chain))
    try:
        with (
            patch.object(
                cases_internal_router,
                "CaseTasksService",
                return_value=SimpleNamespace(get_task=AsyncMock(return_value=task)),
            ),
            patch.object(
                cases_internal_router,
                "WorkflowDefinitionsService",
                return_value=SimpleNamespace(
                    get_definition_by_workflow_id=AsyncMock(return_value=definition)
                ),
            ),
            patch.object(
                cases_internal_router.WorkflowExecutionsService,
                "connect",
                AsyncMock(
                    return_value=SimpleNamespace(
                        create_workflow_execution_wait_for_start=start
                    )
                ),
            ),
        ):
            await cases_internal_router.run_task(
                role=role,
                session=MagicMock(),
                case_id=case_id,
                task_id=task_id,
                params=CaseTaskRunRequest(),
            )
    finally:
        ctx_trigger_chain.reset(reset)
    assert start.await_args is not None
    assert start.await_args.kwargs["trigger_chain"] == tuple(chain)


@pytest.mark.anyio
async def test_current_chain_without_a_workspace_ignores_the_run_context() -> None:
    """An agent's request with no workspace never falls back to a run's chain."""
    reset_session = ctx_agent_session_id.set(uuid.uuid4())
    reset_run = ctx_run.set(_run_context(_ids(2)))
    try:
        assert await current_trigger_chain(AsyncMock(), None) == ()
    finally:
        ctx_run.reset(reset_run)
        ctx_agent_session_id.reset(reset_session)


@pytest.mark.anyio
async def test_a_too_long_chain_is_refused_before_a_start_slot() -> None:
    role = Role(
        type="service",
        service_id="tracecat-runner",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )
    service = WorkflowExecutionsService(client=MagicMock(), role=role)
    reserve = AsyncMock()
    with patch.object(service, "_reserve_start", reserve):
        with pytest.raises(TriggerChainTooLongError):
            await service.create_workflow_execution_wait_for_start(
                MagicMock(),
                wf_id=WorkflowUUID.new_uuid4(),
                trigger_chain=_ids(TRIGGER_CHAIN_MAX_LENGTH + 1),
            )
    reserve.assert_not_awaited()
