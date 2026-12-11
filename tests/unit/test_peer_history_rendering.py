"""Unit tests for peer history rendering and scoped approval attachment."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from sqlalchemy.dialects import postgresql

from tracecat.agent.adapter.vercel import convert_chat_messages_to_ui
from tracecat.agent.approvals.enums import ApprovalStatus
from tracecat.agent.session.service import AgentSessionService
from tracecat.auth.types import Role
from tracecat.chat.enums import MessageKind
from tracecat.db.models import AgentSession, Approval


def _mock_scalar_result(items: list[Any]) -> Mock:
    scalars = MagicMock()
    scalars.all.return_value = items
    scalars.__iter__.return_value = iter(items)
    result = Mock()
    result.scalars.return_value = scalars
    result.scalar_one_or_none.return_value = items[0] if items else None
    return result


def _build_service() -> tuple[AgentSessionService, uuid.UUID]:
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
    return service, workspace_id


def _make_session(
    workspace_id: uuid.UUID,
    *,
    spawned_by_session_id: uuid.UUID | None = None,
) -> AgentSession:
    agent_session = AgentSession(
        workspace_id=workspace_id,
        title="Chat",
        created_by=None,
        entity_type="case",
        entity_id=uuid.uuid4(),
        spawned_by_session_id=spawned_by_session_id,
    )
    agent_session.id = uuid.uuid4()
    return agent_session


@pytest.mark.anyio
async def test_list_messages_renders_peer_message_and_peer_notice_rows() -> None:
    service, workspace_id = _build_service()
    agent_session = _make_session(workspace_id)
    peer_sid = str(uuid.uuid4())
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.PEER_MESSAGE.value,
            author_id=None,
            origin=None,
            content={
                "type": "peer-message",
                "from_peer": "root",
                "session_id": peer_sid,
                "hop": 1,
                "text": "Investigate alert 42",
                "timestamp": "2026-07-02T00:00:00Z",
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.PEER_NOTICE.value,
            author_id=None,
            origin=None,
            content={
                "type": "peer-notice",
                "peer": "analyst",
                "session_id": peer_sid,
                "status": "completed",
                "submission_id": 2,
                "chars": 128,
                "excerpt": "Alert 42 is benign.",
                "timestamp": "2026-07-02T00:01:00Z",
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

    assert len(messages) == 2
    assert messages[0].kind == MessageKind.PEER_MESSAGE
    assert messages[0].message is None
    assert messages[0].peer_message is not None
    assert messages[0].peer_message.from_peer == "root"
    assert messages[0].peer_message.session_id == peer_sid
    assert messages[0].peer_message.hop == 1
    assert messages[0].peer_message.text == "Investigate alert 42"

    assert messages[1].kind == MessageKind.PEER_NOTICE
    assert messages[1].message is None
    assert messages[1].peer_notice is not None
    assert messages[1].peer_notice.peer == "analyst"
    assert messages[1].peer_notice.session_id == peer_sid
    assert messages[1].peer_notice.status == "completed"
    assert messages[1].peer_notice.submission_id == 2
    assert messages[1].peer_notice.chars == 128
    assert messages[1].peer_notice.excerpt == "Alert 42 is benign."


@pytest.mark.anyio
async def test_list_messages_respects_kinds_filter_for_peer_rows() -> None:
    service, workspace_id = _build_service()
    agent_session = _make_session(workspace_id)
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.PEER_MESSAGE.value,
            author_id=None,
            origin=None,
            content={"from_peer": "root", "text": "hello peer"},
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.PEER_NOTICE.value,
            author_id=None,
            origin=None,
            content={"peer": "analyst", "status": "completed"},
        ),
    ]

    service.get_session = AsyncMock(return_value=agent_session)
    service.session.execute = AsyncMock(
        side_effect=[
            _mock_scalar_result([]),
            _mock_scalar_result(entries),
        ]
    )

    messages = await service.list_messages(
        agent_session.id,
        kinds=[MessageKind.PEER_NOTICE],
    )

    assert len(messages) == 1
    assert messages[0].kind == MessageKind.PEER_NOTICE


@pytest.mark.anyio
async def test_list_messages_does_not_attach_author_to_assistant_rows() -> None:
    service, workspace_id = _build_service()
    agent_session = _make_session(workspace_id)
    author_id = uuid.uuid4()
    user_row = SimpleNamespace(
        id=author_id,
        name="Alex Example",
        email="alex@example.com",
    )
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=author_id,
            origin=None,
            content={
                "type": "user",
                "message": {"role": "user", "content": "Run check"},
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=author_id,
            origin=None,
            content={
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Restated peer tool call"}],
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
    service.session.scalars = AsyncMock(return_value=[user_row])

    messages = await service.list_messages(
        agent_session.id,
        with_authors=True,
        name_linked_senders=False,
    )

    assert len(messages) == 2
    assert messages[0].author is not None
    assert messages[0].author.id == author_id
    assert messages[1].author is None


@pytest.mark.anyio
async def test_list_messages_for_spawned_peer_loads_only_its_own_root_approvals() -> (
    None
):
    service, workspace_id = _build_service()
    root_session = _make_session(workspace_id)
    peer_session = _make_session(workspace_id, spawned_by_session_id=root_session.id)

    now = datetime.now(UTC)
    peer_approval = Approval(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        session_id=root_session.id,
        tool_call_id="peer-call-1",
        tool_name="core__case__close_case",
        tool_call_args={"case_id": "123"},
        status=ApprovalStatus.PENDING,
        created_at=now,
    )
    sibling_approval = Approval(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        session_id=root_session.id,
        tool_call_id="sibling-call-9",
        tool_name="core__case__delete_case",
        tool_call_args={"case_id": "999"},
        status=ApprovalStatus.PENDING,
        created_at=now,
    )
    root_approval = Approval(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        session_id=root_session.id,
        tool_call_id="root-call-0",
        tool_name="core__workflow__trigger",
        tool_call_args={},
        status=ApprovalStatus.PENDING,
        created_at=now,
    )

    peer_entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            content={
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "peer-call-1",
                            "name": "core__case__close_case",
                            "input": {"case_id": "123"},
                        }
                    ],
                },
            },
        )
    ]

    async def fake_get_session(session_id: uuid.UUID) -> AgentSession | None:
        if session_id == peer_session.id:
            return peer_session
        if session_id == root_session.id:
            return root_session
        return None

    service.get_session = AsyncMock(side_effect=fake_get_session)
    executed_stmts: list[Any] = []

    async def fake_execute(stmt: Any) -> Mock:
        executed_stmts.append(stmt)
        if len(executed_stmts) == 1:
            return _mock_scalar_result([peer_approval, sibling_approval, root_approval])
        return _mock_scalar_result(peer_entries)

    service.session.execute = AsyncMock(side_effect=fake_execute)

    messages = await service.list_messages(peer_session.id)

    # Approval query is workspace-scoped and includes the spawning root session.
    approval_sql = str(
        executed_stmts[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert str(workspace_id) in approval_sql
    assert str(root_session.id) in approval_sql
    assert str(peer_session.id) in approval_sql

    # Only this peer's own tool_call_id emits an approval request; sibling and
    # root approvals never appear in the peer transcript.
    assert [m.kind for m in messages] == [
        MessageKind.CHAT_MESSAGE,
        MessageKind.APPROVAL_REQUEST,
    ]
    assert messages[1].approval is not None
    assert messages[1].approval.tool_call_id == "peer-call-1"
    assert messages[1].approval.id == peer_approval.id


@pytest.mark.anyio
async def test_list_messages_ignores_unreadable_spawning_ancestor() -> None:
    service, workspace_id = _build_service()
    other_root_id = uuid.uuid4()
    peer_session = _make_session(workspace_id, spawned_by_session_id=other_root_id)

    async def fake_get_session(session_id: uuid.UUID) -> AgentSession | None:
        if session_id == peer_session.id:
            return peer_session
        return None

    service.get_session = AsyncMock(side_effect=fake_get_session)
    executed_stmts: list[Any] = []

    async def fake_execute(stmt: Any) -> Mock:
        executed_stmts.append(stmt)
        return _mock_scalar_result([])

    service.session.execute = AsyncMock(side_effect=fake_execute)

    await service.list_messages(peer_session.id)

    approval_sql = str(
        executed_stmts[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert str(other_root_id) not in approval_sql


@pytest.mark.anyio
async def test_list_messages_falls_back_to_entry_created_at_when_line_has_no_timestamp() -> (
    None
):
    service, workspace_id = _build_service()
    agent_session = _make_session(workspace_id)
    row_time = datetime(2026, 12, 10, 0, 0, 5, tzinfo=UTC)
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            created_at=row_time,
            content={
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "Done"}],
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
    assert messages[0].created_at == row_time


@pytest.mark.anyio
async def test_list_messages_restores_created_at_for_projected_rows_and_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Projected rows without created_at (including markers) recover DB timestamps."""
    service, workspace_id = _build_service()
    agent_session = _make_session(workspace_id)
    t_reply = datetime(2026, 12, 10, 0, 0, 1, tzinfo=UTC)
    t_compact = datetime(2026, 12, 10, 0, 0, 2, tzinfo=UTC)
    t_cancel = datetime(2026, 12, 10, 0, 0, 3, tzinfo=UTC)
    t_peer_msg = datetime(2026, 12, 10, 0, 0, 4, tzinfo=UTC)
    t_peer_notice = datetime(2026, 12, 10, 0, 0, 5, tzinfo=UTC)

    # Reconstructed display rows (like the agent runtime's display_row helper)
    # omit created_at and line-level timestamp while keeping surrogate_id.
    projected_entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            session_id=agent_session.id,
            surrogate_id=101,
            kind=MessageKind.CHAT_MESSAGE.value,
            author_id=None,
            origin=None,
            created_at=None,
            content={
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "Done"}],
                },
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            session_id=agent_session.id,
            surrogate_id=102,
            kind=MessageKind.COMPACTION.value,
            author_id=None,
            origin=None,
            created_at=None,
            content={"compactMetadata": {}},
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            session_id=agent_session.id,
            surrogate_id=103,
            kind=MessageKind.CANCELLED.value,
            author_id=None,
            origin=None,
            created_at=None,
            content={"reason": "user"},
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            session_id=agent_session.id,
            surrogate_id=104,
            kind=MessageKind.PEER_MESSAGE.value,
            author_id=None,
            origin=None,
            created_at=None,
            content={"from_peer": "analyst", "text": "Check IOC"},
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            session_id=agent_session.id,
            surrogate_id=105,
            kind=MessageKind.PEER_NOTICE.value,
            author_id=None,
            origin=None,
            created_at=None,
            content={"peer": "analyst", "status": "completed"},
        ),
    ]

    history_adapter = Mock()
    history_adapter.load = AsyncMock(return_value=projected_entries)
    history_adapter.project = Mock(side_effect=lambda entry: entry.content)
    backend = SimpleNamespace(history=history_adapter)
    monkeypatch.setattr(
        "tracecat.agent.session.service.find_agent_backend",
        lambda _backend_id: backend,
    )

    service.get_session = AsyncMock(return_value=agent_session)
    executed_stmts: list[Any] = []
    timestamp_result = Mock()
    timestamp_result.all.return_value = [
        (101, t_reply),
        (102, t_compact),
        (103, t_cancel),
        (104, t_peer_msg),
        (105, t_peer_notice),
    ]

    async def fake_execute(stmt: Any) -> Mock:
        executed_stmts.append(stmt)
        if len(executed_stmts) == 1:
            return _mock_scalar_result([])
        return timestamp_result

    service.session.execute = AsyncMock(side_effect=fake_execute)

    messages = await service.list_messages(agent_session.id)

    assert [m.kind for m in messages] == [
        MessageKind.CHAT_MESSAGE,
        MessageKind.COMPACTION,
        MessageKind.CANCELLED,
        MessageKind.PEER_MESSAGE,
        MessageKind.PEER_NOTICE,
    ]
    assert [m.created_at for m in messages] == [
        t_reply,
        t_compact,
        t_cancel,
        t_peer_msg,
        t_peer_notice,
    ]

    # Verify the lookup query is workspace- and session-scoped.
    ts_sql = str(
        executed_stmts[1].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert str(workspace_id) in ts_sql
    assert str(agent_session.id) in ts_sql

    # Verify Vercel UI projection preserves metadata.created_at on ordinary rows and markers.
    ui_messages = convert_chat_messages_to_ui(messages)
    assert [(m.metadata or {}).get("created_at") for m in ui_messages] == [
        t_reply.isoformat(),
        t_compact.isoformat(),
        t_cancel.isoformat(),
        t_peer_msg.isoformat(),
        t_peer_notice.isoformat(),
    ]


@pytest.mark.anyio
async def test_list_messages_validates_persisted_peer_session_id() -> None:
    """Malformed persisted peer session_id values are cleared to None; valid UUIDs pass."""
    service, workspace_id = _build_service()
    agent_session = _make_session(workspace_id)
    valid_peer_id = str(uuid.uuid4())
    entries = [
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.PEER_MESSAGE.value,
            author_id=None,
            origin=None,
            content={
                "from_peer": "analyst",
                "session_id": "not-a-uuid",
                "text": "Bad session id",
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.PEER_NOTICE.value,
            author_id=None,
            origin=None,
            content={
                "peer": "analyst",
                "session_id": "../evil",
                "status": "completed",
            },
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            kind=MessageKind.PEER_NOTICE.value,
            author_id=None,
            origin=None,
            content={
                "peer": "reviewer",
                "session_id": valid_peer_id,
                "status": "completed",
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

    assert len(messages) == 3
    assert messages[0].peer_message is not None
    assert messages[0].peer_message.session_id is None
    assert messages[1].peer_notice is not None
    assert messages[1].peer_notice.session_id is None
    assert messages[2].peer_notice is not None
    assert messages[2].peer_notice.session_id == valid_peer_id
