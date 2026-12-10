from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import meteorjson as orjson
import pytest
from sqlalchemy.exc import SQLAlchemyError

import tracecat.agent.executor.loopback as loopback_module
from tracecat.agent.channels.legacy.sinks.slack import SlackStreamSink
from tracecat.agent.common.protocol import RuntimeEventEnvelope
from tracecat.agent.common.socket_io import MAX_PAYLOAD_SIZE, MessageType, build_message
from tracecat.agent.common.stream_types import (
    StreamEventType,
    ToolCallContent,
    UnifiedStreamEvent,
)
from tracecat.agent.common.types import SessionLine
from tracecat.agent.error_policy import (
    agent_executor_unclassified,
    user_agent_execution_failed,
)
from tracecat.agent.executor.activity import AgentExecutorInput, prompt_author_id
from tracecat.agent.executor.loopback import (
    LoopbackHandler,
    LoopbackInput,
    RuntimeEnvelopeProtocolError,
    _runtime_envelope_from_json,
)
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.stream.connector import AgentStream
from tracecat.agent.stream.sinks import AgentStreamSink, FanoutStreamSink
from tracecat.agent.types import AgentConfig
from tracecat.artifacts.bindings import ArtifactSideEffect
from tracecat.artifacts.schemas import CaseArtifact
from tracecat.auth.types import Role
from tracecat.cases.enums import CaseSeverity, CaseStatus
from tracecat.db.models import AgentSessionHistory
from tracecat.observability.types import PlatformErrorCapture
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)


class _FakeStream:
    def __init__(self) -> None:
        self.append = AsyncMock()
        self.error = AsyncMock()
        self.done = AsyncMock()


class _FakeSessionContext:
    def __init__(self, session: object) -> None:
        self._session = session

    async def __aenter__(self) -> object:
        return self._session

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        return False


class _FakeArtifactPersistenceSession:
    def __init__(self, organization_id: UUID | None) -> None:
        self.scalar = AsyncMock(return_value=organization_id)


class _FakeHistoryPersistenceSession:
    def __init__(self) -> None:
        self.entries: list[AgentSessionHistory] = []
        self.commit = AsyncMock()

    def add(self, entry: object) -> None:
        assert isinstance(entry, AgentSessionHistory)
        self.entries.append(entry)

    def add_all(self, entries: Iterable[object]) -> None:
        for entry in entries:
            self.add(entry)


def _reader_for_envelopes(*envelopes: RuntimeEventEnvelope) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    for envelope in envelopes:
        reader.feed_data(
            build_message(
                MessageType.EVENT,
                orjson.dumps(envelope.to_dict()),
            )
        )
    reader.feed_eof()
    return reader


@pytest.fixture
def loopback_input(tmp_path: Path) -> LoopbackInput:
    del tmp_path
    workspace_id = uuid.uuid4()
    return LoopbackInput(
        session_id=uuid.uuid4(),
        workspace_id=workspace_id,
    )


@pytest.mark.anyio
async def test_terminal_error_falls_back_to_redis_on_external_lookup_error(
    monkeypatch: pytest.MonkeyPatch, loopback_input: LoopbackInput
) -> None:
    handler = LoopbackHandler(input=loopback_input)
    external_lookup = AsyncMock(side_effect=SQLAlchemyError("database unavailable"))
    monkeypatch.setattr(
        "tracecat.agent.executor.sinks.build_legacy_channel_sink",
        external_lookup,
    )

    fake_stream = _FakeStream()
    stream_new = AsyncMock(return_value=fake_stream)
    monkeypatch.setattr("tracecat.agent.stream.sinks.AgentStream.new", stream_new)

    emitted = await handler.emit_terminal_error(
        "runtime exited before connect",
        classification=agent_executor_unclassified(),
    )

    assert emitted is True
    assert handler.build_result().terminal_stream_error_emitted is True
    sink = handler._stream_sink
    assert isinstance(sink, AgentStreamSink)
    assert sink.stream is fake_stream
    external_lookup.assert_awaited_once()
    stream_new.assert_awaited_once_with(
        session_id=loopback_input.session_id,
        workspace_id=loopback_input.workspace_id,
        stream_id=loopback_input.active_stream_id,
    )
    fake_stream.error.assert_awaited_once_with("runtime exited before connect")
    fake_stream.done.assert_not_awaited()


@pytest.mark.anyio
async def test_emit_terminal_error_emits_failed_compaction_when_pending(
    monkeypatch: pytest.MonkeyPatch, loopback_input: LoopbackInput
) -> None:
    handler = LoopbackHandler(input=loopback_input)
    monkeypatch.setattr(
        "tracecat.agent.executor.sinks.build_legacy_channel_sink",
        AsyncMock(side_effect=SQLAlchemyError("database unavailable")),
    )

    fake_stream = _FakeStream()
    stream_new = AsyncMock(return_value=fake_stream)
    monkeypatch.setattr("tracecat.agent.stream.sinks.AgentStream.new", stream_new)

    handler._started_compaction_event = True

    emitted = await handler.emit_terminal_error(
        "runtime exited before connect",
        classification=agent_executor_unclassified(),
    )

    assert emitted is True
    assert handler.build_result().terminal_stream_error_emitted is True
    fake_stream.append.assert_awaited_once()
    await_args = fake_stream.append.await_args
    assert await_args is not None
    failed_event = await_args.args[0]
    assert failed_event.type == StreamEventType.COMPACTION
    assert failed_event.metadata == {"phase": "failed"}
    fake_stream.error.assert_awaited_once_with("runtime exited before connect")
    fake_stream.done.assert_not_awaited()


@pytest.mark.anyio
async def test_emit_terminal_error_bounds_stalled_stream_sink(
    monkeypatch: pytest.MonkeyPatch, loopback_input: LoopbackInput
) -> None:
    async def stalled_error(_error: str) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(
        loopback_module,
        "TERMINAL_STREAM_ERROR_TIMEOUT_SECONDS",
        0.01,
    )
    handler = LoopbackHandler(input=loopback_input)
    fake_stream = _FakeStream()
    fake_stream.error.side_effect = stalled_error
    handler._stream_sink = fake_stream  # ty: ignore[invalid-assignment]

    classification = agent_executor_unclassified()
    emitted = await handler.emit_terminal_error(
        "provider request failed",
        classification=classification,
    )

    assert emitted is False
    result = handler.build_result()
    assert result.success is False
    assert result.error == "provider request failed"
    assert result.classification == classification
    assert result.terminal_stream_error_emitted is False
    fake_stream.error.assert_awaited_once_with("provider request failed")


