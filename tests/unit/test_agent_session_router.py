from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Annotated, Any, cast, get_args
from unittest.mock import AsyncMock, Mock, patch

import orjson
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import Response, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette import status
from starlette.requests import Request as StarletteRequest

from tracecat.agent.adapter.vercel import UIMessage
from tracecat.agent.backends import registry
from tracecat.agent.backends.access import SESSION_BACKEND_NOT_ENTITLED_MESSAGE
from tracecat.agent.backends.default import DefaultBackend
from tracecat.agent.backends.types import (
    AgentControlRejected,
    AgentControlUncertain,
    SessionDispatchUncertain,
)
from tracecat.agent.common.stream_types import (
    HarnessType,
    StreamEventType,
    UnifiedStreamEvent,
)
from tracecat.agent.control.schemas import (
    AgentCancelControl,
    AgentControlReceipt,
    AgentSteerControl,
    AgentWithdrawControl,
)
from tracecat.agent.session.router import (
    cancel_session,
    control_session,
    create_session,
    delete_session,
    fork_session,
    get_session,
    get_session_vercel,
    list_agent_backends,
    list_sessions,
    remove_session_artifact,
    router,
    send_message,
    stream_session_events,
    update_session,
)
from tracecat.agent.session.schemas import (
    AgentSessionCancelRequest,
    AgentSessionCreate,
    AgentSessionForkRequest,
    AgentSessionUpdate,
)
from tracecat.agent.session.service import (
    AgentSessionService,
    SessionAwaitingApprovalsError,
    SubagentSessionReadOnlyError,
)
from tracecat.agent.session.types import (
    AgentSessionEntity,
    SessionAccess,
    TurnLifecycle,
)
from tracecat.agent.session.views import build_session_read
from tracecat.agent.stream.feed import SessionFeedSnapshot
from tracecat.api.app import (
    entitlement_exception_handler,
    scope_denied_exception_handler,
)
from tracecat.artifacts.schemas import CaseArtifact
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.auth.types import Role
from tracecat.cases.enums import CaseSeverity, CaseStatus
from tracecat.chat.schemas import (
    ApprovalDecision,
    ChatPageContext,
    ChatResponse,
    ContinueRunRequest,
    VercelChatRequest,
)
from tracecat.db.engine import get_async_session
from tracecat.exceptions import (
    AgentProviderCredentialsNotFoundError,
    EntitlementRequired,
    PresetDefaultModelUnavailableError,
    ScopeDeniedError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatServiceError,
    TracecatValidationError,
)

OWNER_ACCESS = SessionAccess(act=True, decide=True)


async def _empty_event_stream() -> AsyncIterator[None]:
    if False:
        yield


def _agent_session_stub(**overrides: Any) -> SimpleNamespace:
    now = overrides.pop("now", None)
    if now is None:
        from datetime import UTC, datetime

        now = datetime.now(UTC)

    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "title": "New Chat",
        "created_by": uuid.uuid4(),
        "entity_type": AgentSessionEntity.AGENT_PRESET,
        "entity_id": uuid.uuid4(),
        "channel_context": None,
        "tools": None,
        "mcp_integrations": None,
        "agent_preset_id": uuid.uuid4(),
        "agent_preset_version_id": uuid.uuid4(),
        "agents_binding": {},
        "backend_id": "oss",
        "harness_type": HarnessType.CLAUDE_CODE,
        "created_at": now,
        "updated_at": now,
        "last_stream_id": None,
        "active_stream_id": None,
        "curr_run_id": None,
        "last_error": None,
        "artifacts": [],
        "parent_session_id": None,
        "spawned_by_session_id": None,
        "imported_at": None,
        "forked_from_session_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _read_role(workspace_id: uuid.UUID) -> Role:
    return Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:read"}),
    )


def _service_account_role(workspace_id: uuid.UUID) -> Role:
    return Role(
        type="service_account",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        bound_workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"agent:read"}),
    )


class _AsyncContext:
    def __init__(self, value: Any) -> None:
        self._value = value

    async def __aenter__(self) -> Any:
        return self._value

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


async def _deny_workspace_chat_entitlement(**kwargs: Any) -> None:
    if AgentSessionEntity(kwargs["entity_type"]) == AgentSessionEntity.WORKSPACE_CHAT:
        raise EntitlementRequired("workspace_chat")


def _without_workspace_chat_entitlement() -> Any:
    """Patch the org off workspace chat, which OSS defaults now grant."""
    return patch(
        "tracecat.agent.session.router.is_workspace_chat_entitled",
        AsyncMock(return_value=False),
    )


@pytest.mark.parametrize(
    ("filter_names", "conflicting", "expected_status"),
    [
        ((), False, 200),
        (("parent_session_id",), False, 200),
        (("forked_from_session_id",), False, 200),
        (("parent_session_id", "forked_from_session_id"), False, 200),
        (("parent_session_id", "forked_from_session_id"), True, 400),
    ],
)
def test_list_sessions_http_fork_filter_compatibility(
    filter_names: tuple[str, ...], conflicting: bool, expected_status: int
) -> None:
    """Old and new Inbox requests must retain their history-source filter."""
    role = _read_role(uuid.uuid4())
    source_id = uuid.uuid4()
    user_id = uuid.uuid4()
    params = {"created_by": str(user_id), "limit": "1"}
    params.update({name: str(source_id) for name in filter_names})
    if conflicting:
        params["forked_from_session_id"] = str(uuid.uuid4())

    app = FastAPI()
    app.include_router(router)
    role_dependency = get_args(WorkspaceActorRouteRole)[1].dependency
    app.dependency_overrides[role_dependency] = lambda: role
    app.dependency_overrides[get_async_session] = lambda: AsyncMock()
    fake_svc = SimpleNamespace(list_sessions=AsyncMock(return_value=[]))
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        _without_workspace_chat_entitlement(),
        TestClient(app) as client,
    ):
        response = client.get("/agent/sessions", params=params)

    assert response.status_code == expected_status
    if conflicting:
        fake_svc.list_sessions.assert_not_awaited()
        return
    fake_svc.list_sessions.assert_awaited_once_with(
        created_by=user_id,
        entity_type=None,
        entity_id=None,
        exclude_entity_types=None,
        spawned_by_session_id=None,
        forked_from_session_id=source_id if filter_names else None,
        include_children=False,
        participating=False,
        limit=1,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("is_service_account", [True, False])
async def test_list_sessions_defaults_to_workspace_sessions(
    is_service_account: bool,
) -> None:
    workspace_id = uuid.uuid4()
    role = (
        _service_account_role(workspace_id)
        if is_service_account
        else Role(
            type="user",
            service_id="tracecat-api",
            user_id=uuid.uuid4(),
            workspace_id=workspace_id,
            organization_id=uuid.uuid4(),
            scopes=frozenset({"agent:read"}),
        )
    )
    fake_svc = SimpleNamespace(list_sessions=AsyncMock(return_value=[]))

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        _without_workspace_chat_entitlement(),
    ):
        raw_list_sessions = cast(Any, list_sessions).__wrapped__
        response = await raw_list_sessions(
            role=role,
            session=AsyncMock(),
            entity_type=None,
            entity_id=None,
            created_by=None,
            exclude_entity_types=None,
            spawned_by_session_id=None,
            forked_from_session_id=None,
            include_children=False,
            participating=False,
            limit=100,
        )

    assert response == []
    fake_svc.list_sessions.assert_awaited_once_with(
        created_by=None,
        entity_type=None,
        entity_id=None,
        exclude_entity_types=None,
        spawned_by_session_id=None,
        forked_from_session_id=None,
        include_children=False,
        participating=False,
        limit=100,
    )


@pytest.mark.anyio
async def test_update_session_rejects_teammate_session() -> None:
    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        service_id="tracecat-api",
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    session_stub = _agent_session_stub(
        workspace_id=workspace_id,
        created_by=uuid.uuid4(),
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        is_legacy_session=AsyncMock(return_value=False),
        get_session=AsyncMock(return_value=session_stub),
        update_session=AsyncMock(),
    )

    with patch(
        "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
    ):
        raw_update_session = cast(Any, update_session).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_update_session(
                session_id=session_stub.id,
                params=AgentSessionUpdate(title="Nope"),
                role=role,
                session=AsyncMock(),
            )

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
    assert exc_info.value.detail == {
        "code": "session_read_only",
        "message": "Only the session's creator can change it.",
    }
    fake_svc.update_session.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", [get_session, get_session_vercel])
async def test_get_session_includes_agents_binding(endpoint: Any) -> None:
    session_stub = _agent_session_stub()
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=session_stub),
        list_messages=AsyncMock(return_value=[]),
        build_initial_artifact=AsyncMock(return_value=None),
        list_artifacts=Mock(return_value=[]),
    )

    with patch(
        "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
    ):
        response = await endpoint.__wrapped__(
            session_id=session_stub.id,
            role=_read_role(session_stub.workspace_id),
            session=AsyncMock(),
        )

    assert response.model_dump(mode="json")["agents_binding"] == {
        "enabled": True,
        "subagents": [],
    }


@pytest.mark.anyio
async def test_get_session_vercel_includes_persisted_artifacts() -> None:
    session_stub = _agent_session_stub()
    artifact = CaseArtifact(
        id=str(session_stub.entity_id),
        title="Investigate suspicious login",
        severity=CaseSeverity.HIGH,
        status=CaseStatus.NEW,
    )
    session_stub.artifacts = [artifact.model_dump(mode="json")]
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=session_stub),
        list_messages=AsyncMock(return_value=[]),
        list_artifacts=Mock(return_value=[artifact]),
    )

    with patch(
        "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
    ):
        raw_get_session_vercel = cast(Any, get_session_vercel).__wrapped__
        response = await raw_get_session_vercel(
            session_id=session_stub.id,
            role=_read_role(session_stub.workspace_id),
            session=AsyncMock(),
        )

    payload = response.model_dump(mode="json")
    assert payload["messages"] == []
    assert payload["artifacts"] == [
        {
            "type": "case",
            "id": str(session_stub.entity_id),
            "title": "Investigate suspicious login",
            "scope": None,
            "severity": "high",
            "status": "new",
        }
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", [get_session, get_session_vercel])
@pytest.mark.parametrize("related", [False, True])
async def test_session_history_remains_readable_without_entitlement(
    endpoint: Any, related: bool
) -> None:
    session_stub = _agent_session_stub(
        entity_type=(
            AgentSessionEntity.APPROVAL
            if related
            else AgentSessionEntity.WORKSPACE_CHAT
        ),
        forked_from_session_id=uuid.uuid4() if related else None,
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=session_stub),
        get_workspace_chat_session_ids=AsyncMock(return_value={session_stub.id}),
        list_messages=AsyncMock(return_value=[]),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        _without_workspace_chat_entitlement(),
    ):
        response = await endpoint.__wrapped__(
            session_id=session_stub.id,
            role=_read_role(session_stub.workspace_id),
            session=AsyncMock(),
        )
    assert response.is_readonly is True
    fake_svc.list_messages.assert_awaited_once_with(session_stub.id, with_authors=True)
    fake_svc.get_workspace_chat_session_ids.assert_awaited_once_with([session_stub.id])


