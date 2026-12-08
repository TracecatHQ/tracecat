from __future__ import annotations

import copy
import uuid
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import orjson
import pytest
from claude_agent_sdk.types import AssistantMessage, ThinkingBlock, UserMessage
from sqlalchemy.dialects import postgresql

from tracecat.agent.channels.enums import ChannelBotProvider
from tracecat.agent.channels.messages import ChannelMessage, ChannelMessageSender
from tracecat.agent.runtime.claude_code.session_lines import (
    APPROVAL_CONTINUATION_PROMPT,
    MODEL_CONTEXT_PROMPT_PREFIX,
    mark_hidden_continuation,
)
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.history import prepare_session_history
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.chat.enums import MessageKind
from tracecat.db.models import AgentSession


def _mock_scalar_result(items: list[Any]) -> Mock:
    scalars = MagicMock()
    scalars.all.return_value = items
    scalars.__iter__.return_value = iter(items)
    result = Mock()
    result.scalars.return_value = scalars
    result.scalar_one_or_none.return_value = items[0] if items else None
    return result


def _build_service() -> tuple[AgentSessionService, AgentSession]:
    workspace_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=workspace_id,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:execute"}),
    )
    session = SimpleNamespace()
    service = AgentSessionService(cast(Any, session), role)
    agent_session = AgentSession(
        workspace_id=workspace_id,
        title="Chat",
        created_by=None,
        entity_type="case",
        entity_id=uuid.uuid4(),
    )
    agent_session.id = uuid.uuid4()
    return service, agent_session


@pytest.mark.anyio
async def test_list_messages_maps_cancelled_marker() -> None:
    service, agent_session = _build_service()
    cancelled_entry = SimpleNamespace(
        id=uuid.uuid4(),
        kind=MessageKind.CANCELLED.value,
        author_id=None,
        origin=None,
        content={
            "type": "cancelled",
            "reason": "user_cancel",
            "timestamp": "2026-07-02T00:00:00Z",
        },
    )

    service.get_session = AsyncMock(return_value=agent_session)
    service.session.execute = AsyncMock(
        side_effect=[
            _mock_scalar_result([]),
            _mock_scalar_result([cancelled_entry]),
        ]
    )

    messages = await service.list_messages(agent_session.id)

    assert len(messages) == 1
    assert messages[0].kind == MessageKind.CANCELLED
    assert messages[0].cancelled == {"reason": "user_cancel"}


@pytest.mark.anyio
async def test_load_session_history_omits_cancelled_marker_rows() -> None:
    service, _ = _build_service()
    session_id = uuid.uuid4()
    sdk_session = SimpleNamespace(
        id=session_id,
        parent_session_id=None,
        spawned_by_session_id=None,
        forked_from_session_id=None,
        forked_from_sdk_session_id=None,
        sdk_session_id="sdk-session-123",
        curr_run_id=None,
    )
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "user",
                "uuid": "prompt-uuid",
                "message": {"role": "user", "content": "List cases."},
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CANCELLED.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "cancelled",
                "reason": "user_cancel",
                "timestamp": "2026-07-02T00:00:00Z",
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "assistant",
                "uuid": "answer-uuid",
                "parentUuid": "prompt-uuid",
                "message": {"content": [{"type": "text", "text": "Stopped early."}]},
            },
        ),
    ]

    service.get_session = AsyncMock(return_value=sdk_session)
    service.session.execute = AsyncMock(return_value=_mock_scalar_result(entries))

    history = await service.load_session_history(session_id)

    assert history is not None
    lines = [orjson.loads(line) for line in history.sdk_session_data.splitlines()]
    assert [line["uuid"] for line in lines] == ["prompt-uuid", "answer-uuid"]
    assert "cancelled" not in history.sdk_session_data


@pytest.mark.anyio
async def test_display_only_context_splits_ui_from_model_history() -> None:
    """Raw source text is visible while the full prompt only reaches the model."""
    service, sdk_session = _build_service()
    session_id = sdk_session.id
    sdk_session.sdk_session_id = "sdk-session-123"
    context_prompt = f"{MODEL_CONTEXT_PROMPT_PREFIX}hidden thread instructions"
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "user",
                "uuid": "display-uuid",
                "isDisplayOnly": True,
                "message": {"role": "user", "content": "Raw comment content"},
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.INTERNAL.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "user",
                "uuid": "context-uuid",
                "message": {"role": "user", "content": context_prompt},
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "assistant",
                "uuid": "answer-uuid",
                "parentUuid": "context-uuid",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Agent answer"}],
                },
            },
        ),
    ]
    service.get_session = AsyncMock(return_value=sdk_session)
    service.session.execute = AsyncMock(
        side_effect=[
            _mock_scalar_result(entries),
            _mock_scalar_result([]),
            _mock_scalar_result(entries),
        ]
    )

    history = await service.load_session_history(session_id)
    assert history is not None
    model_lines = [orjson.loads(line) for line in history.sdk_session_data.splitlines()]
    assert [line["uuid"] for line in model_lines] == [
        "context-uuid",
        "answer-uuid",
    ]

    messages = await service.list_messages(session_id)
    assert len(messages) == 2
    assert isinstance(messages[0].message, UserMessage)
    assert messages[0].message.content == "Raw comment content"
    assert all(context_prompt not in str(message.message) for message in messages)