@pytest.mark.anyio
async def test_emit_terminal_error_retains_state_when_stream_sink_fails(
    loopback_input: LoopbackInput,
) -> None:
    handler = LoopbackHandler(input=loopback_input)
    fake_stream = _FakeStream()
    fake_stream.error.side_effect = OSError("stream unavailable")
    handler._stream_sink = fake_stream  # ty: ignore[invalid-assignment]
    classification = agent_executor_unclassified()

    emitted = await handler.emit_terminal_error(
        "provider request failed",
        classification=classification,
    )

    assert emitted is False
    result = handler.build_result()
    assert result.success is False
    assert result.error == "provider request failed"
    assert result.classification == classification
    assert result.terminal_stream_error_emitted is False
    fake_stream.error.assert_awaited_once_with("provider request failed")


@pytest.mark.anyio
async def test_emit_terminal_error_bounds_stalled_stream_sink_initialization(
    monkeypatch: pytest.MonkeyPatch, loopback_input: LoopbackInput
) -> None:
    async def stalled_initialization() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(
        loopback_module,
        "TERMINAL_STREAM_ERROR_TIMEOUT_SECONDS",
        0.01,
    )
    handler = LoopbackHandler(input=loopback_input)
    initialize_stream_sink = AsyncMock(side_effect=stalled_initialization)
    monkeypatch.setattr(handler, "_initialize_stream_sink", initialize_stream_sink)

    classification = agent_executor_unclassified()
    emitted = await handler.emit_terminal_error(
        "provider request failed",
        classification=classification,
    )

    assert emitted is False
    result = handler.build_result()
    assert result.success is False
    assert result.error == "provider request failed"
    assert result.classification == classification
    assert result.terminal_stream_error_emitted is False
    initialize_stream_sink.assert_awaited_once()


@pytest.mark.anyio
async def test_prepare_initializes_stream_sink_once(
    monkeypatch: pytest.MonkeyPatch, loopback_input: LoopbackInput
) -> None:
    handler = LoopbackHandler(input=loopback_input)
    fake_stream = _FakeStream()
    initialize_stream_sink = AsyncMock(return_value=fake_stream)
    monkeypatch.setattr(handler, "_initialize_stream_sink", initialize_stream_sink)

    first = await handler.prepare()
    second = await handler.prepare()

    assert first is fake_stream
    assert second is fake_stream
    initialize_stream_sink.assert_awaited_once()


def _make_handler() -> LoopbackHandler:
    return LoopbackHandler(
        input=LoopbackInput(
            session_id=UUID("00000000-0000-0000-0000-000000000001"),
            workspace_id=UUID("00000000-0000-0000-0000-000000000002"),
        )
    )


def _tenant_session_for(
    expected_workspace_id: UUID, session: object
) -> Callable[..., _FakeSessionContext]:
    """Tenant-session stub that only accepts the handler's own workspace."""

    def factory(*, workspace_id: UUID) -> _FakeSessionContext:
        assert workspace_id == expected_workspace_id
        return _FakeSessionContext(session)

    return factory


@pytest.mark.anyio
async def test_persist_session_lines_commits_a_batch_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch is one transaction; repeated UUIDs, in or across batches, persist once."""
    handler = _make_handler()
    handler._sdk_session_id = "sdk-session"
    session = _FakeHistoryPersistenceSession()
    monkeypatch.setattr(
        "tracecat.agent.executor.loopback.get_async_session_tenant_context_manager",
        _tenant_session_for(handler.input.workspace_id, session),
    )

    def line(uuid: str) -> SessionLine:
        return SessionLine(
            line=orjson.dumps({"type": "queue-operation", "uuid": uuid}).decode(),
            internal=True,
        )

    await handler._persist_session_lines(
        "sdk-session", [line("a"), line("b"), line("a"), line("c")]
    )
    await handler._persist_session_lines("sdk-session", [line("b"), line("d")])

    assert session.commit.await_count == 2
    assert [entry.content["uuid"] for entry in session.entries] == [
        "a",
        "b",
        "c",
        "d",
    ]
    assert {entry.kind for entry in session.entries} == {"internal"}


@pytest.mark.anyio
async def test_persist_session_line_preserves_raw_nul_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = _make_handler()
    handler._sdk_session_id = "sdk-session"
    session = _FakeHistoryPersistenceSession()
    monkeypatch.setattr(
        "tracecat.agent.executor.loopback.get_async_session_tenant_context_manager",
        _tenant_session_for(handler.input.workspace_id, session),
    )
    raw_line = (
        r'{"type":"user","uuid":"line-uuid","message":{"role":"user",'
        r'"content":"left\u0000right"}}'
    )

    await handler._persist_session_lines("sdk-session", [SessionLine(line=raw_line)])

    assert len(session.entries) == 1
    [entry] = session.entries
    assert entry.content["message"]["content"] == r"left\u0000right"
    assert entry.raw_session_line == raw_line.encode()
    assert entry.raw_session_line is not None
    assert orjson.loads(entry.raw_session_line)["message"]["content"] == (
        "left\x00right"
    )
    assert handler._persisted_line_uuids == {"line-uuid"}
    session.commit.assert_awaited_once()


@pytest.mark.parametrize("role_type", ["user", "service"])
@pytest.mark.parametrize("linked", [True, False], ids=["linked", "unlinked"])
def test_prompt_author_is_the_linked_sender_else_the_role_user(
    role_type: Literal["user", "service"], linked: bool
) -> None:
    user_id, sender_id = uuid.uuid4(), uuid.uuid4()
    role = (
        Role(type="user", user_id=user_id, service_id="tracecat-api")
        if role_type == "user"
        else Role(type="service", service_id="tracecat-api")
    )
    executor_input = AgentExecutorInput(
        session_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        user_prompt="triage this",
        author_id=sender_id if linked else None,
        config=AgentConfig(model_name="test", model_provider="anthropic"),
        role=role,
        mcp_auth_token="mcp",
        llm_gateway_auth_token="llm",
    )

    expected = sender_id if linked else (user_id if role_type == "user" else None)
    assert prompt_author_id(executor_input) == expected


def test_an_unlinked_channel_prompt_never_credits_the_role_user() -> None:
    """A web user retrying an unlinked sender's channel message is not its author."""
    executor_input = AgentExecutorInput(
        session_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        user_prompt="triage this",
        origin=UserMessageOrigin.CHANNEL,
        config=AgentConfig(model_name="test", model_provider="anthropic"),
        role=Role(type="user", user_id=uuid.uuid4(), service_id="tracecat-api"),
        mcp_auth_token="mcp",
        llm_gateway_auth_token="llm",
    )

    assert prompt_author_id(executor_input) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("line", "internal", "authored"),
    [
        pytest.param({"content": "triage this"}, False, True, id="text-prompt"),
        pytest.param(
            {"content": [{"type": "text", "text": "triage this"}]},
            False,
            True,
            id="block-prompt",
        ),
        pytest.param(
            {"content": [{"type": "tool_result", "tool_use_id": "t1"}]},
            False,
            False,
            id="tool-result",
        ),
        pytest.param(
            {"content": "skill text", "isMeta": True}, False, False, id="meta"
        ),
        pytest.param({"content": "triage this"}, True, False, id="internal"),
    ],
)
async def test_persist_session_line_records_the_prompt_author_and_origin(
    monkeypatch: pytest.MonkeyPatch,
    line: dict[str, Any],
    internal: bool,
    authored: bool,
) -> None:
    author_id = uuid.uuid4()
    handler = LoopbackHandler(
        input=LoopbackInput(
            session_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            author_id=author_id,
            origin=UserMessageOrigin.CHANNEL,
        )
    )
    handler._sdk_session_id = "sdk-session"
    session = _FakeHistoryPersistenceSession()
    monkeypatch.setattr(
        "tracecat.agent.executor.loopback.get_async_session_tenant_context_manager",
        _tenant_session_for(handler.input.workspace_id, session),
    )
    content = line.pop("content")
    raw_line = orjson.dumps(
        {
            "type": "user",
            "uuid": "line-uuid",
            "message": {"role": "user", "content": content},
            **line,
        }
    ).decode()

    await handler._persist_session_lines(
        "sdk-session", [SessionLine(line=raw_line, internal=internal)]
    )

    [entry] = session.entries
    assert entry.author_id == (author_id if authored else None)
    assert entry.origin == (UserMessageOrigin.CHANNEL if authored else None)