@pytest.mark.anyio
async def test_remove_session_artifact_removes_and_returns_artifacts() -> None:
    session_stub = _agent_session_stub()
    artifact = CaseArtifact(
        id="case-2",
        title="Investigate suspicious login",
        severity=CaseSeverity.HIGH,
        status=CaseStatus.NEW,
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        is_legacy_session=AsyncMock(return_value=False),
        get_session=AsyncMock(return_value=session_stub),
        remove_artifact=AsyncMock(return_value=[artifact]),
    )

    with patch(
        "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
    ):
        raw_remove_session_artifact = cast(Any, remove_session_artifact).__wrapped__
        response = await raw_remove_session_artifact(
            session_id=session_stub.id,
            artifact_type="case",
            artifact_id="case-1",
            role=_read_role(session_stub.workspace_id),
            session=AsyncMock(),
        )

    fake_svc.remove_artifact.assert_awaited_once_with(
        session_stub.id,
        artifact_type="case",
        artifact_id="case-1",
    )
    assert response.model_dump(mode="json") == {
        "artifacts": [
            {
                "type": "case",
                "id": "case-2",
                "title": "Investigate suspicious login",
                "scope": None,
                "severity": "high",
                "status": "new",
            }
        ]
    }


def _execute_role(workspace_id: uuid.UUID) -> Role:
    return Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )


def _fake_stream() -> SimpleNamespace:
    return SimpleNamespace(
        error=AsyncMock(return_value=None),
        done=AsyncMock(return_value=None),
        append=AsyncMock(return_value=None),
        sse=Mock(return_value=_empty_event_stream()),
    )


async def _call_send_message(
    fake_svc: SimpleNamespace,
    fake_stream: SimpleNamespace,
    *,
    session_id: uuid.UUID,
    request: Any,
    role: Role,
) -> tuple[Any, AsyncMock]:
    db_session = fake_svc.session
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ) as with_session_mock,
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ) as stream_new_mock,
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        response = await raw_send_message(
            session_id=session_id,
            request=request,
            role=role,
            http_request=cast(
                Any,
                SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
            ),
            session=db_session,
        )
    with_session_mock.assert_called_once_with(role=role, session=db_session)
    return response, stream_new_mock


@pytest.mark.anyio
@pytest.mark.parametrize("rotated", [True, False])
async def test_send_message_continue_attaches_rotated_stream_or_finishes(
    rotated: bool,
) -> None:
    """Continuation attaches the stream id run_turn rotated to.

    A no-op continuation (run_turn returns None) never attaches Redis: replaying
    the stale pre-approval buffer at 0-0 would duplicate the turn prefix, so the
    router returns an immediately-finished SSE response instead.
    """
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    run_id = uuid.uuid4()
    rotated_stream_id = uuid.uuid4()
    agent_session = _agent_session_stub(
        id=session_id,
        workspace_id=workspace_id,
        active_stream_id=uuid.uuid4(),
        curr_run_id=run_id,
    )
    role = _execute_role(workspace_id)
    request = ContinueRunRequest(
        decisions=[ApprovalDecision(tool_call_id="tool_call_123", action="approve")],
        source="inbox",
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=agent_session),
        get_session=AsyncMock(return_value=agent_session),
        run_turn=AsyncMock(
            return_value=ChatResponse(
                stream_url="/stream",
                chat_id=session_id,
                active_stream_id=rotated_stream_id,
                curr_run_id=run_id,
            )
            if rotated
            else None
        ),
        build_initial_artifact=AsyncMock(return_value=None),
    )
    fake_stream = _fake_stream()

    response, stream_new_mock = await _call_send_message(
        fake_svc, fake_stream, session_id=session_id, request=request, role=role
    )

    assert isinstance(response, StreamingResponse)
    fake_svc.validate_turn_request.assert_awaited_once_with(
        session_id=session_id,
        request=request,
    )
    fake_svc.get_session.assert_not_awaited()
    # run_turn is called without a pre-minted id; it rotates internally.
    fake_svc.run_turn.assert_awaited_once_with(
        session_id=session_id,
        request=request,
        active_stream_id=None,
        validated_session=agent_session,
    )
    if not rotated:
        stream_new_mock.assert_not_awaited()
        frames = [chunk async for chunk in response.body_iterator]
        assert "data:" in "".join(str(f) for f in frames)
        return
    stream_new_mock.assert_awaited_once_with(
        session_id=session_id,
        workspace_id=workspace_id,
        stream_id=rotated_stream_id,
    )
    fake_stream.sse.assert_called_once()
    # Fresh stream is suffix-only, so attach from the start (0-0), not "$".
    assert fake_stream.sse.call_args.kwargs["last_id"] == "0-0"


@pytest.mark.anyio
@pytest.mark.parametrize("is_first_prompt", [False, True])
async def test_send_message_new_turn_uses_fresh_per_turn_stream(
    is_first_prompt: bool,
) -> None:
    """A new turn mints one stream id for the stream key and run_turn.

    The bubble id comes from the run id run_turn returns, not the re-read session
    row, because a fast finalize_turn may already have cleared curr_run_id. Only
    the first prompt appends the initial entity artifact.
    """
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    run_id = uuid.uuid4()
    agent_session = _agent_session_stub(
        id=session_id, workspace_id=workspace_id, curr_run_id=None
    )
    artifact = CaseArtifact(
        id=str(agent_session.entity_id),
        title="Investigate suspicious login",
        severity=CaseSeverity.HIGH,
        status=CaseStatus.NEW,
    )
    role = _execute_role(workspace_id)
    request = VercelChatRequest(
        message=UIMessage(
            id="msg-1",
            role="user",
            parts=[{"type": "text", "text": "hello"}],
        ),
        model="gpt-4o-mini",
        model_provider="openai",
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=agent_session),
        get_session=AsyncMock(return_value=agent_session),
        run_turn=AsyncMock(
            return_value=ChatResponse(
                stream_url="/stream",
                chat_id=session_id,
                curr_run_id=run_id,
            )
        ),
        is_first_prompt_for_session=AsyncMock(return_value=is_first_prompt),
        build_initial_artifact=AsyncMock(return_value=artifact),
        apply_artifact_side_effects=AsyncMock(return_value=[artifact]),
    )
    fake_stream = _fake_stream()

    response, stream_new_mock = await _call_send_message(
        fake_svc, fake_stream, session_id=session_id, request=request, role=role
    )

    assert isinstance(response, StreamingResponse)
    fake_svc.is_first_prompt_for_session.assert_awaited_once_with(session_id)
    fake_stream.sse.assert_called_once()
    assert fake_stream.sse.call_args.kwargs["last_id"] == "0-0"
    assert fake_stream.sse.call_args.kwargs["message_id"] == f"{session_id}:{run_id}"
    await_args = stream_new_mock.await_args
    assert await_args is not None
    new_call_kwargs = await_args.kwargs
    assert new_call_kwargs["session_id"] == session_id
    assert new_call_kwargs["workspace_id"] == workspace_id
    minted_stream_id = new_call_kwargs["stream_id"]
    assert isinstance(minted_stream_id, uuid.UUID)
    fake_svc.run_turn.assert_awaited_once_with(
        session_id=session_id,
        request=request,
        active_stream_id=minted_stream_id,
        is_first_prompt=is_first_prompt,
        validated_session=agent_session,
    )
    if not is_first_prompt:
        fake_svc.build_initial_artifact.assert_not_awaited()
        fake_svc.apply_artifact_side_effects.assert_not_awaited()
        fake_stream.append.assert_not_awaited()
        return
    fake_svc.build_initial_artifact.assert_awaited_once_with(agent_session)
    fake_stream.append.assert_awaited_once()
    artifact_event = fake_stream.append.await_args.args[0]
    assert isinstance(artifact_event, UnifiedStreamEvent)
    assert artifact_event.type is StreamEventType.ARTIFACT
    assert artifact_event.artifact_data is not None
    assert artifact_event.artifact_data.op == "upsert"
    assert artifact_event.artifact_data.artifact == {
        "type": "case",
        "id": str(agent_session.entity_id),
        "title": "Investigate suspicious login",
        "severity": "high",
        "status": "new",
    }
    apply_args = fake_svc.apply_artifact_side_effects.await_args.args
    assert apply_args[0] == session_id
    assert len(apply_args[1]) == 1
    assert apply_args[1][0].op == "upsert"
    assert apply_args[1][0].artifact == artifact


@pytest.mark.anyio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_send_message_new_turn_preserves_only_uncertain_dispatch(
    uncertain: bool,
) -> None:
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    agent_session = _agent_session_stub(id=session_id, workspace_id=workspace_id)
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    request = VercelChatRequest(
        message=UIMessage(
            id="msg-1",
            role="user",
            parts=[{"type": "text", "text": "hello"}],
        ),
        model="gpt-4o-mini",
        model_provider="openai",
    )

    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=agent_session),
        get_session=AsyncMock(return_value=agent_session),
        run_turn=AsyncMock(
            side_effect=SessionDispatchUncertain("uncertain")
            if uncertain
            else RuntimeError("temporal unavailable")
        ),
        is_first_prompt_for_session=AsyncMock(return_value=False),
        build_initial_artifact=AsyncMock(return_value=None),
        clear_active_turn=AsyncMock(return_value=None),
    )
    fake_stream = SimpleNamespace(
        error=AsyncMock(return_value=None),
        done=AsyncMock(return_value=None),
        sse=Mock(return_value=_empty_event_stream()),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ),
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_send_message(
                session_id=session_id,
                request=request,
                role=role,
                http_request=cast(
                    Any,
                    SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
                ),
                session=fake_svc.session,
            )

    assert exc_info.value.status_code == 500
    fake_svc.is_first_prompt_for_session.assert_awaited_once_with(session_id)
    fake_svc.build_initial_artifact.assert_not_awaited()
    fake_svc.run_turn.assert_awaited_once()
    if uncertain:
        # A lost start acknowledgement must not truncate a possibly live reply.
        fake_stream.error.assert_not_awaited()
        fake_stream.done.assert_not_awaited()
        fake_svc.clear_active_turn.assert_not_awaited()
    else:
        fake_stream.error.assert_awaited_once()
        fake_stream.done.assert_awaited_once()
        fake_svc.clear_active_turn.assert_awaited_once()
        clear_call = fake_svc.clear_active_turn.await_args
        assert clear_call.args == (session_id,)
        assert isinstance(clear_call.kwargs["expected_stream_id"], uuid.UUID)
    fake_stream.sse.assert_not_called()