@pytest.mark.anyio
async def test_load_session_history_prefers_exact_raw_nul_content() -> None:
    service, _ = _build_service()
    session_id = uuid.uuid4()
    sdk_session = SimpleNamespace(
        id=session_id,
        parent_session_id=None,
        spawned_by_session_id=None,
        forked_from_session_id=None,
        forked_from_sdk_session_id=None,
        sdk_session_id="sdk-session-123",
        curr_run_id=None,
    )
    raw_line = (
        r'{"type":"user","uuid":"raw-uuid","message":{"role":"user",'
        r'"content":["left\u0000right","literal\\u0000text"]}}'
    )
    payload = prepare_session_history(
        orjson.loads(raw_line),
        raw_session_line=raw_line,
    )
    entry = SimpleNamespace(
        id=uuid.uuid4(),
        kind=MessageKind.CHAT_MESSAGE.value,
        author_id=None,
        origin=None,
        content=payload.content,
        raw_session_line=payload.raw_session_line,
    )

    service.get_session = AsyncMock(return_value=sdk_session)
    service.session.execute = AsyncMock(return_value=_mock_scalar_result([entry]))

    history = await service.load_session_history(session_id)

    assert history is not None
    assert history.sdk_session_data == raw_line
    [actual_nul, literal_escape] = orjson.loads(history.sdk_session_data)["message"][
        "content"
    ]
    assert actual_nul == "left\x00right"
    assert literal_escape == r"literal\u0000text"


@pytest.mark.anyio
async def test_load_session_history_omits_internal_rows_and_repairs_parent_chain() -> (
    None
):
    service, _ = _build_service()
    session_id = uuid.uuid4()
    sdk_session = SimpleNamespace(
        id=session_id,
        parent_session_id=None,
        spawned_by_session_id=None,
        forked_from_session_id=None,
        forked_from_sdk_session_id=None,
        sdk_session_id="sdk-session-123",
        curr_run_id=None,
    )
    tool_result_uuid = "tool-result-uuid"
    thinking_uuid = "thinking-uuid"
    answer_uuid = "answer-uuid"
    answer_raw_line = (
        r'{"type":"assistant","uuid":"answer-uuid",'
        r'"parentUuid":"thinking-uuid","message":{"content":['
        r'{"type":"text","text":"There are\u0000no cases."}]}}'
    )
    answer_payload = prepare_session_history(
        orjson.loads(answer_raw_line),
        raw_session_line=answer_raw_line,
    )
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "user",
                "uuid": tool_result_uuid,
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call_123"}],
                },
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.INTERNAL.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "user",
                "uuid": "meta-uuid",
                "isMeta": True,
                "parentUuid": tool_result_uuid,
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Continue from where you left off.",
                        }
                    ],
                },
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.INTERNAL.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "assistant",
                "uuid": "synthetic-uuid",
                "parentUuid": "meta-uuid",
                "message": {"model": "<synthetic>", "content": []},
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.INTERNAL.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "user",
                "uuid": "prompt-uuid",
                "parentUuid": "synthetic-uuid",
                "message": {
                    "role": "user",
                    "content": APPROVAL_CONTINUATION_PROMPT,
                },
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.INTERNAL.value,
            author_id=None,
            origin=None,
            raw_session_line=None,
            content={
                "type": "assistant",
                "uuid": thinking_uuid,
                "parentUuid": "prompt-uuid",
                "message": {
                    "content": [
                        {
                            "type": "thinking",
                            "thinking": "Saw hidden continuation prompts.",
                        }
                    ]
                },
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            content=answer_payload.content,
            raw_session_line=answer_payload.raw_session_line,
        ),
    ]

    service.get_session = AsyncMock(return_value=sdk_session)
    service.session.execute = AsyncMock(return_value=_mock_scalar_result(entries))

    history = await service.load_session_history(session_id)

    assert history is not None
    assert history.sdk_session_id == "sdk-session-123"
    lines = [orjson.loads(line) for line in history.sdk_session_data.splitlines()]
    assert [line["uuid"] for line in lines] == [tool_result_uuid, answer_uuid]
    assert lines[1]["parentUuid"] == tool_result_uuid
    assert lines[1]["message"]["content"][0]["text"] == "There are\x00no cases."
    assert "Continue" not in history.sdk_session_data