@pytest.mark.parametrize(
    ("pending_approval", "tool_output", "is_error", "suppressed"),
    [
        pytest.param(True, {"id": "case-123"}, False, True, id="pending-approval"),
        pytest.param(
            False,
            "The user doesn't want to take this action right now.",
            True,
            True,
            id="synthetic-interrupt",
        ),
        pytest.param(
            False,
            [
                {
                    "type": "text",
                    "text": (
                        "STOP what you are doing and wait for the user to tell you"
                        " how to proceed."
                    ),
                }
            ],
            True,
            True,
            id="nested-interrupt",
        ),
        pytest.param(
            False, "Tool execution failed: timeout", True, False, id="normal-error"
        ),
    ],
)
def test_should_suppress_stream_event(
    pending_approval: bool,
    tool_output: object,
    is_error: bool,
    suppressed: bool,
) -> None:
    handler = _make_handler()
    if pending_approval:
        handler._pending_approval_tool_call_ids.add("tool-1")

    event = UnifiedStreamEvent(
        type=StreamEventType.TOOL_RESULT,
        tool_call_id="tool-1",
        tool_name="core.cases.create_case",
        tool_output=tool_output,
        is_error=is_error,
    )

    assert handler._should_suppress_stream_event(event) is suppressed


@pytest.mark.anyio
async def test_interrupted_tool_call_ids_collected_from_cancel_state() -> None:
    """Interrupt casualties are derived from cancel-then-error ordering and
    unresolved calls - never from inspecting error text."""
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]

    def _tool_start(tool_call_id: str) -> UnifiedStreamEvent:
        return UnifiedStreamEvent(
            type=StreamEventType.TOOL_CALL_START,
            tool_call_id=tool_call_id,
            tool_name="core.tables.list_tables",
            tool_input={},
        )

    # Genuine failure before the interrupt: not an interrupt casualty, even
    # though its error text looks abort-ish.
    await handler.send_stream_event(_tool_start("tool-failed"))
    await handler.send_stream_event(
        UnifiedStreamEvent(
            type=StreamEventType.TOOL_RESULT,
            tool_call_id="tool-failed",
            tool_name="core.tables.list_tables",
            tool_output="The operation was aborted: table not found",
            is_error=True,
        )
    )

    # Two calls are in flight when the user interrupts.
    await handler.send_stream_event(_tool_start("tool-aborted"))
    await handler.send_stream_event(_tool_start("tool-unresolved"))
    handler.mark_cancelled("user_cancel")

    # SDK abort artifact lands after cancellation; the other call never
    # produces a result.
    await handler.send_stream_event(
        UnifiedStreamEvent(
            type=StreamEventType.TOOL_RESULT,
            tool_call_id="tool-aborted",
            tool_name="core.tables.list_tables",
            tool_output="request cancelled",
            is_error=True,
        )
    )

    await handler._emit_interrupt_notice_if_cancelled(stream)  # ty: ignore[invalid-argument-type]

    result = handler.build_result()
    assert result.interrupted_tool_call_ids == ["tool-aborted", "tool-unresolved"]

    cancelled_events = [
        call.args[0]
        for call in stream.append.await_args_list
        if call.args[0].type is StreamEventType.CANCELLED
    ]
    assert len(cancelled_events) == 1
    assert cancelled_events[0].metadata == {
        "reason": "user_cancel",
        "tool_call_ids": ["tool-aborted", "tool-unresolved"],
    }


def test_interrupted_tool_call_ids_empty_without_cancellation() -> None:
    handler = _make_handler()
    handler._tool_names_by_call_id["tool-open"] = "core.tables.list_tables"

    result = handler.build_result()

    assert result.interrupted_tool_call_ids == []