@pytest.mark.anyio
async def test_send_message_maps_conflicting_decision_to_409() -> None:
    """A decision contradicting a recorded one is a conflict, not a 500."""
    session_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    request = ContinueRunRequest(
        decisions=[ApprovalDecision(tool_call_id="tool_call_123", action="deny")],
        source="slack",
    )

    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=Mock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(
            return_value=_agent_session_stub(curr_run_id=None, created_by=None)
        ),
        run_turn=AsyncMock(
            side_effect=TracecatConflictError(
                "Approval decision conflicts with a decision already recorded"
                " for tool call tool_call_123"
            )
        ),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router._require_workspace_chat_entitlement_for_session_tree",
            AsyncMock(return_value=None),
        ),
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_send_message(
                session_id=session_id,
                request=request,
                role=role,
                http_request=cast(
                    Any,
                    SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
                ),
                session=fake_svc.session,
            )

    assert exc_info.value.status_code == 409
    assert "already recorded" in str(exc_info.value.detail)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (
            AgentProviderCredentialsNotFoundError(
                "No credentials found for provider 'example'. "
                "Please configure credentials for this provider first."
            ),
            status.HTTP_409_CONFLICT,
        ),
        (TracecatNotFoundError("Agent preset not found"), status.HTTP_404_NOT_FOUND),
    ],
)
async def test_send_message_maps_missing_provider_credentials_to_409(
    exc: TracecatNotFoundError, expected_status: int
) -> None:
    """Missing provider credentials are a 409; other not-found errors from turn
    start stay 404. The pre-stream 404 path is covered by
    test_send_message_does_not_reset_stream_when_validation_fails."""
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    agent_session = _agent_session_stub(id=session_id, workspace_id=workspace_id)
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    request = VercelChatRequest(
        message=UIMessage(
            id="msg-1",
            role="user",
            parts=[{"type": "text", "text": "hello"}],
        ),
        model="gemini-2.5-flash",
        model_provider="gemini",
    )

    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=agent_session),
        get_session=AsyncMock(return_value=agent_session),
        run_turn=AsyncMock(side_effect=exc),
        is_first_prompt_for_session=AsyncMock(return_value=False),
        build_initial_artifact=AsyncMock(return_value=None),
        clear_active_turn=AsyncMock(return_value=None),
    )
    fake_stream = SimpleNamespace(
        error=AsyncMock(return_value=None),
        done=AsyncMock(return_value=None),
        sse=Mock(return_value=_empty_event_stream()),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ),
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_send_message(
                session_id=session_id,
                request=request,
                role=role,
                http_request=cast(
                    Any,
                    SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
                ),
                session=fake_svc.session,
            )

    assert exc_info.value.status_code == expected_status
    assert exc_info.value.detail == str(exc)
    # Nothing runs: the turn's stream and reservation are rolled back.
    fake_svc.clear_active_turn.assert_awaited_once()
    fake_stream.sse.assert_not_called()


@pytest.mark.anyio
async def test_send_message_maps_missing_default_model_to_409_with_code() -> None:
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    agent_session = _agent_session_stub(id=session_id, workspace_id=workspace_id)
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    request = VercelChatRequest(
        message=UIMessage(
            id="msg-1",
            role="user",
            parts=[{"type": "text", "text": "hello"}],
        ),
        model="gpt-5-mini",
        model_provider="openai",
    )
    exc = PresetDefaultModelUnavailableError(
        "This agent uses the workspace default model, but your organization "
        "has no default model set. Choose a default model in organization "
        "agent settings.",
        detail={"code": "default_model_not_set"},
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=agent_session),
        get_session=AsyncMock(return_value=agent_session),
        run_turn=AsyncMock(side_effect=exc),
        is_first_prompt_for_session=AsyncMock(return_value=False),
        build_initial_artifact=AsyncMock(return_value=None),
        clear_active_turn=AsyncMock(return_value=None),
    )
    fake_stream = SimpleNamespace(
        error=AsyncMock(return_value=None),
        done=AsyncMock(return_value=None),
        sse=Mock(return_value=_empty_event_stream()),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ),
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_send_message(
                session_id=session_id,
                request=request,
                role=role,
                http_request=cast(
                    Any,
                    SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
                ),
                session=fake_svc.session,
            )

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert exc_info.value.detail == str(exc)
    fake_svc.clear_active_turn.assert_awaited_once()
    fake_stream.sse.assert_not_called()


@pytest.mark.anyio
async def test_send_message_rejects_teammate_session() -> None:
    session_id = uuid.uuid4()
    role = Role(
        type="user",
        service_id="tracecat-api",
        user_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    request = ContinueRunRequest(
        decisions=[ApprovalDecision(tool_call_id="tool_call_123", action="deny")],
        source="inbox",
    )
    fake_svc = SimpleNamespace(
        session_access=_session_access(role),
        session=Mock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(
            return_value=SimpleNamespace(
                id=session_id,
                curr_run_id=None,
                created_by=uuid.uuid4(),
                entity_type=AgentSessionEntity.AGENT_PRESET,
            )
        ),
        run_turn=AsyncMock(),
    )

    with patch(
        "tracecat.agent.session.router.AgentSessionService.with_session",
        return_value=_AsyncContext(fake_svc),
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_send_message(
                session_id=session_id,
                request=request,
                role=role,
                http_request=cast(
                    Any,
                    SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
                ),
                session=fake_svc.session,
            )

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
    assert exc_info.value.detail == {
        "code": "session_read_only",
        "message": "Teammate sessions are read-only.",
    }
    fake_svc.run_turn.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("deciding", [True, False])
@pytest.mark.parametrize(
    ("entity_type", "ownerless", "may_message", "may_decide"),
    [
        # A channel-started session belongs to the workspace.
        (AgentSessionEntity.EXTERNAL_CHANNEL, True, True, True),
        (AgentSessionEntity.EXTERNAL_CHANNEL, False, False, False),
        # A workflow-started session belongs to the workspace.
        (AgentSessionEntity.WORKFLOW, True, True, True),
        (AgentSessionEntity.WORKFLOW, False, True, True),
        (AgentSessionEntity.CASE, False, False, False),
        (AgentSessionEntity.AGENT_PRESET, False, False, False),
    ],
)
async def test_a_teammate_may_message_or_decide_only_on_shared_sessions(
    entity_type: AgentSessionEntity,
    ownerless: bool,
    may_message: bool,
    may_decide: bool,
    deciding: bool,
) -> None:
    agent_session = _agent_session_stub(
        entity_type=entity_type, created_by=None if ownerless else uuid.uuid4()
    )
    role = _teammate_role(agent_session.workspace_id, EXECUTE_ONLY)
    request = (
        ContinueRunRequest(
            decisions=[ApprovalDecision(tool_call_id="tool_call_123", action="approve")]
        )
        if deciding
        else _vercel_chat_request()
    )
    allowed = may_decide if deciding else may_message
    fake_svc = SimpleNamespace(
        session_access=_session_access(role),
        session=Mock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=agent_session),
        # Reaching the turn is enough: the access gate already passed.
        run_turn=AsyncMock(side_effect=TracecatConflictError("already recorded")),
        is_first_prompt_for_session=AsyncMock(return_value=False),
        clear_active_turn=AsyncMock(),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch("tracecat.agent.session.router.AgentStream.new", AsyncMock()),
        patch(
            "tracecat.agent.session.router._require_workspace_chat_entitlement_for_session_tree",
            AsyncMock(return_value=None),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await cast(Any, send_message).__wrapped__(
            session_id=agent_session.id,
            request=request,
            role=role,
            http_request=cast(
                Any,
                SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
            ),
            session=fake_svc.session,
        )

    assert exc_info.value.status_code == (409 if allowed else 403)
    assert fake_svc.run_turn.await_count == (1 if allowed else 0)


@pytest.mark.anyio
async def test_send_message_skips_legacy_lookup_for_agent_session() -> None:
    """Agent sessions skip the legacy chat table lookup on the hot path."""
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    run_id = uuid.uuid4()
    agent_session = _agent_session_stub(id=session_id, workspace_id=workspace_id)
    role = _execute_role(workspace_id)
    request = _vercel_chat_request()
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=agent_session),
        run_turn=AsyncMock(
            return_value=ChatResponse(
                stream_url="/stream",
                chat_id=session_id,
                curr_run_id=run_id,
            )
        ),
        is_first_prompt_for_session=AsyncMock(return_value=False),
        build_initial_artifact=AsyncMock(return_value=None),
    )

    await _call_send_message(
        fake_svc, _fake_stream(), session_id=session_id, request=request, role=role
    )

    fake_svc.is_legacy_session.assert_not_awaited()


@pytest.mark.anyio
async def test_send_message_rejects_legacy_chat_when_agent_session_missing() -> None:
    """Legacy chats still return 403 via real validate_turn_request -> is_legacy_session."""
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    role = _execute_role(workspace_id)
    db_session = AsyncMock()
    svc = AgentSessionService(db_session, role=role)

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(svc),
        ),
        patch.object(svc, "get_session", AsyncMock(return_value=None)),
        patch.object(
            svc,
            "get_legacy_chat",
            AsyncMock(return_value=SimpleNamespace(id=session_id)),
        ) as legacy_mock,
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_send_message(
                session_id=session_id,
                request=_vercel_chat_request(),
                role=role,
                http_request=cast(
                    Any,
                    SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
                ),
                session=db_session,
            )

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
    assert "Legacy chat sessions are read-only" in str(exc_info.value.detail)
    legacy_mock.assert_awaited_once_with(session_id)