def _history_row(kind: MessageKind, content: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), kind=kind.value, raw_session_line=None, content=content
    )


@pytest.mark.anyio
@pytest.mark.parametrize("answered", [True, False])
async def test_load_session_history_keeps_meta_prompt_between_assistant_messages(
    answered: bool,
) -> None:
    """A hidden prompt that separates two assistant messages stays in history.

    After a stream dies mid-response, Claude Code keeps the completed blocks
    and asks the model to resume with a hidden meta prompt. Without it the
    rebuilt transcript has two adjacent assistant messages. A meta prompt that
    no assistant message answers is still dropped.
    """
    service, _ = _build_service()
    session_id = uuid.uuid4()
    service.get_session = AsyncMock(
        return_value=SimpleNamespace(
            id=session_id,
            forked_from_session_id=None,
            forked_from_sdk_session_id=None,
            sdk_session_id="sdk-session-123",
        )
    )
    next_row = (
        _history_row(
            MessageKind.CHAT_MESSAGE,
            {
                "type": "assistant",
                "uuid": "resumed-uuid",
                "parentUuid": "attachment-uuid",
                "message": {
                    "id": "msg_2",
                    "content": [{"type": "text", "text": "Resumed answer."}],
                },
            },
        )
        if answered
        else _history_row(
            MessageKind.CHAT_MESSAGE,
            {
                "type": "user",
                "uuid": "next-prompt-uuid",
                "parentUuid": "attachment-uuid",
                "message": {"role": "user", "content": "Next question."},
            },
        )
    )
    entries = [
        _history_row(
            MessageKind.CHAT_MESSAGE,
            {
                "type": "user",
                "uuid": "prompt-uuid",
                "message": {"role": "user", "content": "Summarize the case."},
            },
        ),
        _history_row(
            MessageKind.CHAT_MESSAGE,
            {
                "type": "assistant",
                "uuid": "partial-uuid",
                "parentUuid": "prompt-uuid",
                "message": {
                    "id": "msg_1",
                    "content": [{"type": "text", "text": "Partial answer."}],
                },
            },
        ),
        _history_row(
            MessageKind.INTERNAL,
            {
                "type": "user",
                "uuid": "meta-uuid",
                "isMeta": True,
                "parentUuid": "partial-uuid",
                "message": {"role": "user", "content": "Resume where it stopped."},
            },
        ),
        _history_row(
            MessageKind.INTERNAL,
            {
                "type": "attachment",
                "uuid": "attachment-uuid",
                "parentUuid": "meta-uuid",
            },
        ),
        next_row,
    ]
    service.session.execute = AsyncMock(return_value=_mock_scalar_result(entries))

    history = await service.load_session_history(session_id)

    assert history is not None
    lines = [orjson.loads(line) for line in history.sdk_session_data.splitlines()]
    if answered:
        assert [line["uuid"] for line in lines] == [
            "prompt-uuid",
            "partial-uuid",
            "meta-uuid",
            "resumed-uuid",
        ]
        assert [line["type"] for line in lines] == [
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert lines[3]["parentUuid"] == "meta-uuid"
    else:
        assert [line["uuid"] for line in lines] == [
            "prompt-uuid",
            "partial-uuid",
            "next-prompt-uuid",
        ]
        assert lines[2]["parentUuid"] == "partial-uuid"


@pytest.mark.anyio
async def test_load_session_history_hides_continuation_under_unanswered_meta() -> None:
    """A mis-kinded continuation prompt under a dropped meta row stays hidden."""
    service, _ = _build_service()
    session_id = uuid.uuid4()
    service.get_session = AsyncMock(
        return_value=SimpleNamespace(
            id=session_id,
            forked_from_session_id=None,
            forked_from_sdk_session_id=None,
            sdk_session_id="sdk-session-123",
        )
    )
    entries = [
        _history_row(
            MessageKind.CHAT_MESSAGE,
            {
                "type": "user",
                "uuid": "prompt-uuid",
                "message": {"role": "user", "content": "Summarize the case."},
            },
        ),
        _history_row(
            MessageKind.CHAT_MESSAGE,
            {
                "type": "assistant",
                "uuid": "partial-uuid",
                "parentUuid": "prompt-uuid",
                "message": {
                    "id": "msg_1",
                    "content": [{"type": "text", "text": "Partial answer."}],
                },
            },
        ),
        _history_row(
            MessageKind.INTERNAL,
            {
                "type": "user",
                "uuid": "meta-uuid",
                "isMeta": True,
                "parentUuid": "partial-uuid",
                "message": {"role": "user", "content": "Resume where it stopped."},
            },
        ),
        _history_row(
            MessageKind.CHAT_MESSAGE,
            {
                "type": "user",
                "uuid": "continue-uuid",
                "parentUuid": "meta-uuid",
                "message": {"role": "user", "content": APPROVAL_CONTINUATION_PROMPT},
            },
        ),
    ]
    service.session.execute = AsyncMock(return_value=_mock_scalar_result(entries))

    history = await service.load_session_history(session_id)

    assert history is not None
    lines = [orjson.loads(line) for line in history.sdk_session_data.splitlines()]
    assert [line["uuid"] for line in lines] == ["prompt-uuid", "partial-uuid"]


@pytest.mark.anyio
async def test_list_messages_skips_misclassified_continuation_artifacts() -> None:
    service, agent_session = _build_service()
    session_id = agent_session.id
    prompt_uuid = "prompt-uuid"
    thinking_uuid = "thinking-uuid"
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.INTERNAL.value,
            author_id=None,
            origin=None,
            content={
                "type": "assistant",
                "uuid": "synthetic-uuid",
                "message": {"model": "<synthetic>", "content": []},
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            content={
                "type": "user",
                "uuid": prompt_uuid,
                "parentUuid": "synthetic-uuid",
                "message": {
                    "role": "user",
                    "content": APPROVAL_CONTINUATION_PROMPT,
                },
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            content={
                "type": "assistant",
                "uuid": thinking_uuid,
                "parentUuid": prompt_uuid,
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "thinking",
                            "thinking": "Saw hidden continuation prompts.",
                        }
                    ],
                },
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            content={
                "type": "assistant",
                "uuid": "answer-uuid",
                "parentUuid": thinking_uuid,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "There are no cases."}],
                },
            },
        ),
    ]

    service.get_session = AsyncMock(return_value=agent_session)
    service.session.execute = AsyncMock(
        side_effect=[
            _mock_scalar_result([]),
            _mock_scalar_result(entries),
        ]
    )

    messages = await service.list_messages(session_id)

    assert len(messages) == 1
    assert messages[0].message is not None