@pytest.mark.anyio
async def test_tool_result_emits_artifact_side_effect_from_tracked_call() -> None:
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]

    async def persist_passthrough(
        effects: list[ArtifactSideEffect],
    ) -> list[ArtifactSideEffect]:
        return effects

    persist_artifact_side_effects = AsyncMock(side_effect=persist_passthrough)
    handler._persist_artifact_side_effects = persist_artifact_side_effects

    await handler.send_stream_event(
        UnifiedStreamEvent(
            type=StreamEventType.TOOL_CALL_STOP,
            tool_call_id="toolu_123",
            tool_name="core.cases.create_case",
            tool_input={"summary": "Suspicious login"},
        )
    )
    await handler.send_stream_event(
        UnifiedStreamEvent(
            type=StreamEventType.TOOL_RESULT,
            tool_call_id="toolu_123",
            tool_output=[
                {
                    "type": "text",
                    "text": orjson.dumps(
                        {
                            "id": "case_123",
                            "summary": "Suspicious login",
                            "severity": "high",
                            "status": "new",
                        }
                    ).decode(),
                }
            ],
        )
    )

    append_calls = [call.args[0] for call in stream.append.await_args_list]
    assert [event.type for event in append_calls] == [
        StreamEventType.TOOL_CALL_STOP,
        StreamEventType.TOOL_RESULT,
        StreamEventType.ARTIFACT,
    ]
    artifact_event = append_calls[-1]
    assert artifact_event.artifact_data is not None
    assert artifact_event.artifact_data.op == "upsert"
    assert artifact_event.artifact_data.artifact == {
        "type": "case",
        "id": "case_123",
        "title": "Suspicious login",
        "scope": {"parentToolCallId": "toolu_123"},
        "severity": "high",
        "status": "new",
    }
    persist_artifact_side_effects.assert_awaited_once()
    persist_call = persist_artifact_side_effects.await_args
    assert persist_call is not None
    artifact_effects = persist_call.args[0]
    assert len(artifact_effects) == 1
    assert artifact_effects[0].op == "upsert"


@pytest.mark.anyio
async def test_persist_artifact_side_effects_uses_workspace_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = _make_handler()
    organization_id = UUID("00000000-0000-0000-0000-000000000003")
    fake_session = _FakeArtifactPersistenceSession(organization_id)
    apply_artifact_side_effects = AsyncMock()
    captured_roles: list[Role] = []

    class FakeAgentSessionService:
        def __init__(self, session: object, role: Role) -> None:
            assert session is fake_session
            captured_roles.append(role)
            self.apply_artifact_side_effects = apply_artifact_side_effects

    monkeypatch.setattr(
        "tracecat.agent.executor.loopback.get_async_session_tenant_context_manager",
        _tenant_session_for(handler.input.workspace_id, fake_session),
    )
    monkeypatch.setattr(
        "tracecat.agent.executor.loopback.AgentSessionService",
        FakeAgentSessionService,
    )

    effect = ArtifactSideEffect(
        op="upsert",
        artifact=CaseArtifact(
            id="case_123",
            title="Suspicious login",
            severity=CaseSeverity.HIGH,
            status=CaseStatus.NEW,
        ),
    )

    await handler._persist_artifact_side_effects([effect])

    fake_session.scalar.assert_awaited_once()
    assert len(captured_roles) == 1
    role = captured_roles[0]
    assert role.workspace_id == handler.input.workspace_id
    assert role.organization_id == organization_id
    apply_artifact_side_effects.assert_awaited_once_with(
        handler.input.session_id,
        [effect],
    )


@pytest.mark.anyio
async def test_terminal_success_closes_only_external_sink() -> None:
    handler = _make_handler()
    redis_stream = _FakeStream()
    external_stream = _FakeStream()
    handler._stream_sink = FanoutStreamSink(
        sinks=(
            AgentStreamSink(stream=cast(AgentStream, redis_stream)),
            external_stream,
        )  # ty: ignore[invalid-argument-type]
    )

    await handler.send_result(output={"status": "done"})
    await handler.send_done()
    await handler.send_done()

    assert handler.build_result().success is True
    redis_stream.done.assert_not_awaited()
    external_stream.done.assert_awaited_once()
    assert handler._external_stream_done_emitted is True


@pytest.mark.anyio
async def test_terminal_error_streams_error_and_closes_only_external_sink() -> None:
    handler = _make_handler()
    redis_stream = _FakeStream()
    external_stream = _FakeStream()
    handler._stream_sink = FanoutStreamSink(
        sinks=(
            AgentStreamSink(stream=cast(AgentStream, redis_stream)),
            external_stream,
        )  # ty: ignore[invalid-argument-type]
    )

    await handler.send_error("runtime failed")

    redis_stream.error.assert_awaited_once_with("runtime failed")
    external_stream.error.assert_awaited_once_with("runtime failed")
    redis_stream.done.assert_not_awaited()
    external_stream.done.assert_awaited_once()
    assert handler._external_stream_done_emitted is True
    assert handler._result.classification is not None
    assert handler._result.classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        handler._result.classification.kind
        is RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED
    )
    assert (
        handler._result.classification.retry_disposition is RetryDisposition.RETRYABLE
    )


@pytest.mark.anyio
@pytest.mark.parametrize("delivery_times_out", [False, True])
async def test_runtime_cleanup_does_not_close_slack_before_executor_error(
    monkeypatch: pytest.MonkeyPatch,
    delivery_times_out: bool,
) -> None:
    handler = _make_handler()
    redis_stream = _FakeStream()
    redis_entered = asyncio.Event()
    release_redis = asyncio.Event()

    async def stalled_error(_error: str) -> None:
        redis_entered.set()
        await release_redis.wait()

    redis_stream.error.side_effect = stalled_error
    slack_sink = SlackStreamSink(
        slack_bot_token="xoxb-test",
        channel_id="C123",
        thread_ts="1700000000.000001",
        session_id=str(handler.input.session_id),
        workspace_id=str(handler.input.workspace_id),
    )
    append_stream_text = AsyncMock()
    terminal_reaction = AsyncMock()
    monkeypatch.setattr(slack_sink, "_append_stream_text", append_stream_text)
    monkeypatch.setattr(slack_sink, "_set_terminal_reaction", terminal_reaction)
    handler._stream_sink = FanoutStreamSink(
        sinks=(
            AgentStreamSink(stream=cast(AgentStream, redis_stream)),
            slack_sink,
        )
    )
    if delivery_times_out:
        monkeypatch.setattr(
            loopback_module, "TERMINAL_STREAM_ERROR_TIMEOUT_SECONDS", 0.01
        )
    error = "provider request failed"
    classification = user_agent_execution_failed()

    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as tasks:
            terminal_task = tasks.create_task(
                handler.emit_terminal_error(error, classification=classification)
            )
            await redis_entered.wait()
            # The SDK can finish cleanup while the executor is still sending
            # its error to Redis, before the fanout reaches Slack.
            await handler.send_error("secondary runtime failure")
            await handler.send_done()
            terminal_reaction.assert_not_awaited()
            assert slack_sink._is_closed is False
            if not delivery_times_out:
                release_redis.set()

    # A later cleanup callback must not turn a timed-out delivery into success.
    await handler.send_done()
    result = handler.build_result()
    assert result.success is False
    assert result.error == error
    assert result.classification == classification
    assert terminal_task.result() is (not delivery_times_out)
    assert result.terminal_stream_error_emitted is (not delivery_times_out)
    redis_stream.error.assert_awaited_once_with(error)
    redis_stream.done.assert_not_awaited()
    if delivery_times_out:
        append_stream_text.assert_not_awaited()
        terminal_reaction.assert_not_awaited()
    else:
        append_stream_text.assert_awaited_once_with(f"\n\nError: {error}")
        terminal_reaction.assert_awaited_once_with(is_error=True)
        assert slack_sink._is_closed is True