@pytest.mark.anyio
async def test_run_turn_uses_validated_session_without_revalidating() -> None:
    """Passing validated_session avoids repeating validate_turn_request in run_turn."""
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    role = _execute_role(workspace_id)
    agent_session = _agent_session_stub(id=session_id, workspace_id=workspace_id)
    svc = AgentSessionService(AsyncMock(), role=role)
    request = _vercel_chat_request()

    with (
        patch.object(
            svc, "validate_turn_request", AsyncMock(return_value=agent_session)
        ) as validate_mock,
        patch.object(svc, "_prompt_origin_run_id", AsyncMock(return_value=None)),
        patch.object(svc, "_start_new_turn", AsyncMock(return_value=None)),
    ):
        await svc.run_turn(
            session_id=session_id,
            request=request,
            validated_session=cast(Any, agent_session),
        )
        validate_mock.assert_not_awaited()

        other_session = _agent_session_stub(id=uuid.uuid4(), workspace_id=workspace_id)
        with pytest.raises(ValueError, match="does not match session_id"):
            await svc.run_turn(
                session_id=session_id,
                request=request,
                validated_session=cast(Any, other_session),
            )
        validate_mock.assert_not_awaited()

        foreign_workspace_session = _agent_session_stub(
            id=session_id, workspace_id=uuid.uuid4()
        )
        with pytest.raises(ValueError, match="does not match session_id"):
            await svc.run_turn(
                session_id=session_id,
                request=request,
                validated_session=cast(Any, foreign_workspace_session),
            )
        validate_mock.assert_not_awaited()

        await svc.run_turn(
            session_id=session_id,
            request=request,
        )
        validate_mock.assert_awaited_once_with(
            session_id=session_id,
            request=request,
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (TracecatNotFoundError("No active workflow run"), 404),
        (TracecatValidationError("Subagent preset uses manual approvals"), 400),
    ],
)
async def test_send_message_does_not_reset_stream_when_validation_fails(
    error: Exception, status_code: int
) -> None:
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    request = ContinueRunRequest(
        decisions=[
            ApprovalDecision(
                tool_call_id="tool_call_123",
                action="approve",
            )
        ],
        source="inbox",
    )

    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(side_effect=error),
        run_turn=AsyncMock(return_value=None),
    )
    fake_stream = SimpleNamespace(
        error=AsyncMock(return_value=None),
        done=AsyncMock(return_value=None),
        sse=Mock(return_value=_empty_event_stream()),
    )

    db_session = AsyncMock()
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ) as with_session_mock,
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ) as stream_new_mock,
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_send_message(
                session_id=session_id,
                request=request,
                role=role,
                http_request=cast(
                    Any,
                    SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
                ),
                session=db_session,
            )

    assert exc_info.value.status_code == status_code
    assert exc_info.value.detail == str(error)
    with_session_mock.assert_called_once_with(role=role, session=db_session)
    # The stream is created only after validation passes, so a validation
    # failure never mints a stream.
    stream_new_mock.assert_not_awaited()
    fake_stream.sse.assert_not_called()
    fake_svc.run_turn.assert_not_awaited()


@pytest.mark.anyio
async def test_send_message_refuses_a_revoked_backend_with_403_and_no_stream() -> None:
    session_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    refusal = EntitlementRequired(
        "agent_runtime_preview", message=SESSION_BACKEND_NOT_ENTITLED_MESSAGE
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(side_effect=refusal),
        run_turn=AsyncMock(return_value=None),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router.AgentStream.new", AsyncMock()
        ) as stream_new_mock,
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        with pytest.raises(EntitlementRequired) as exc_info:
            await raw_send_message(
                session_id=session_id,
                request=VercelChatRequest(
                    message=UIMessage(
                        id="msg-1",
                        role="user",
                        parts=[{"type": "text", "text": "Hello"}],
                    )
                ),
                role=role,
                http_request=cast(
                    Any,
                    SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
                ),
                session=AsyncMock(),
            )

    # Refused before any stream or turn state exists.
    stream_new_mock.assert_not_awaited()
    fake_svc.run_turn.assert_not_awaited()
    response = entitlement_exception_handler(
        StarletteRequest(
            {
                "type": "http",
                "method": "POST",
                "path": "/agent/sessions",
                "headers": [],
                "client": None,
            }
        ),
        exc_info.value,
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert orjson.loads(bytes(response.body)) == {
        "type": "EntitlementRequired",
        "message": SESSION_BACKEND_NOT_ENTITLED_MESSAGE,
        "detail": {"entitlement": "agent_runtime_preview"},
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    "relationship", ["spawned_by_session_id", "forked_from_session_id"]
)
async def test_send_message_requires_entitlement_for_workspace_chat_parent(
    relationship: str,
) -> None:
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    parent_session = _agent_session_stub(
        workspace_id=workspace_id,
        entity_type=AgentSessionEntity.WORKSPACE_CHAT,
    )
    child_session = _agent_session_stub(
        id=session_id,
        workspace_id=workspace_id,
        entity_type=AgentSessionEntity.APPROVAL,
        **{relationship: parent_session.id},
    )
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    request = ContinueRunRequest(
        decisions=[
            ApprovalDecision(
                tool_call_id="tool_call_123",
                action="approve",
            )
        ],
        source="inbox",
    )

    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=child_session),
        get_session=AsyncMock(return_value=parent_session),
        run_turn=AsyncMock(return_value=None),
    )
    fake_stream = SimpleNamespace(
        error=AsyncMock(return_value=None),
        done=AsyncMock(return_value=None),
        sse=Mock(return_value=_empty_event_stream()),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(side_effect=_deny_workspace_chat_entitlement),
        ),
    ):
        raw_send_message = cast(Any, send_message).__wrapped__
        with pytest.raises(EntitlementRequired):
            await raw_send_message(
                session_id=session_id,
                request=request,
                role=role,
                http_request=cast(
                    Any,
                    SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
                ),
                session=fake_svc.session,
            )

    fake_svc.run_turn.assert_not_awaited()


@pytest.mark.anyio
async def test_fork_session_requires_entitlement_for_workspace_chat_parent() -> None:
    parent_session = _agent_session_stub(entity_type=AgentSessionEntity.WORKSPACE_CHAT)
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=parent_session.workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=parent_session),
        fork_session=AsyncMock(return_value=None),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService",
            return_value=fake_svc,
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(side_effect=_deny_workspace_chat_entitlement),
        ),
    ):
        raw_fork_session = cast(Any, fork_session).__wrapped__
        with pytest.raises(EntitlementRequired):
            await raw_fork_session(
                session_id=parent_session.id,
                role=role,
                session=AsyncMock(),
                request=AgentSessionForkRequest(
                    entity_type=AgentSessionEntity.APPROVAL,
                ),
            )

    fake_svc.fork_session.assert_not_awaited()


@pytest.mark.anyio
async def test_fork_session_maps_backend_rejection_to_bad_request() -> None:
    source_session = _agent_session_stub(entity_type=AgentSessionEntity.CASE)
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=source_session.workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=source_session),
        fork_session=AsyncMock(
            side_effect=TracecatValidationError("Pi sessions do not support forks yet")
        ),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService",
            return_value=fake_svc,
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
    ):
        raw_fork_session = cast(Any, fork_session).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_fork_session(
                session_id=source_session.id,
                role=role,
                session=AsyncMock(),
                request=None,
            )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert exc_info.value.detail == "Pi sessions do not support forks yet"


@pytest.mark.anyio
async def test_cancel_session_requires_entitlement_for_workspace_chat_parent() -> None:
    agent_session = _agent_session_stub(
        entity_type=AgentSessionEntity.WORKSPACE_CHAT,
        curr_run_id=uuid.uuid4(),
    )
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=agent_session.workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=agent_session),
        request_cancel=AsyncMock(return_value=None),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService",
            return_value=fake_svc,
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(side_effect=_deny_workspace_chat_entitlement),
        ),
    ):
        raw_cancel_session = cast(Any, cancel_session).__wrapped__
        with pytest.raises(EntitlementRequired):
            await raw_cancel_session(
                session_id=agent_session.id,
                role=role,
                session=AsyncMock(),
                request=AgentSessionCancelRequest(),
            )

    fake_svc.request_cancel.assert_not_awaited()


def _make_stream_role(workspace_id: uuid.UUID) -> Role:
    return Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:read"}),
    )


def _stream_state(
    *,
    lifecycle: TurnLifecycle,
    curr_run_id: uuid.UUID | None,
    active_stream_id: uuid.UUID | None,
    has_live_stream: bool,
) -> SimpleNamespace:
    return SimpleNamespace(
        lifecycle=lifecycle,
        curr_run_id=curr_run_id,
        active_stream_id=active_stream_id,
        has_live_stream=has_live_stream,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("lifecycle", "has_live_stream", "headers", "expected"),
    [
        pytest.param(TurnLifecycle.NONE, False, {}, "no_content", id="no_turn"),
        pytest.param(
            TurnLifecycle.COMPLETED,
            False,
            {"Last-Event-ID": "1-0"},
            "no_content",
            id="completed",
        ),
        pytest.param(
            TurnLifecycle.RUNNING, False, {}, "no_content", id="pending_approvals"
        ),
        pytest.param(TurnLifecycle.FAILED, False, {}, "finished", id="failed"),
        pytest.param(TurnLifecycle.RUNNING, True, {}, "replay", id="running"),
        pytest.param(
            TurnLifecycle.RUNNING,
            True,
            {"Last-Event-ID": "1234-0:0"},
            "replay",
            id="running_ignores_cursor",
        ),
    ],
)
async def test_stream_session_events_lifecycle(
    lifecycle: TurnLifecycle,
    has_live_stream: bool,
    headers: dict[str, str],
    expected: str,
) -> None:
    """Map the turn lifecycle to the stream response.

    - No turn, a completed turn, or a turn paused on approvals (no live stream)
      returns 204 so the client renders DB history.
    - A failed turn emits a finishing stream so clients don't hang.
    - A running turn always replays from 0-0, ignoring Last-Event-ID: the
      mid-turn DB load hides the active run's rows, so a partial cursor resume
      would drop everything before the cursor.
    """
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    role = _make_stream_role(workspace_id)
    run_id = None if lifecycle is TurnLifecycle.NONE else uuid.uuid4()
    stream_id = (
        None
        if lifecycle in (TurnLifecycle.NONE, TurnLifecycle.COMPLETED)
        else uuid.uuid4()
    )
    fake_session = SimpleNamespace(
        id=session_id,
        parent_session_id=None,
        spawned_by_session_id=None,
        imported_at=None,
        forked_from_session_id=None,
        entity_type=AgentSessionEntity.AGENT_PRESET,
        last_stream_id=None,
        active_stream_id=stream_id,
        curr_run_id=run_id,
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        get_session=AsyncMock(return_value=fake_session),
        get_stream_resume_state=AsyncMock(
            return_value=_stream_state(
                lifecycle=lifecycle,
                curr_run_id=run_id,
                active_stream_id=stream_id,
                has_live_stream=has_live_stream,
            )
        ),
    )
    fake_stream = SimpleNamespace(sse=Mock(return_value=_empty_event_stream()))
    finished_sse = Mock(return_value=_empty_event_stream())

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ) as stream_new_mock,
        patch(
            "tracecat.agent.session.router.AgentStream.finished_sse",
            finished_sse,
        ),
    ):
        raw = cast(Any, stream_session_events).__wrapped__
        response = await raw(
            role=role,
            request=SimpleNamespace(
                headers=headers, is_disconnected=AsyncMock(return_value=False)
            ),
            session_id=session_id,
            format="vercel",
        )

    fake_svc.get_stream_resume_state.assert_awaited_once_with(fake_session)
    if expected == "no_content":
        assert isinstance(response, Response)
        assert response.status_code == status.HTTP_204_NO_CONTENT
        fake_stream.sse.assert_not_called()
        finished_sse.assert_not_called()
    elif expected == "finished":
        assert isinstance(response, StreamingResponse)
        finished_sse.assert_called_once_with(
            format="vercel", message_id=f"{session_id}:{run_id}"
        )
        fake_stream.sse.assert_not_called()
    else:
        assert isinstance(response, StreamingResponse)
        fake_stream.sse.assert_called_once()
        assert fake_stream.sse.call_args.kwargs["last_id"] == "0-0"
        assert fake_stream.sse.call_args.kwargs["resume_from"] is None
        assert (
            fake_stream.sse.call_args.kwargs["message_id"] == f"{session_id}:{run_id}"
        )
        stream_new_mock.assert_awaited_with(
            session_id=session_id, workspace_id=workspace_id, stream_id=stream_id
        )