@pytest.mark.anyio
async def test_list_messages_keeps_thinking_after_internal_context_rows() -> None:
    # Claude Code parents each step to internal attachment and skill-load rows;
    # the reasoning that follows them is part of the turn, not a continuation.
    service, agent_session = _build_service()
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.INTERNAL.value,
            author_id=None,
            origin=None,
            content={
                "type": "user",
                "uuid": "skill-uuid",
                "isMeta": True,
                "message": {"role": "user", "content": "Base directory for skill"},
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.INTERNAL.value,
            author_id=None,
            origin=None,
            content={
                "type": "attachment",
                "uuid": "attachment-uuid",
                "parentUuid": "skill-uuid",
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            content={
                "type": "assistant",
                "uuid": "thinking-uuid",
                "parentUuid": "attachment-uuid",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet",
                    "content": [
                        {"type": "thinking", "thinking": "Check the cases first."}
                    ],
                },
            },
        ),
    ]

    service.get_session = AsyncMock(return_value=agent_session)
    service.session.execute = AsyncMock(
        side_effect=[
            _mock_scalar_result([]),
            _mock_scalar_result(entries),
        ]
    )

    messages = await service.list_messages(agent_session.id)

    assert len(messages) == 1
    assert isinstance(messages[0].message, AssistantMessage)
    assert isinstance(messages[0].message.content[0], ThinkingBlock)


@pytest.mark.parametrize("parent_uuid", [["parent"], {"id": "parent"}, None])
def test_mark_hidden_continuation_ignores_malformed_parent(
    parent_uuid: object,
) -> None:
    hidden = {"parent"}
    line = {"uuid": "child", "parentUuid": parent_uuid}

    assert not mark_hidden_continuation(line, hidden, internal_row=True)
    assert hidden == {"parent"}