@pytest.mark.anyio
async def test_close_external_stream_is_deduplicated_on_approval_pause() -> None:
    handler = _make_handler()
    redis_stream = _FakeStream()
    external_stream = _FakeStream()
    handler._stream_sink = FanoutStreamSink(
        sinks=(
            AgentStreamSink(stream=cast(AgentStream, redis_stream)),
            external_stream,
        )  # ty: ignore[invalid-argument-type]
    )
    handler._result.approval_requested = True

    await handler._close_external_stream()
    await handler._close_external_stream()

    redis_stream.done.assert_not_awaited()
    external_stream.done.assert_awaited_once()
    assert handler._external_stream_done_emitted is True


@pytest.mark.anyio
async def test_process_runtime_events_emits_failed_compaction_on_runtime_error() -> (
    None
):
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    reader = _reader_for_envelopes(
        RuntimeEventEnvelope.from_stream_event(
            UnifiedStreamEvent.compaction_event(phase="started")
        ),
        RuntimeEventEnvelope.from_stream_event(
            UnifiedStreamEvent(
                type=StreamEventType.ERROR,
                error="request_timeout: LLM gateway timed out",
                is_error=True,
            )
        ),
    )

    await handler._process_runtime_events(reader)

    append_calls = [call.args[0] for call in stream.append.await_args_list]
    assert [
        event.metadata
        for event in append_calls
        if event.type == StreamEventType.COMPACTION
    ] == [
        {"phase": "started"},
        {"phase": "failed"},
    ]
    stream.error.assert_awaited_once_with("request_timeout: LLM gateway timed out")
    stream.done.assert_not_awaited()
    assert handler._result.classification is not None
    assert handler._result.classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        handler._result.classification.kind
        is RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED
    )
    assert (
        handler._result.classification.retry_disposition is RetryDisposition.RETRYABLE
    )
    assert handler._result.terminal_stream_error_emitted is True


@pytest.mark.anyio
async def test_process_runtime_events_emits_failed_compaction_on_done_without_boundary() -> (
    None
):
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    reader = _reader_for_envelopes(
        RuntimeEventEnvelope.from_stream_event(
            UnifiedStreamEvent.compaction_event(phase="started")
        ),
        RuntimeEventEnvelope.from_result(
            usage={"requests": 0},
            output="Command rejected",
        ),
        RuntimeEventEnvelope.done(),
    )

    await handler._process_runtime_events(reader)

    append_calls = [call.args[0] for call in stream.append.await_args_list]
    assert [
        event.metadata
        for event in append_calls
        if event.type == StreamEventType.COMPACTION
    ] == [
        {"phase": "started"},
        {"phase": "failed"},
    ]
    stream.error.assert_not_awaited()
    stream.done.assert_not_awaited()


@pytest.mark.anyio
async def test_process_runtime_events_fails_when_done_arrives_without_result() -> None:
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    reader = _reader_for_envelopes(RuntimeEventEnvelope.done())

    await handler._process_runtime_events(reader)

    assert handler._result.error == "Runtime completed without final result"
    assert handler._result.classification is not None
    assert (
        handler._result.classification.kind
        is RuntimeErrorKind.AGENT_EXECUTOR_PROTOCOL_FAILED
    )
    stream.error.assert_awaited_once_with("Runtime completed without final result")
    assert handler._result.terminal_stream_error_emitted is True
    stream.done.assert_not_awaited()


@pytest.mark.anyio
async def test_process_runtime_events_fails_zero_work_completion() -> None:
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    reader = _reader_for_envelopes(
        RuntimeEventEnvelope.from_result(
            usage={
                "requests": 0,
                "tool_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
            },
            output=None,
        ),
        RuntimeEventEnvelope.done(),
    )

    await handler._process_runtime_events(reader)

    assert (
        handler._result.error
        == "Runtime completed without assistant output or model usage"
    )
    assert handler._result.classification is not None
    assert (
        handler._result.classification.kind
        is RuntimeErrorKind.AGENT_EXECUTOR_PROTOCOL_FAILED
    )
    stream.error.assert_awaited_once_with(
        "Runtime completed without assistant output or model usage"
    )
    assert handler._result.terminal_stream_error_emitted is True