@pytest.mark.anyio
async def test_stream_session_events_reads_legacy_workspace_chat_without_entitlement() -> (
    None
):
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    role = _make_stream_role(workspace_id)

    legacy_chat = SimpleNamespace(
        entity_type=AgentSessionEntity.WORKSPACE_CHAT,
        last_stream_id="1234-0",
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        get_session=AsyncMock(return_value=None),
        get_legacy_chat=AsyncMock(return_value=legacy_chat),
    )
    fake_stream = SimpleNamespace(sse=Mock(return_value=_empty_event_stream()))

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(side_effect=_deny_workspace_chat_entitlement),
        ),
    ):
        raw = cast(Any, stream_session_events).__wrapped__
        response = await raw(
            role=role,
            request=SimpleNamespace(
                headers={"Last-Event-ID": "1234-0"},
                is_disconnected=AsyncMock(return_value=False),
            ),
            session_id=session_id,
        )

    assert isinstance(response, StreamingResponse)
    fake_stream.sse.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", [get_session, get_session_vercel])
async def test_session_read_surfaces_history_failure(endpoint) -> None:
    session_stub = _agent_session_stub(
        backend_id="uninstalled", harness_type="custom_harness"
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=session_stub),
        list_messages=AsyncMock(
            side_effect=TracecatServiceError(
                "Cannot read session history because its backend is not installed"
            )
        ),
        list_artifacts=Mock(return_value=[]),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        pytest.raises(TracecatServiceError, match="backend is not installed"),
    ):
        await cast(Any, endpoint).__wrapped__(
            session_id=session_stub.id,
            role=_read_role(session_stub.workspace_id),
            session=AsyncMock(),
        )


@pytest.mark.anyio
@pytest.mark.parametrize("backend_state", ["missing", "disabled"])
async def test_create_session_rejects_unavailable_backend_with_bad_request(
    backend_state: str,
) -> None:
    db = AsyncMock()
    provider = DefaultBackend()
    with (
        patch.object(
            registry,
            "get_agent_backends",
            return_value={} if backend_state == "missing" else {"external": provider},
        ),
        patch.object(provider, "is_enabled", return_value=False),
        patch(
            "tracecat.agent.backends.access.is_org_entitled",
            AsyncMock(return_value=True),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await cast(Any, create_session).__wrapped__(
            request=AgentSessionCreate(
                entity_type=AgentSessionEntity.AGENT_PRESET,
                entity_id=uuid.uuid4(),
                backend_id="external",
            ),
            role=_read_role(uuid.uuid4()),
            session=db,
        )
    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert exc_info.value.detail == "Agent backend is unavailable"
    db.commit.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("entitled", "expected"), [(False, ["oss"]), (True, ["oss", "external"])]
)
async def test_list_agent_backends_hides_non_default_without_entitlement(
    entitled: bool, expected: list[str]
) -> None:
    with (
        patch(
            "tracecat.agent.session.router.get_agent_backends",
            return_value={"oss": DefaultBackend(), "external": DefaultBackend()},
        ),
        patch(
            "tracecat.agent.backends.access.is_org_entitled",
            AsyncMock(return_value=entitled),
        ),
    ):
        backends = await cast(Any, list_agent_backends).__wrapped__(
            role=_read_role(uuid.uuid4()), session=AsyncMock()
        )
    assert [backend.id for backend in backends] == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "params",
    [
        AgentSessionUpdate(backend_id="external"),
        AgentSessionUpdate(harness_type="another_harness"),
    ],
)
async def test_update_session_rejects_backend_changes_with_bad_request(
    params: AgentSessionUpdate,
) -> None:
    db = AsyncMock()
    agent_session = _agent_session_stub()
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.is_legacy_session",
            return_value=False,
        ),
        patch(
            "tracecat.agent.session.router.AgentSessionService.get_session",
            return_value=agent_session,
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await cast(Any, update_session).__wrapped__(
            session_id=agent_session.id,
            params=params,
            role=_read_role(agent_session.workspace_id),
            session=db,
        )
    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert exc_info.value.detail == "Start a new chat to change its backend"
    assert agent_session.backend_id == "oss"
    assert agent_session.harness_type == HarnessType.CLAUDE_CODE
    db.commit.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("is_child", [False, True])
@pytest.mark.parametrize("surface", ["create", "get", "vercel", "update", "fork"])
@pytest.mark.parametrize(
    "backend_state", ["enabled", "disabled", "missing", "unsupported"]
)
async def test_session_responses_derive_readonly_from_backend_state(
    surface: str, backend_state: str, is_child: bool
) -> None:
    session_stub = _agent_session_stub(
        backend_id="external",
        harness_type="unsupported" if backend_state == "unsupported" else "claude_code",
    )
    session_stub.spawned_by_session_id = uuid.uuid4() if is_child else None
    role = Role(
        type="user",
        service_id="tracecat-api",
        user_id=session_stub.created_by,
        workspace_id=session_stub.workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:read", "agent:execute"}),
    )
    provider = DefaultBackend()
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        is_legacy_session=AsyncMock(return_value=False),
        get_session=AsyncMock(return_value=session_stub),
        create_session=AsyncMock(return_value=session_stub),
        update_session=AsyncMock(return_value=session_stub),
        fork_session=AsyncMock(return_value=session_stub),
        list_messages=AsyncMock(return_value=[]),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch.object(
            registry,
            "get_agent_backends",
            return_value={} if backend_state == "missing" else {"external": provider},
        ),
        patch.object(provider, "is_enabled", return_value=backend_state != "disabled"),
    ):
        match surface:
            case "create":
                response = await cast(Any, create_session).__wrapped__(
                    request=AgentSessionCreate(
                        entity_type=session_stub.entity_type,
                        entity_id=session_stub.entity_id,
                        backend_id="external",
                    ),
                    role=role,
                    session=AsyncMock(),
                )
            case "update":
                response = await cast(Any, update_session).__wrapped__(
                    session_id=session_stub.id,
                    params=AgentSessionUpdate(title="Renamed chat"),
                    role=role,
                    session=AsyncMock(),
                )
                fake_svc.update_session.assert_awaited_once()
            case _:
                endpoint = {
                    "get": get_session,
                    "vercel": get_session_vercel,
                    "fork": fork_session,
                }[surface]
                response = await cast(Any, endpoint).__wrapped__(
                    session_id=session_stub.id, role=role, session=AsyncMock()
                )
    assert response.backend_id == "external"
    assert response.is_readonly is (is_child or backend_state != "enabled")


def _control_role(workspace_id: uuid.UUID) -> Role:
    return Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )


@pytest.mark.parametrize(
    "body,expected",
    [
        (
            {"type": "steer", "id": str(uuid.UUID(int=1)), "text": " Stop "},
            AgentSteerControl(type="steer", id=uuid.UUID(int=1), text="Stop"),
        ),
        (
            {
                "type": "steer",
                "id": str(uuid.UUID(int=4)),
                "text": "Follow up",
                "page_context": {"kind": "form", "id": str(uuid.UUID(int=5))},
            },
            AgentSteerControl(
                type="steer",
                id=uuid.UUID(int=4),
                text="Follow up",
                page_context=ChatPageContext(kind="form", id=uuid.UUID(int=5)),
            ),
        ),
        (
            {"type": "withdraw", "id": str(uuid.UUID(int=2))},
            AgentWithdrawControl(type="withdraw", id=uuid.UUID(int=2)),
        ),
        (
            {"type": "cancel", "id": str(uuid.UUID(int=3))},
            AgentCancelControl(type="cancel", id=uuid.UUID(int=3)),
        ),
    ],
    ids=["steer", "steer-with-page-context", "withdraw", "cancel"],
)
def test_control_session_dispatches_each_type_to_the_service(
    body: dict[str, Any],
    expected: AgentSteerControl | AgentWithdrawControl | AgentCancelControl,
) -> None:
    agent_session = _agent_session_stub(curr_run_id=uuid.uuid4())
    receipt = AgentControlReceipt(
        id=expected.id,
        type=expected.type,
        run_id=agent_session.curr_run_id,
        status="accepted",
    )
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=agent_session),
        control=AsyncMock(return_value=receipt),
    )
    app = FastAPI()
    app.include_router(router)
    role_dependency = get_args(WorkspaceActorRouteRole)[1].dependency
    app.dependency_overrides[role_dependency] = lambda: _control_role(
        agent_session.workspace_id
    )
    app.dependency_overrides[get_async_session] = lambda: AsyncMock()
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService",
            return_value=fake_svc,
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
        patch("tracecat.agent.session.router.logger") as logger,
        TestClient(app) as client,
    ):
        response = client.post(f"/agent/sessions/{agent_session.id}/control", json=body)

    assert response.status_code == 200
    assert AgentControlReceipt.model_validate(response.json()) == receipt
    fake_svc.control.assert_awaited_once_with(agent_session.id, expected)
    # Every control request is logged with its type.
    assert logger.info.call_args.kwargs["control_type"] == expected.type


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error,code,detail",
    [
        (
            TracecatConflictError(
                "Agent session does not have an active turn",
                detail={"lifecycle": "completed"},
            ),
            409,
            "Agent session does not have an active turn",
        ),
        (
            TracecatConflictError("This agent backend does not support withdrawing"),
            409,
            "This agent backend does not support withdrawing",
        ),
        (
            AgentControlRejected("Agent control operation failed"),
            409,
            "The turn is no longer running",
        ),
        (
            AgentControlUncertain("Agent control outcome is uncertain"),
            503,
            "Control outcome is unknown; retry with the same ID",
        ),
        (
            SessionDispatchUncertain("Dispatch requires reconciliation"),
            503,
            "Control outcome is unknown; retry with the same ID",
        ),
        (
            SessionAwaitingApprovalsError("Pending approvals"),
            400,
            "Pending approvals",
        ),
        (
            SubagentSessionReadOnlyError("Subagent sessions are read-only"),
            400,
            "Subagent sessions are read-only",
        ),
        (
            AgentProviderCredentialsNotFoundError("Configure provider credentials"),
            409,
            "Configure provider credentials",
        ),
    ],
)
async def test_control_session_maps_control_outcomes(
    error: Exception, code: int, detail: str
) -> None:
    agent_session = _agent_session_stub(curr_run_id=uuid.uuid4())
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=agent_session),
        control=AsyncMock(side_effect=error),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService",
            return_value=fake_svc,
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
    ):
        raw_control_session = cast(Any, control_session).__wrapped__
        with pytest.raises(HTTPException) as exc_info:
            await raw_control_session(
                session_id=agent_session.id,
                request=AgentSteerControl(type="steer", id=uuid.uuid4(), text="Stop"),
                role=_control_role(agent_session.workspace_id),
                session=AsyncMock(),
            )

    assert (exc_info.value.status_code, exc_info.value.detail) == (code, detail)


@pytest.mark.anyio
@pytest.mark.parametrize("error_kind", ["pydantic", "value_error"])
async def test_control_session_does_not_map_internal_value_errors_to_400(
    error_kind: str,
) -> None:
    agent_session = _agent_session_stub(curr_run_id=uuid.uuid4())
    internal_error: Exception
    if error_kind == "pydantic":
        try:
            AgentSteerControl.model_validate({"type": "steer"})
        except ValidationError as validation_error:
            internal_error = validation_error
        else:
            raise AssertionError("Expected ValidationError")
    else:
        internal_error = ValueError("Internal config resolution fault")
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=agent_session),
        control=AsyncMock(side_effect=internal_error),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService",
            return_value=fake_svc,
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
    ):
        raw_control_session = cast(Any, control_session).__wrapped__
        with pytest.raises(type(internal_error)):
            await raw_control_session(
                session_id=agent_session.id,
                request=AgentSteerControl(type="steer", id=uuid.uuid4(), text="Stop"),
                role=_control_role(agent_session.workspace_id),
                session=AsyncMock(),
            )


@pytest.mark.anyio
async def test_deprecated_cancel_route_calls_request_cancel() -> None:
    agent_session = _agent_session_stub(curr_run_id=uuid.uuid4())
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=agent_session),
        request_cancel=AsyncMock(return_value=None),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService",
            return_value=fake_svc,
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
    ):
        await cast(Any, cancel_session).__wrapped__(
            session_id=agent_session.id,
            role=_control_role(agent_session.workspace_id),
            session=AsyncMock(),
            request=None,
        )
    # The `cancel` control calls the same method (see test_agent_backends).
    fake_svc.request_cancel.assert_awaited_once_with(
        agent_session.id, reason="user_cancel"
    )
    cancel_route = next(
        route
        for route in router.routes
        if isinstance(route, APIRoute) and route.path.endswith("/{session_id}/cancel")
    )
    assert cancel_route.deprecated is True


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize(
    "steering,withdrawing", [(False, False), (True, False), (True, True)]
)
def test_session_read_reports_backend_controls(
    enabled: bool, steering: bool, withdrawing: bool
) -> None:
    session_stub = _agent_session_stub(backend_id="external")
    provider = DefaultBackend()
    with (
        patch.object(
            registry, "get_agent_backends", return_value={"external": provider}
        ),
        patch.object(provider, "is_enabled", return_value=enabled),
        patch.object(provider, "steering", steering),
        patch.object(provider, "withdrawing", withdrawing),
    ):
        read = build_session_read(
            cast(Any, session_stub),
            _control_role(session_stub.workspace_id),
            access=SessionAccess(act=True, decide=True),
        )
    # A disabled backend controls nothing.
    assert read.capabilities.steering is (enabled and steering)
    assert read.capabilities.withdrawing is (enabled and withdrawing)


def _teammate_role(workspace_id: uuid.UUID, scopes: frozenset[str] | None) -> Role:
    """A workspace member who did not create the session."""
    return Role(
        type="user",
        service_id="tracecat-api",
        user_id=uuid.uuid4(),
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=scopes,
    )


def _session_access(role: Role, authored: tuple[uuid.UUID, ...] = ()) -> Any:
    """The real access rule over a database that finds ``authored`` sessions."""
    db = AsyncMock()
    db.scalars.return_value = Mock(all=Mock(return_value=list(authored)))
    return AgentSessionService(cast(Any, db), role).session_access


def _session_read(
    session_stub: SimpleNamespace,
    role: Role,
    *,
    enabled: bool = True,
    participated: bool = False,
) -> Any:
    authored = (session_stub.id,) if participated else ()
    provider = DefaultBackend()
    with (
        patch.object(
            registry, "get_agent_backends", return_value={"external": provider}
        ),
        patch.object(provider, "is_enabled", return_value=enabled),
    ):
        access = _session_access(role, authored)
        return build_session_read(
            cast(Any, session_stub), role, access=asyncio.run(access(session_stub))
        )


@pytest.mark.parametrize(
    ("entity_type", "ownerless", "subagent", "enabled", "readonly", "can_decide"),
    [
        # A channel-started session belongs to the workspace.
        (AgentSessionEntity.EXTERNAL_CHANNEL, True, False, True, False, True),
        (AgentSessionEntity.EXTERNAL_CHANNEL, True, False, False, True, False),
        (AgentSessionEntity.EXTERNAL_CHANNEL, True, True, True, True, False),
        # A fork of one has a creator and stays theirs.
        (AgentSessionEntity.EXTERNAL_CHANNEL, False, False, True, True, False),
        # A workflow-started session belongs to the workspace.
        (AgentSessionEntity.WORKFLOW, True, False, True, False, True),
        (AgentSessionEntity.WORKFLOW, False, False, True, False, True),
        (AgentSessionEntity.WORKFLOW, False, False, False, True, False),
        (AgentSessionEntity.WORKFLOW, False, True, True, True, False),
        # A preset session a service started (a trigger) belongs to the workspace.
        (AgentSessionEntity.AGENT_PRESET, True, False, True, False, True),
        (AgentSessionEntity.AGENT_PRESET, False, False, True, True, False),
        # Every other session stays its owner's.
        (AgentSessionEntity.CASE, False, False, True, True, False),
        (AgentSessionEntity.WORKSPACE_CHAT, False, False, True, True, False),
        (AgentSessionEntity.APPROVAL, False, False, True, True, False),
    ],
)
def test_a_teammate_may_act_only_on_shared_sessions(
    entity_type: AgentSessionEntity,
    ownerless: bool,
    subagent: bool,
    enabled: bool,
    readonly: bool,
    can_decide: bool,
) -> None:
    session_stub = _agent_session_stub(
        backend_id="external",
        entity_type=entity_type,
        created_by=None if ownerless else uuid.uuid4(),
        spawned_by_session_id=uuid.uuid4() if subagent else None,
        imported_at=None,
    )
    read = _session_read(
        session_stub,
        _teammate_role(session_stub.workspace_id, EXECUTE_ONLY),
        enabled=enabled,
    )
    assert read.is_readonly is readonly
    assert read.can_decide_approvals is can_decide
    # Acting on a session never makes the actor its creator.
    assert read.created_by == session_stub.created_by


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("entity_type", "ownerless", "queried"),
    [
        (AgentSessionEntity.WORKFLOW, False, False),
        (AgentSessionEntity.EXTERNAL_CHANNEL, True, False),
        (AgentSessionEntity.AGENT_PRESET, False, True),
    ],
)
async def test_participation_is_read_only_when_it_can_change_the_answer(
    entity_type: AgentSessionEntity, ownerless: bool, queried: bool
) -> None:
    session_stub = _agent_session_stub(
        backend_id="external",
        entity_type=entity_type,
        created_by=None if ownerless else uuid.uuid4(),
    )
    role = _teammate_role(session_stub.workspace_id, EXECUTE_ONLY)
    db = AsyncMock()
    db.scalars.return_value = Mock(all=Mock(return_value=[]))
    await AgentSessionService(cast(Any, db), role).session_access(
        cast(Any, session_stub)
    )
    assert db.scalars.await_count == (1 if queried else 0)


@pytest.mark.parametrize(
    ("scopes", "readonly"),
    [(frozenset({"agent:execute"}), False), (frozenset({"agent:read"}), True)],
)
def test_a_teammate_who_sent_a_message_may_act_on_a_private_session(
    scopes: frozenset[str], readonly: bool
) -> None:
    session_stub = _agent_session_stub(
        backend_id="external",
        entity_type=AgentSessionEntity.AGENT_PRESET,
        created_by=uuid.uuid4(),
    )
    role = _teammate_role(session_stub.workspace_id, scopes)

    read = _session_read(session_stub, role, participated=True)

    assert read.is_readonly is readonly
    assert read.can_decide_approvals is not readonly
    assert _session_read(session_stub, role).is_readonly is True


