"""The trigger chain is carried, bounded and readable; nothing acts on it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import jwt
import pytest
from pydantic import ValidationError
from starlette.requests import Request

from tracecat import config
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
from tracecat.contexts import ctx_agent_session_id, ctx_run, ctx_trigger_chain
from tracecat.dsl.common import DSLRunArgs
from tracecat.dsl.schemas import (
    ActionStatement,
    ExecutionContext,
    RunActionInput,
    RunContext,
)
from tracecat.executor.service import _mint_action_executor_token
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.registry.lock.types import RegistryLock
from tracecat.triggers.chain import (
    TRIGGER_CHAIN_MAX_LENGTH,
    TriggerChainTooLongError,
    extend_trigger_chain,
)
from tracecat.triggers.chain_context import current_trigger_chain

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
        assert await current_trigger_chain(AsyncMock()) == tuple(chain)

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
    assert await current_trigger_chain(session) == ()
    session.scalar.assert_not_awaited()


@pytest.mark.anyio
async def test_current_chain_reads_an_agent_session_row() -> None:
    """An agent's tool call carries only its session; the row holds the chain."""
    chain = _ids(2)
    session = AsyncMock()
    session.scalar.return_value = chain
    reset = ctx_agent_session_id.set(uuid.uuid4())
    try:
        assert await current_trigger_chain(session) == tuple(chain)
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
        assert await current_trigger_chain(session) == tuple(chain)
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
        assert await current_trigger_chain(AsyncMock()) == tuple(chain)
    finally:
        ctx_run.reset(reset)