@pytest.mark.anyio
async def test_process_runtime_events_classifies_disconnect_and_marks_streamed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]

    receipt = PlatformErrorCapture.for_error("a" * 32, agent_executor_unclassified())
    capture = MagicMock(return_value=receipt)
    monkeypatch.setattr(loopback_module, "capture_activity_failure", capture)

    await handler._process_runtime_events(_reader_for_envelopes())

    capture.assert_called_once()
    error, classification = capture.call_args.args
    assert isinstance(error, asyncio.IncompleteReadError)
    assert error.__traceback__ is not None
    assert classification == handler._result.classification
    assert handler._result.sentry_capture == receipt
    assert handler._result.classification is not None
    assert handler._result.classification.owner is RuntimeErrorOwner.PLATFORM
    assert (
        handler._result.classification.kind
        is RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED
    )
    assert handler._result.terminal_stream_error_emitted is True
    stream.error.assert_awaited_once_with("Runtime disconnected during execution")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        orjson.dumps({"event": {"type": StreamEventType.TEXT_DELTA.value}}),
        orjson.dumps({"type": "unknown"}),
        orjson.dumps({"type": "stream_event", "event": []}),
        orjson.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": StreamEventType.APPROVAL_REQUEST.value,
                    "approval_items": [1],
                },
            }
        ),
        orjson.dumps(
            {
                "type": "stream_event",
                "event": {
                    "type": StreamEventType.ARTIFACT.value,
                    "artifact_data": [],
                },
            }
        ),
    ],
)
async def test_handle_connection_classifies_invalid_runtime_envelope_as_protocol_failure(
    payload: bytes,
) -> None:
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    reader = asyncio.StreamReader()
    reader.feed_data(build_message(MessageType.EVENT, payload))
    reader.feed_eof()
    writer = MagicMock()
    writer.wait_closed = AsyncMock()

    result = await handler.handle_connection(
        reader,
        cast(asyncio.StreamWriter, writer),
    )

    assert result.error == "Runtime sent an invalid event envelope"
    assert result.classification is not None
    assert result.classification.owner is RuntimeErrorOwner.PLATFORM
    assert result.classification.kind is RuntimeErrorKind.AGENT_EXECUTOR_PROTOCOL_FAILED
    assert result.classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    stream.error.assert_awaited_once_with("Runtime sent an invalid event envelope")
    assert result.terminal_stream_error_emitted is True
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "frame",
    [
        build_message(MessageType.INIT, b"{}"),
        bytes([0xFF]) + (0).to_bytes(4, "big"),
        bytes([MessageType.EVENT]) + (MAX_PAYLOAD_SIZE + 1).to_bytes(4, "big"),
    ],
)
async def test_handle_connection_classifies_invalid_runtime_frame_as_protocol_failure(
    frame: bytes,
) -> None:
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    reader = asyncio.StreamReader()
    reader.feed_data(frame)
    reader.feed_eof()
    writer = MagicMock()
    writer.wait_closed = AsyncMock()

    result = await handler.handle_connection(
        reader,
        cast(asyncio.StreamWriter, writer),
    )

    assert result.error == "Runtime sent an invalid event envelope"
    assert result.classification is not None
    assert result.classification.owner is RuntimeErrorOwner.PLATFORM
    assert result.classification.kind is RuntimeErrorKind.AGENT_EXECUTOR_PROTOCOL_FAILED
    assert result.classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    stream.error.assert_awaited_once_with("Runtime sent an invalid event envelope")
    assert result.terminal_stream_error_emitted is True
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


@pytest.mark.anyio
async def test_handle_connection_bounds_protocol_error_stream_emission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def stalled_error(_error: str) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(
        loopback_module,
        "TERMINAL_STREAM_ERROR_TIMEOUT_SECONDS",
        0.01,
    )
    handler = _make_handler()
    stream = _FakeStream()
    stream.error.side_effect = stalled_error
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    reader = asyncio.StreamReader()
    reader.feed_data(build_message(MessageType.EVENT, b"{"))
    reader.feed_eof()
    writer = MagicMock()
    writer.wait_closed = AsyncMock()

    result = await handler.handle_connection(
        reader,
        cast(asyncio.StreamWriter, writer),
    )

    assert result.error == "Runtime sent an invalid event envelope"
    assert result.classification is not None
    assert result.classification.kind is RuntimeErrorKind.AGENT_EXECUTOR_PROTOCOL_FAILED
    assert result.terminal_stream_error_emitted is False
    stream.error.assert_awaited_once_with("Runtime sent an invalid event envelope")
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


@pytest.mark.anyio
async def test_handle_connection_preserves_protocol_error_when_stream_sink_fails() -> (
    None
):
    handler = _make_handler()
    stream = _FakeStream()
    stream.error.side_effect = ConnectionError("stream unavailable")
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    reader = asyncio.StreamReader()
    reader.feed_data(build_message(MessageType.EVENT, b"{"))
    reader.feed_eof()
    writer = MagicMock()
    writer.wait_closed = AsyncMock()

    result = await handler.handle_connection(
        reader,
        cast(asyncio.StreamWriter, writer),
    )

    assert result.error == "Runtime sent an invalid event envelope"
    assert result.classification is not None
    assert result.classification.owner is RuntimeErrorOwner.PLATFORM
    assert result.classification.kind is RuntimeErrorKind.AGENT_EXECUTOR_PROTOCOL_FAILED
    assert result.classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    assert result.terminal_stream_error_emitted is False
    stream.error.assert_awaited_once_with("Runtime sent an invalid event envelope")
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