CHANNEL_MESSAGE = ChannelMessage(
    provider=ChannelBotProvider.SLACK,
    text="triage this",
    sender=ChannelMessageSender(provider_user_id="U1"),
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("entity_type", "origin", "decoded"),
    [
        # A channel message steered into a web-started session still decodes.
        (AgentSessionEntity.CASE, UserMessageOrigin.CHANNEL, True),
        (AgentSessionEntity.EXTERNAL_CHANNEL, UserMessageOrigin.CHANNEL, True),
        # Text typed in Tracecat that reads as a channel message never does.
        (AgentSessionEntity.CASE, UserMessageOrigin.TRACECAT, False),
        (AgentSessionEntity.EXTERNAL_CHANNEL, UserMessageOrigin.TRACECAT, False),
        (AgentSessionEntity.EXTERNAL_CHANNEL, None, False),
    ],
)
async def test_list_messages_decodes_only_rows_channel_ingress_wrote(
    entity_type: AgentSessionEntity, origin: UserMessageOrigin | None, decoded: bool
) -> None:
    service, agent_session = _build_service()
    agent_session.entity_type = entity_type.value
    entry = SimpleNamespace(
        id=uuid.uuid4(),
        kind=MessageKind.CHAT_MESSAGE.value,
        author_id=None,
        origin=origin,
        content={
            "type": "user",
            "message": {"role": "user", "content": CHANNEL_MESSAGE.render()},
        },
    )
    service.get_session = AsyncMock(return_value=agent_session)
    service.session.execute = AsyncMock(
        side_effect=[_mock_scalar_result([]), _mock_scalar_result([entry])]
    )

    messages = await service.list_messages(agent_session.id)

    assert len(messages) == 1
    assert isinstance(messages[0].message, UserMessage)
    assert messages[0].channel_message == (CHANNEL_MESSAGE if decoded else None)


@pytest.mark.anyio
async def test_load_session_history_preserves_entry_content_on_parent_relink() -> None:
    """Relinking parentUuid uses copy-on-write and skips cancelled rows before decode."""
    service, _ = _build_service()
    session_id = uuid.uuid4()
    sdk_session = SimpleNamespace(
        id=session_id,
        parent_session_id=None,
        spawned_by_session_id=None,
        forked_from_session_id=None,
        forked_from_sdk_session_id=None,
        sdk_session_id="sdk-session-123",
        curr_run_id=None,
    )
    user_content = {
        "type": "user",
        "uuid": "user-uuid",
        "message": {"role": "user", "content": "Investigate alert."},
    }
    internal_content = {
        "type": "user",
        "uuid": "internal-uuid",
        "parentUuid": "user-uuid",
        "isMeta": True,
        "message": {"role": "user", "content": "meta"},
    }
    cancelled_content = {
        "type": "cancelled",
        "reason": "user_cancel",
    }
    answer_content = {
        "type": "assistant",
        "uuid": "answer-uuid",
        "parentUuid": "internal-uuid",
        "message": {"content": [{"type": "text", "text": "All clear."}]},
    }
    original_snapshots = [
        copy.deepcopy(user_content),
        copy.deepcopy(internal_content),
        copy.deepcopy(cancelled_content),
        copy.deepcopy(answer_content),
    ]
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            raw_session_line=None,
            content=user_content,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.INTERNAL.value,
            raw_session_line=None,
            content=internal_content,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CANCELLED.value,
            # Invalid raw bytes would warn if decoded; cancelled rows must skip first.
            raw_session_line=b"not-valid-json",
            content=cancelled_content,
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            raw_session_line=None,
            content=answer_content,
        ),
    ]
    service.get_session = AsyncMock(return_value=sdk_session)
    service.session.execute = AsyncMock(return_value=_mock_scalar_result(entries))

    history = await service.load_session_history(session_id)

    assert history is not None
    lines = [orjson.loads(line) for line in history.sdk_session_data.splitlines()]
    assert [line["uuid"] for line in lines] == ["user-uuid", "answer-uuid"]
    assert lines[1]["parentUuid"] == "user-uuid"

    # Original SQLAlchemy JSONB dicts must not be mutated.
    assert [entry.content for entry in entries] == original_snapshots
    assert answer_content["parentUuid"] == "internal-uuid"


@pytest.mark.anyio
async def test_visible_history_entries_defers_raw_session_line() -> None:
    """Message reads defer AgentSessionHistory.raw_session_line."""
    service, agent_session = _build_service()
    captured_stmts: list[Any] = []

    async def capture_execute(stmt: Any) -> Mock:
        captured_stmts.append(stmt)
        return _mock_scalar_result([])

    service.session.execute = AsyncMock(side_effect=capture_execute)

    await service._visible_history_entries(
        session_ids=[agent_session.id],
        current_run_id=None,
        approval_tool_call_ids=set(),
        include_active=True,
    )

    assert len(captured_stmts) == 1
    compiled_sql = str(captured_stmts[0].compile(dialect=postgresql.dialect()))
    assert "agent_session_history.content" in compiled_sql
    assert "raw_session_line" not in compiled_sql