@pytest.mark.parametrize(
    ("entity_type", "teammate"),
    [
        (AgentSessionEntity.AGENT_PRESET, False),
        (AgentSessionEntity.WORKFLOW, True),
        (AgentSessionEntity.EXTERNAL_CHANNEL, True),
    ],
)
@pytest.mark.parametrize(
    ("scopes", "can_decide"),
    [
        (frozenset({"agent:execute"}), True),
        (frozenset({"agent:read"}), False),
        (None, False),
    ],
)
def test_deciding_approvals_needs_the_execute_scope(
    scopes: frozenset[str] | None,
    can_decide: bool,
    entity_type: AgentSessionEntity,
    teammate: bool,
) -> None:
    """Holds for the owner of any session and for a teammate on a shared one."""
    session_stub = _agent_session_stub(backend_id="external", entity_type=entity_type)
    role = _teammate_role(session_stub.workspace_id, scopes)
    if entity_type == AgentSessionEntity.EXTERNAL_CHANNEL:
        session_stub.created_by = None
    elif not teammate:
        session_stub.created_by = role.user_id
    read = _session_read(session_stub, role)
    assert read.can_decide_approvals is can_decide
    # A shared session is shared only with members who may run the agent.
    assert read.is_readonly is (teammate and not can_decide)


class _TrackedSession:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _session_release_app(
    tracked: _TrackedSession, role: Role
) -> tuple[FastAPI, list[bool]]:
    """App whose auth dependency shares the request session, as in production."""
    app = FastAPI()
    app.include_router(router)

    async def tracked_session() -> AsyncIterator[_TrackedSession]:
        yield tracked

    async def role_with_session(
        session: Annotated[Any, Depends(get_async_session)],
    ) -> Role:
        assert session is tracked
        return role

    role_dependency = get_args(WorkspaceActorRouteRole)[1].dependency
    app.dependency_overrides[get_async_session] = tracked_session
    app.dependency_overrides[role_dependency] = role_with_session
    released_at_first_chunk: list[bool] = []
    return app, released_at_first_chunk


def _released_event_stream(
    tracked: _TrackedSession, released_at_first_chunk: list[bool]
) -> AsyncIterator[str]:
    async def events() -> AsyncIterator[str]:
        released_at_first_chunk.append(tracked.closed)
        yield "data: {}\n\n"

    return events()


def _vercel_chat_request() -> VercelChatRequest:
    return VercelChatRequest(
        message=UIMessage(
            id="msg-1", role="user", parts=[{"type": "text", "text": "hello"}]
        ),
        model="gpt-4o-mini",
        model_provider="openai",
    )


@pytest.mark.parametrize("endpoint", ["stream", "feed", "messages"])
def test_streaming_routes_release_request_session_before_streaming(
    endpoint: str,
) -> None:
    """Streaming routes must release the DB session before yielding SSE chunks."""
    session_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    tracked = _TrackedSession()
    role = (
        _execute_role(workspace_id)
        if endpoint == "messages"
        else _make_stream_role(workspace_id)
    )
    app, released_at_first_chunk = _session_release_app(tracked, role)
    agent_session = _agent_session_stub(id=session_id, workspace_id=workspace_id)
    sse = Mock(
        side_effect=lambda *_a, **_kw: _released_event_stream(
            tracked, released_at_first_chunk
        )
    )
    fake_stream = _fake_stream()
    fake_stream.sse = sse
    fake_feed = SimpleNamespace(latest_id=AsyncMock(return_value="0-0"), sse=sse)
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=AsyncMock(),
        get_session=AsyncMock(return_value=agent_session),
        get_stream_resume_state=AsyncMock(
            return_value=_stream_state(
                lifecycle=TurnLifecycle.RUNNING,
                curr_run_id=uuid.uuid4(),
                active_stream_id=uuid.uuid4(),
                has_live_stream=True,
            )
        ),
        get_feed_snapshot=AsyncMock(
            return_value=SessionFeedSnapshot(run_id=None, stream_id=None, paused=False)
        ),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=agent_session),
        run_turn=AsyncMock(
            return_value=ChatResponse(
                stream_url="/stream", chat_id=session_id, curr_run_id=uuid.uuid4()
            )
        ),
        is_first_prompt_for_session=AsyncMock(return_value=False),
    )

    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ),
        patch(
            "tracecat.agent.session.router.SessionFeed.new",
            AsyncMock(return_value=fake_feed),
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
        TestClient(app) as client,
    ):
        response = (
            client.post(
                f"/agent/sessions/{session_id}/messages",
                json=_vercel_chat_request().model_dump(mode="json"),
            )
            if endpoint == "messages"
            else client.get(f"/agent/sessions/{session_id}/{endpoint}")
        )

    assert response.status_code == 200
    assert response.text == "data: {}\n\n"
    assert released_at_first_chunk == [True]
    if endpoint == "messages":
        fake_svc.run_turn.assert_awaited_once()


def test_send_message_still_requires_execute_scope() -> None:
    """Releasing the session early leaves route authorization in place."""
    session_id = uuid.uuid4()
    tracked = _TrackedSession()
    app, _ = _session_release_app(tracked, _read_role(uuid.uuid4()))
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session"
        ) as with_session_mock,
        TestClient(app) as client,
        pytest.raises(ScopeDeniedError),
    ):
        client.post(
            f"/agent/sessions/{session_id}/messages",
            json=_vercel_chat_request().model_dump(mode="json"),
        )

    with_session_mock.assert_not_called()
    assert tracked.closed


# The preset builder edits its preset: driving one needs agent:update too.
EXECUTE_ONLY = frozenset({"agent:read", "agent:execute"})
EDITOR = frozenset({"agent:read", "agent:execute", "agent:update"})


def _scoped_role(workspace_id: uuid.UUID, scopes: frozenset[str]) -> Role:
    return Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=scopes,
    )


def _scoped_app(role: Role) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(ScopeDeniedError, scope_denied_exception_handler)
    role_dependency = get_args(WorkspaceActorRouteRole)[1].dependency
    app.dependency_overrides[role_dependency] = lambda: role
    app.dependency_overrides[get_async_session] = lambda: AsyncMock()
    return app


def _builder_denied(response: Any) -> bool:
    return response.status_code == status.HTTP_403_FORBIDDEN and response.json()[
        "error"
    ]["missing_scopes"] == ["agent:update"]


@pytest.mark.parametrize(
    ("entity_type", "scopes", "allowed"),
    [
        (AgentSessionEntity.AGENT_PRESET_BUILDER, EXECUTE_ONLY, False),
        (AgentSessionEntity.AGENT_PRESET_BUILDER, EDITOR, True),
        (AgentSessionEntity.AGENT_PRESET, EXECUTE_ONLY, True),
    ],
)
def test_creating_a_builder_session_requires_agent_update(
    entity_type: AgentSessionEntity, scopes: frozenset[str], allowed: bool
) -> None:
    session_stub = _agent_session_stub(entity_type=entity_type)
    fake_svc = SimpleNamespace(
        create_session=AsyncMock(return_value=session_stub),
        session_access=AsyncMock(return_value=OWNER_ACCESS),
    )
    app = _scoped_app(_scoped_role(session_stub.workspace_id, scopes))
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
        TestClient(app) as client,
    ):
        response = client.post(
            "/agent/sessions",
            json={"entity_type": entity_type, "entity_id": str(session_stub.entity_id)},
        )

    if allowed:
        assert response.status_code == status.HTTP_200_OK
        fake_svc.create_session.assert_awaited_once()
    else:
        assert _builder_denied(response)
        fake_svc.create_session.assert_not_awaited()


@pytest.mark.parametrize(
    ("entity_type", "scopes", "allowed"),
    [
        (AgentSessionEntity.AGENT_PRESET_BUILDER, EXECUTE_ONLY, False),
        (AgentSessionEntity.AGENT_PRESET_BUILDER, EDITOR, True),
        (AgentSessionEntity.AGENT_PRESET, EXECUTE_ONLY, True),
    ],
)
def test_messaging_a_builder_session_requires_agent_update(
    entity_type: AgentSessionEntity, scopes: frozenset[str], allowed: bool
) -> None:
    session_stub = _agent_session_stub(entity_type=entity_type)
    role = _scoped_role(session_stub.workspace_id, scopes)
    tracked = _TrackedSession()
    app, _ = _session_release_app(tracked, role)
    app.add_exception_handler(ScopeDeniedError, scope_denied_exception_handler)
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        session=Mock(),
        is_legacy_session=AsyncMock(return_value=False),
        validate_turn_request=AsyncMock(return_value=session_stub),
        run_turn=AsyncMock(
            return_value=ChatResponse(
                stream_url="/stream", chat_id=session_stub.id, curr_run_id=uuid.uuid4()
            )
        ),
        clear_active_turn=AsyncMock(),
        is_first_prompt_for_session=AsyncMock(return_value=False),
    )
    fake_stream = _fake_stream()
    fake_stream.sse = Mock(
        side_effect=lambda *_a, **_kw: _released_event_stream(tracked, [])
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService.with_session",
            return_value=_AsyncContext(fake_svc),
        ),
        patch(
            "tracecat.agent.session.router.AgentStream.new",
            AsyncMock(return_value=fake_stream),
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
        TestClient(app) as client,
    ):
        response = client.post(
            f"/agent/sessions/{session_stub.id}/messages",
            json=_vercel_chat_request().model_dump(mode="json"),
        )

    if allowed:
        assert response.status_code == status.HTTP_200_OK
        fake_svc.run_turn.assert_awaited_once()
    else:
        assert _builder_denied(response)
        fake_svc.run_turn.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("surface", ["update", "fork", "steer"])
async def test_other_builder_session_writes_require_agent_update(
    surface: str,
) -> None:
    """Configuring, forking or steering a builder session needs agent:update."""
    builder = _agent_session_stub(
        entity_type=AgentSessionEntity.AGENT_PRESET_BUILDER,
        curr_run_id=uuid.uuid4(),
    )
    role = _scoped_role(builder.workspace_id, EXECUTE_ONLY)
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        is_legacy_session=AsyncMock(return_value=False),
        get_session=AsyncMock(return_value=builder),
        update_session=AsyncMock(),
        fork_session=AsyncMock(),
        request_cancel=AsyncMock(),
        control=AsyncMock(),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
        pytest.raises(ScopeDeniedError) as exc_info,
    ):
        match surface:
            case "update":
                await cast(Any, update_session).__wrapped__(
                    session_id=builder.id,
                    params=AgentSessionUpdate(title="Renamed"),
                    role=role,
                    session=AsyncMock(),
                )
            case "fork":
                await cast(Any, fork_session).__wrapped__(
                    session_id=builder.id, role=role, session=AsyncMock()
                )
            case "steer":
                await cast(Any, control_session).__wrapped__(
                    session_id=builder.id,
                    request=AgentSteerControl(
                        type="steer", id=uuid.uuid4(), text="Also add approvals"
                    ),
                    role=role,
                    session=AsyncMock(),
                )

    assert exc_info.value.missing_scopes == ["agent:update"]
    for method in ("update_session", "fork_session", "control"):
        getattr(fake_svc, method).assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("surface", ["cancel", "control"])