@pytest.mark.anyio
async def test_handle_connection_deadline_cancels_slack_terminal_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def stalled_operation(*_args: object, **_kwargs: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(
        loopback_module,
        "TERMINAL_STREAM_ERROR_TIMEOUT_SECONDS",
        0.01,
    )
    slack_sink = SlackStreamSink(
        slack_bot_token="xoxb-test",
        channel_id="C123",
        thread_ts="1700000000.000001",
        reaction_ts="1700000000.000001",
        session_id="session-1",
        workspace_id="workspace-1",
    )
    append_stream_text = AsyncMock(side_effect=stalled_operation)
    terminal_reaction = AsyncMock(side_effect=stalled_operation)
    monkeypatch.setattr(slack_sink, "_append_stream_text", append_stream_text)
    monkeypatch.setattr(slack_sink, "_set_terminal_reaction", terminal_reaction)

    handler = _make_handler()
    handler._stream_sink = slack_sink
    reader = asyncio.StreamReader()
    reader.feed_data(build_message(MessageType.EVENT, b"{"))
    reader.feed_eof()
    writer = MagicMock()
    writer.wait_closed = AsyncMock()

    result = await asyncio.wait_for(
        handler.handle_connection(
            reader,
            cast(asyncio.StreamWriter, writer),
        ),
        timeout=0.2,
    )

    assert result.classification is not None
    assert result.classification.kind is RuntimeErrorKind.AGENT_EXECUTOR_PROTOCOL_FAILED
    assert result.terminal_stream_error_emitted is False
    append_stream_text.assert_awaited_once()
    terminal_reaction.assert_not_awaited()
    assert slack_sink._is_closed is True


@pytest.mark.parametrize(
    "envelope",
    [
        {
            "type": "stream_event",
            "event": {"type": "approval_request"},
        },
        {
            "type": "stream_event",
            "event": {"type": "approval_request", "approval_items": []},
        },
        {
            "type": "stream_event",
            "event": {
                "type": "approval_request",
                "approval_items": [{"id": [], "name": "tool"}],
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "approval_request",
                "approval_items": [{"id": "call", "name": "tool", "input": []}],
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "approval_request",
                "approval_items": [{"id": "call", "name": "tool", "metadata": []}],
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "approval_request",
                "approval_items": [{"id": "call", "name": "tool", "status": "waiting"}],
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "approval_request",
                "approval_items": [{"id": "call", "name": "tool", "decision": []}],
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "approval_request",
                "approval_items": [
                    {
                        "id": "call",
                        "name": "tool",
                        "decision": {"value": "yes", "metadata": {}},
                    }
                ],
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "artifact",
                "artifact_data": {"op": "replace", "artifact": {}},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "artifact",
                "artifact_data": {"op": "upsert", "artifact": []},
            },
        },
        {"type": "stream_event", "event": {"type": "text_delta", "part_id": True}},
        {"type": "stream_event", "event": {"type": "text_delta", "text": []}},
        {
            "type": "stream_event",
            "event": {"type": "tool_call_start", "tool_call_id": []},
        },
        {
            "type": "stream_event",
            "event": {"type": "tool_call_start", "tool_input": []},
        },
        {
            "type": "stream_event",
            "event": {"type": "tool_result", "is_error": "false"},
        },
        {
            "type": "stream_event",
            "event": {"type": "compaction", "metadata": []},
        },
        {"type": "stream_event", "event": {"type": "text_delta", "timestamp": 1}},
        {"type": "message", "message": []},
        {"type": "message"},
        {"type": "session_line", "session_line": 1, "sdk_session_id": "sdk"},
        {"type": "session_line", "session_line": "{}", "sdk_session_id": ""},
        {"type": "session_line", "session_line": "{}", "internal": 1},
        {"type": "session_update", "sdk_session_id": "", "sdk_session_data": "{}"},
        {"type": "session_update", "sdk_session_id": "sdk"},
        {"type": "error"},
        {"type": "result", "result_usage": []},
        {"type": "result", "result_num_turns": True},
        {"type": "result", "result_duration_ms": "1"},
        {"type": "log", "log_level": "fatal", "log_message": "message"},
        {"type": "log", "log_level": "info", "log_message": []},
        {
            "type": "log",
            "log_level": "info",
            "log_message": "message",
            "log_extra": [],
        },
        {
            "type": "log",
            "log_level": "info",
            "log_message": "message",
            "log_extra": {"session_id": "spoofed"},
        },
        {
            "type": "log",
            "log_level": "info",
            "log_message": "message",
            "log_extra": {"self": "spoofed"},
        },
        {
            "type": "log",
            "log_level": "info",
            "log_message": "message",
            "log_extra": {"level": "spoofed"},
        },
        {
            "type": "log",
            "log_level": "info",
            "log_message": "message",
            "log_extra": {"message": "spoofed"},
        },
    ],
)
def test_runtime_envelope_parser_rejects_malformed_typed_fields(
    envelope: dict[str, object],
) -> None:
    with pytest.raises(RuntimeEnvelopeProtocolError):
        _runtime_envelope_from_json(orjson.dumps(envelope))


@pytest.mark.anyio
@pytest.mark.parametrize("session_line", ["", "{", "[]"])
async def test_handle_connection_classifies_malformed_session_line_as_protocol_failure(
    session_line: str,
) -> None:
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    reader = _reader_for_envelopes(
        RuntimeEventEnvelope.from_session_line(
            "sdk-session",
            session_line,
        )
    )
    writer = MagicMock()
    writer.wait_closed = AsyncMock()

    result = await handler.handle_connection(
        reader,
        cast(asyncio.StreamWriter, writer),
    )

    assert result.error == "Runtime sent an invalid event envelope"
    assert result.classification is not None
    assert result.classification.owner is RuntimeErrorOwner.PLATFORM
    assert result.classification.kind is RuntimeErrorKind.AGENT_EXECUTOR_PROTOCOL_FAILED
    assert result.classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    stream.error.assert_awaited_once_with("Runtime sent an invalid event envelope")
    assert result.terminal_stream_error_emitted is True
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


@pytest.mark.anyio
async def test_send_done_preserves_existing_error_state() -> None:
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    handler._result.error = "runtime failed"

    await handler.send_done()

    assert handler._result.success is False
    assert handler._result.error == "runtime failed"
    stream.error.assert_not_awaited()
    stream.done.assert_not_awaited()


@pytest.mark.anyio
async def test_emit_terminal_error_preserves_state_when_runtime_sends_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runtime cleanup ``send_done`` must preserve an earlier terminal error."""
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    capture = MagicMock()
    monkeypatch.setattr(loopback_module, "capture_activity_failure", capture)
    error = "provider request failed"
    classification = agent_executor_unclassified()

    emitted = await handler.emit_terminal_error(
        error,
        classification=classification,
    )
    await handler.send_done()

    result = handler.build_result()
    assert emitted is True
    assert result.success is False
    assert result.error == error
    assert result.classification == classification
    assert result.terminal_stream_error_emitted is True
    stream.error.assert_awaited_once_with(error)
    stream.done.assert_not_awaited()
    capture.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("runtime_already_preparing", [False, True])
async def test_executor_error_survives_concurrent_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
    runtime_already_preparing: bool,
) -> None:
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    capture = MagicMock()
    monkeypatch.setattr(loopback_module, "capture_activity_failure", capture)
    stream_entered = asyncio.Event()
    release_stream = asyncio.Event()
    prepare_entered = asyncio.Event()
    release_prepare = asyncio.Event()
    error = "provider request failed"
    classification = user_agent_execution_failed()

    async def stalled_error(message: str) -> None:
        if message == error:
            stream_entered.set()
            await release_stream.wait()

    async def stalled_prepare() -> _FakeStream:
        prepare_entered.set()
        await release_prepare.wait()
        return stream

    stream.error.side_effect = stalled_error
    runtime_task: asyncio.Task[None] | None = None
    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as tasks:
            if runtime_already_preparing:
                monkeypatch.setattr(handler, "prepare", stalled_prepare)
                runtime_task = tasks.create_task(
                    handler.send_error(
                        "secondary runtime failure",
                        cause=RuntimeError("secondary runtime failure"),
                    )
                )
                await prepare_entered.wait()
            terminal_task = tasks.create_task(
                handler.emit_terminal_error(error, classification=classification)
            )
            await stream_entered.wait()
            release_prepare.set()
            if runtime_task is None:
                runtime_task = tasks.create_task(
                    handler.send_error(
                        "secondary runtime failure",
                        cause=RuntimeError("secondary runtime failure"),
                    )
                )
            if runtime_already_preparing:
                # The runtime callback must block behind the in-flight
                # executor emission rather than racing past it.
                await asyncio.sleep(0)
                assert not runtime_task.done()
            release_stream.set()
            await runtime_task

    await handler.send_done()
    result = handler.build_result()
    assert terminal_task.result() is True
    assert result.success is False
    assert result.error == error
    assert result.classification == classification
    stream.error.assert_awaited_once_with(error)
    capture.assert_not_called()


@pytest.mark.anyio
async def test_executor_error_overrides_in_flight_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Executor failure arriving mid runtime stream delivery wins without duplicates."""
    handler = _make_handler()
    stream = _FakeStream()
    handler._stream_sink = stream  # ty: ignore[invalid-assignment]
    capture = MagicMock()
    monkeypatch.setattr(loopback_module, "capture_activity_failure", capture)
    stream_entered = asyncio.Event()
    release_stream = asyncio.Event()
    runtime_error = "secondary runtime failure"
    error = "provider request failed"
    classification = user_agent_execution_failed()

    async def stalled_error(message: str) -> None:
        if message == runtime_error:
            stream_entered.set()
            await release_stream.wait()

    stream.error.side_effect = stalled_error
    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(
                handler.send_error(
                    runtime_error,
                    cause=RuntimeError(runtime_error),
                )
            )
            await stream_entered.wait()
            terminal_task = tasks.create_task(
                handler.emit_terminal_error(error, classification=classification)
            )
            await asyncio.sleep(0)
            assert not terminal_task.done()
            release_stream.set()

    await handler.send_done()
    result = handler.build_result()
    assert terminal_task.result() is True
    assert result.success is False
    assert result.error == error
    assert result.classification == classification
    assert result.terminal_stream_error_emitted is True
    stream.error.assert_awaited_once_with(runtime_error)
    capture.assert_not_called()


@pytest.mark.anyio
async def test_parallel_approval_requests_accumulate_across_events() -> None:
    """N parallel gated tool calls arrive as N approval events; keep them all."""
    handler = _make_handler()
    handler._stream_sink = _FakeStream()  # ty: ignore[invalid-assignment]

    first = UnifiedStreamEvent.approval_request_event(
        [ToolCallContent(id="call-1", name="core.http_request", input={"n": 1})]
    )
    second = UnifiedStreamEvent.approval_request_event(
        [ToolCallContent(id="call-2", name="core.http_request", input={"n": 2})]
    )

    await handler._handle_stream_event(first)
    await handler._handle_stream_event(second)

    result = handler.build_result()
    assert result.approval_requested is True
    assert [item.id for item in result.approval_items] == ["call-1", "call-2"]
    assert handler._pending_approval_tool_call_ids == {"call-1", "call-2"}


@pytest.mark.anyio
async def test_accumulated_approval_request_copies_input() -> None:
    handler = _make_handler()
    handler._stream_sink = _FakeStream()  # ty: ignore[invalid-assignment]
    original_input = {"n": 1, "nested": {"flag": True}}

    event = UnifiedStreamEvent.approval_request_event(
        [
            ToolCallContent(
                id="call-1",
                name="core.http_request",
                input=original_input,
            )
        ]
    )

    await handler._handle_stream_event(event)

    original_input["n"] = 2
    original_input["nested"]["flag"] = False

    result = handler.build_result()
    assert result.approval_items[0].input == {"n": 1, "nested": {"flag": True}}


@pytest.mark.anyio
async def test_duplicate_approval_request_events_are_deduped() -> None:
    handler = _make_handler()
    handler._stream_sink = _FakeStream()  # ty: ignore[invalid-assignment]

    event = UnifiedStreamEvent.approval_request_event(
        [ToolCallContent(id="call-1", name="core.http_request", input={"n": 1})]
    )

    await handler._handle_stream_event(event)
    await handler._handle_stream_event(event)

    result = handler.build_result()
    assert [item.id for item in result.approval_items] == ["call-1"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "first_output",
    [
        UnifiedStreamEvent(type=StreamEventType.THINKING_DELTA, thinking="hm"),
        UnifiedStreamEvent(type=StreamEventType.TEXT_DELTA, text="hi"),
        UnifiedStreamEvent(
            type=StreamEventType.TOOL_CALL_START,
            tool_call_id="call-1",
            tool_name="core.http_request",
        ),
    ],
    ids=["thinking", "text", "tool_call"],
)
async def test_first_token_at_marks_first_model_output_only(
    first_output: UnifiedStreamEvent,
) -> None:
    handler = _make_handler()
    handler._stream_sink = _FakeStream()  # ty: ignore[invalid-assignment]

    await handler._handle_stream_event(
        UnifiedStreamEvent(type=StreamEventType.MESSAGE_START)
    )
    assert handler.build_result().first_token_at is None

    await handler._handle_stream_event(first_output)
    first_token_at = handler.build_result().first_token_at
    assert first_token_at is not None

    await handler._handle_stream_event(
        UnifiedStreamEvent(type=StreamEventType.TEXT_DELTA, text="hi")
    )
    assert handler.build_result().first_token_at == first_token_at


@pytest.mark.anyio
async def test_host_runtime_capture_uses_original_exception_before_stream_failure(
    monkeypatch: pytest.MonkeyPatch, loopback_input: LoopbackInput
) -> None:
    handler = LoopbackHandler(input=loopback_input)
    original = RuntimeError("synthetic source failure")
    capture = MagicMock(return_value=None)
    monkeypatch.setattr(loopback_module, "capture_activity_failure", capture)
    monkeypatch.setattr(handler, "prepare", AsyncMock())
    monkeypatch.setattr(
        handler, "_emit_terminal_stream_error", AsyncMock(side_effect=OSError())
    )
    with pytest.raises(OSError):
        await handler.send_error("runtime failed", cause=original)
    result = handler.build_result()
    assert result.classification is not None
    capture.assert_called_once_with(
        original, result.classification, existing_capture=None
    )
    assert result.error == "runtime failed"