async def test_a_builder_session_owner_can_always_cancel(surface: str) -> None:
    """Revoking agent:update must not strand a running builder turn: its owner can
    still cancel it, through either route."""
    builder = _agent_session_stub(
        entity_type=AgentSessionEntity.AGENT_PRESET_BUILDER,
        curr_run_id=uuid.uuid4(),
    )
    # The session's owner: a user role, which only writes its own sessions.
    role = Role(
        type="user",
        service_id="tracecat-api",
        user_id=builder.created_by,
        workspace_id=builder.workspace_id,
        organization_id=uuid.uuid4(),
        scopes=EXECUTE_ONLY,
    )
    cancel = AgentCancelControl(type="cancel", id=uuid.uuid4())
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=builder),
        request_cancel=AsyncMock(),
        control=AsyncMock(
            return_value=AgentControlReceipt(
                id=cancel.id,
                type="cancel",
                run_id=builder.curr_run_id,
                status="accepted",
            )
        ),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
    ):
        if surface == "cancel":
            await cast(Any, cancel_session).__wrapped__(
                session_id=builder.id, role=role, session=AsyncMock()
            )
            fake_svc.request_cancel.assert_awaited_once()
        else:
            await cast(Any, control_session).__wrapped__(
                session_id=builder.id, request=cancel, role=role, session=AsyncMock()
            )
            fake_svc.control.assert_awaited_once_with(builder.id, cancel)


@pytest.mark.anyio
async def test_forking_into_a_builder_session_requires_agent_update() -> None:
    """A fork may change its entity type: a builder target needs agent:update."""
    source = _agent_session_stub(entity_type=AgentSessionEntity.AGENT_PRESET)
    role = _scoped_role(source.workspace_id, EXECUTE_ONLY)
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        get_session=AsyncMock(return_value=source),
        fork_session=AsyncMock(),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
        pytest.raises(ScopeDeniedError),
    ):
        await cast(Any, fork_session).__wrapped__(
            session_id=source.id,
            role=role,
            session=AsyncMock(),
            request=AgentSessionForkRequest(
                entity_type=AgentSessionEntity.AGENT_PRESET_BUILDER
            ),
        )
    fake_svc.fork_session.assert_not_awaited()


SHARING = pytest.mark.parametrize(
    ("entity_type", "ownerless", "shared"),
    [
        (AgentSessionEntity.WORKFLOW, False, True),
        # A channel-started session has no creator and belongs to the workspace.
        (AgentSessionEntity.EXTERNAL_CHANNEL, True, True),
        (AgentSessionEntity.EXTERNAL_CHANNEL, False, False),
        (AgentSessionEntity.CASE, False, False),
    ],
)


def _creator(ownerless: bool) -> uuid.UUID | None:
    """No creator for an ownerless session, else someone other than the actor."""
    return None if ownerless else uuid.uuid4()


def _refused_unless(shared: bool) -> Any:
    """Expect the read-only refusal unless the workspace shares the session."""
    if shared:
        return nullcontext()
    return pytest.raises(HTTPException, match="session_read_only")


@SHARING
@pytest.mark.parametrize(
    "body",
    [
        {"type": "steer", "id": str(uuid.UUID(int=1)), "text": "Stop"},
        {"type": "withdraw", "id": str(uuid.UUID(int=2))},
        {"type": "cancel", "id": str(uuid.UUID(int=3))},
    ],
    ids=["steer", "withdraw", "cancel"],
)
def test_a_teammate_may_control_only_shared_sessions(
    entity_type: AgentSessionEntity,
    ownerless: bool,
    shared: bool,
    body: dict[str, str],
) -> None:
    agent_session = _agent_session_stub(
        entity_type=entity_type,
        created_by=_creator(ownerless),
        curr_run_id=uuid.uuid4(),
    )
    role = _teammate_role(agent_session.workspace_id, EXECUTE_ONLY)
    fake_svc = SimpleNamespace(
        session_access=_session_access(role),
        get_session=AsyncMock(return_value=agent_session),
        control=AsyncMock(
            return_value=AgentControlReceipt(
                id=uuid.UUID(body["id"]),
                type=cast(Any, body["type"]),
                run_id=agent_session.curr_run_id,
                status="accepted",
            )
        ),
    )
    app = _scoped_app(role)
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
        TestClient(app) as client,
    ):
        response = client.post(f"/agent/sessions/{agent_session.id}/control", json=body)

    assert response.status_code == (200 if shared else 403)
    assert fake_svc.control.await_count == (1 if shared else 0)


def test_a_teammate_who_sent_in_a_private_session_may_control_it() -> None:
    agent_session = _agent_session_stub(
        entity_type=AgentSessionEntity.CASE,
        created_by=uuid.uuid4(),
        curr_run_id=uuid.uuid4(),
    )
    control_id = uuid.UUID(int=4)
    role = _teammate_role(agent_session.workspace_id, EXECUTE_ONLY)
    fake_svc = SimpleNamespace(
        session_access=_session_access(role, (agent_session.id,)),
        get_session=AsyncMock(return_value=agent_session),
        control=AsyncMock(
            return_value=AgentControlReceipt(
                id=control_id,
                type="cancel",
                run_id=agent_session.curr_run_id,
                status="accepted",
            )
        ),
    )
    app = _scoped_app(role)
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
        TestClient(app) as client,
    ):
        response = client.post(
            f"/agent/sessions/{agent_session.id}/control",
            json={"type": "cancel", "id": str(control_id)},
        )

    assert response.status_code == 200
    fake_svc.control.assert_awaited_once()


@SHARING
@pytest.mark.anyio
async def test_a_teammate_may_cancel_only_shared_sessions(
    entity_type: AgentSessionEntity, ownerless: bool, shared: bool
) -> None:
    agent_session = _agent_session_stub(
        entity_type=entity_type, created_by=_creator(ownerless)
    )
    role = _teammate_role(agent_session.workspace_id, EXECUTE_ONLY)
    fake_svc = SimpleNamespace(
        session_access=_session_access(role),
        get_session=AsyncMock(return_value=agent_session),
        request_cancel=AsyncMock(),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch(
            "tracecat.agent.session.router._require_workspace_chat_entitlement_for_session_tree",
            AsyncMock(return_value=None),
        ),
        _refused_unless(shared),
    ):
        await cast(Any, cancel_session).__wrapped__(
            session_id=agent_session.id, role=role, session=AsyncMock()
        )
    assert fake_svc.request_cancel.await_count == (1 if shared else 0)


@SHARING
@pytest.mark.anyio
async def test_a_teammate_may_fork_only_shared_sessions(
    entity_type: AgentSessionEntity, ownerless: bool, shared: bool
) -> None:
    """The inbox sends a follow-up on a workflow session by forking it."""
    source = _agent_session_stub(
        entity_type=entity_type, created_by=_creator(ownerless)
    )
    role = _teammate_role(source.workspace_id, EXECUTE_ONLY)
    forked = _agent_session_stub(
        workspace_id=source.workspace_id,
        entity_type=AgentSessionEntity.APPROVAL,
        created_by=role.user_id,
        forked_from_session_id=source.id,
    )
    fake_svc = SimpleNamespace(
        session_access=_session_access(role),
        get_session=AsyncMock(return_value=source),
        fork_session=AsyncMock(return_value=forked),
    )
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
        patch(
            "tracecat.agent.session.router._require_workspace_chat_entitlement_for_session_tree",
            AsyncMock(return_value=None),
        ),
        _refused_unless(shared),
    ):
        await cast(Any, fork_session).__wrapped__(
            session_id=source.id,
            role=role,
            session=AsyncMock(),
            request=AgentSessionForkRequest(entity_type=AgentSessionEntity.APPROVAL),
        )
    assert fake_svc.fork_session.await_count == (1 if shared else 0)


@pytest.mark.anyio
async def test_a_teammate_still_cannot_manage_a_workflow_session() -> None:
    """Sharing a workflow session covers acting on it, not managing it."""
    agent_session = _agent_session_stub(entity_type=AgentSessionEntity.WORKFLOW)
    role = _teammate_role(agent_session.workspace_id, EXECUTE_ONLY)
    fake_svc = SimpleNamespace(
        session_access=AsyncMock(return_value=OWNER_ACCESS),
        is_legacy_session=AsyncMock(return_value=False),
        get_session=AsyncMock(return_value=agent_session),
        update_session=AsyncMock(),
        delete_session=AsyncMock(),
        remove_artifact=AsyncMock(),
        create_session=AsyncMock(),
    )
    attempts = [
        (
            update_session,
            {"session_id": agent_session.id, "params": AgentSessionUpdate(title="x")},
        ),
        (delete_session, {"session_id": agent_session.id}),
        (
            remove_session_artifact,
            {
                "session_id": agent_session.id,
                "artifact_type": "case",
                "artifact_id": str(uuid.uuid4()),
            },
        ),
        (
            create_session,
            {
                "request": AgentSessionCreate(
                    entity_type=AgentSessionEntity.WORKFLOW,
                    entity_id=uuid.uuid4(),
                    spawned_by_session_id=agent_session.id,
                )
            },
        ),
    ]
    with (
        patch(
            "tracecat.agent.session.router.AgentSessionService", return_value=fake_svc
        ),
        patch(
            "tracecat.agent.session.router.require_workspace_chat_entitlement_for_entity",
            AsyncMock(return_value=None),
        ),
    ):
        for route, kwargs in attempts:
            with pytest.raises(HTTPException) as exc_info:
                await cast(Any, route).__wrapped__(
                    **kwargs, role=role, session=AsyncMock()
                )
            assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
            assert "session_read_only" in str(exc_info.value.detail)
    for method in (
        "update_session",
        "delete_session",
        "remove_artifact",
        "create_session",
    ):
        getattr(fake_svc, method).assert_not_awaited()
