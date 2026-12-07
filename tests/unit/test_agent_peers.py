"""Agent peer groups: membership, loop budgets, delivery, and gateway tools."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.backends.types import SessionTurnActiveError
from tracecat.agent.executor.activity import AgentExecutorInput, SandboxedAgentExecutor
from tracecat.agent.mcp import internal_tools, plugin_tools
from tracecat.agent.mcp.internal_tools import (
    PEER_INTERNAL_TOOL_NAMES,
    PEER_LIST_PEERS_TOOL,
    PEER_SEND_MESSAGE_TOOL,
    InternalToolError,
)
from tracecat.agent.mcp.plugin_tools import session_plugin_grant
from tracecat.agent.peers.constants import PEER_BUDGET_WINDOW
from tracecat.agent.peers.roster import AgentPeerRosterService
from tracecat.agent.peers.schemas import AgentPeerGroupCreate
from tracecat.agent.peers.service import AgentPeerGroupService
from tracecat.agent.peers.types import (
    PeerAccessError,
    PeerBudget,
    PeerBudgetExceededError,
    PeerBusyError,
    PeerDelivery,
    PeerInfo,
    PeerTicket,
)
from tracecat.agent.session import service as session_service_module
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.results import RunStarted
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity, TurnLifecycle
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.agent.types import AgentConfig
from tracecat.auth.types import Role
from tracecat.db.models import AgentPeerMessage, AgentSession, User, Workspace
from tracecat.db.tenant_rls import POST_RLS_WORKSPACE_SCOPED_TABLES
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import PageParams

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
async def role(session: AsyncSession, svc_role: Role) -> Role:
    """``svc_role`` backed by a real user, so it may create groups."""
    assert svc_role.user_id is not None
    session.add(
        User(
            id=svc_role.user_id,
            email=f"peers-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="unused",
            is_active=True,
            is_verified=True,
        )
    )
    await session.commit()
    return svc_role


async def _add_session(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    title: str = "Agent",
    entity_type: AgentSessionEntity = AgentSessionEntity.WORKFLOW,
    spawned_by: uuid.UUID | None = None,
) -> AgentSession:
    agent_session = AgentSession(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        title=title,
        entity_type=entity_type.value,
        entity_id=uuid.uuid4(),
        spawned_by_session_id=spawned_by,
    )
    session.add(agent_session)
    await session.commit()
    return agent_session


async def _group(
    session: AsyncSession,
    role: Role,
    *,
    name: str = "team",
    max_hops: int = 6,
    max_turns: int = 30,
) -> uuid.UUID:
    group = await AgentPeerGroupService(session, role).create_group(
        AgentPeerGroupCreate(name=name, max_hops=max_hops, max_turns=max_turns)
    )
    return group.id


async def _grouped_sessions(
    session: AsyncSession, role: Role, count: int, **group_kwargs: Any
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    assert role.workspace_id is not None
    group_id = await _group(session, role, **group_kwargs)
    groups = AgentPeerGroupService(session, role)
    members = []
    for index in range(count):
        agent_session = await _add_session(
            session, role.workspace_id, title=f"Agent {index}"
        )
        await groups.add_member(group_id, agent_session.id)
        members.append(agent_session.id)
    return group_id, members


def test_peer_tables_have_workspace_rls() -> None:
    for table in ("agent_peer_group", "agent_peer_group_member", "agent_peer_message"):
        assert table in POST_RLS_WORKSPACE_SCOPED_TABLES


# --- Groups and membership -------------------------------------------------


@pytest.mark.anyio
async def test_group_lists_members_and_rejects_duplicate_names(
    session: AsyncSession, role: Role
) -> None:
    group_id, members = await _grouped_sessions(session, role, 2)
    groups = AgentPeerGroupService(session, role)

    listed = await groups.list_groups(PageParams())
    assert [group.id for group in listed.items] == [group_id]
    page = await groups.list_members(group_id, PageParams())
    # One test transaction gives every row the same created_at, so the order
    # falls back to session ID; compare membership, not order.
    assert {member.session_id for member in page.items} == set(members)
    assert {member.title for member in page.items} == {"Agent 0", "Agent 1"}

    with pytest.raises(TracecatConflictError):
        await _group(session, role)


@pytest.mark.anyio
async def test_another_workspace_cannot_see_or_join_a_group(
    session: AsyncSession, role: Role, svc_workspace: Workspace
) -> None:
    group_id, _ = await _grouped_sessions(session, role, 1)
    other = Workspace(name="other", organization_id=svc_workspace.organization_id)
    session.add(other)
    await session.commit()
    other_role = role.model_copy(update={"workspace_id": other.id})
    other_session = await _add_session(session, other.id)
    groups = AgentPeerGroupService(session, other_role)

    assert (await groups.list_groups(PageParams())).items == []
    with pytest.raises(TracecatNotFoundError):
        await groups.get_group(group_id)
    with pytest.raises(TracecatNotFoundError):
        await groups.list_members(group_id, PageParams())
    with pytest.raises(TracecatNotFoundError):
        await groups.add_member(group_id, other_session.id)
    # A session from another workspace cannot join this workspace's group.
    with pytest.raises(TracecatNotFoundError):
        await AgentPeerGroupService(session, role).add_member(
            group_id, other_session.id
        )


@pytest.mark.anyio
async def test_membership_rules(session: AsyncSession, role: Role) -> None:
    assert role.workspace_id is not None
    group_id, (member,) = await _grouped_sessions(session, role, 1)
    other_group = await _group(session, role, name="other")
    groups = AgentPeerGroupService(session, role)

    # Adding a session to its own group again keeps the membership.
    again = await groups.add_member(group_id, member)
    assert again.group_id == group_id
    with pytest.raises(TracecatConflictError):
        await groups.add_member(other_group, member)

    child = await _add_session(session, role.workspace_id, spawned_by=member)
    with pytest.raises(TracecatValidationError):
        await groups.add_member(group_id, child.id)

    # An ownerless workspace chat belongs to no one the role can act as.
    private = await _add_session(
        session, role.workspace_id, entity_type=AgentSessionEntity.WORKSPACE_CHAT
    )
    with pytest.raises(TracecatAuthorizationError):
        await groups.add_member(group_id, private.id)

    await groups.remove_member(group_id, member)
    assert (await groups.list_members(group_id, PageParams())).items == []
    with pytest.raises(TracecatNotFoundError):
        await groups.remove_member(group_id, member)


# --- Roster and budgets ------------------------------------------------------


@pytest.mark.anyio
async def test_a_non_member_cannot_list_or_message(
    session: AsyncSession, role: Role
) -> None:
    assert role.workspace_id is not None
    _, (a, b) = await _grouped_sessions(session, role, 2)
    outsider = (await _add_session(session, role.workspace_id)).id
    roster = AgentPeerRosterService(session, role)

    assert await roster.list_peers(a) == [PeerInfo(session_id=b, title="Agent 1")]
    with pytest.raises(PeerAccessError):
        await roster.list_peers(outsider)
    with pytest.raises(PeerAccessError):
        await roster.admit(from_session_id=outsider, to_session_id=a)
    with pytest.raises(PeerAccessError):
        await roster.admit(from_session_id=a, to_session_id=outsider)
    with pytest.raises(TracecatValidationError):
        await roster.admit(from_session_id=a, to_session_id=a)


@pytest.mark.anyio
async def test_the_hop_budget_stops_a_chain_at_its_limit(
    session: AsyncSession, role: Role
) -> None:
    _, (a, b) = await _grouped_sessions(session, role, 2, max_hops=2)
    roster = AgentPeerRosterService(session, role)

    first = await roster.admit(from_session_id=a, to_session_id=b)
    reply = await roster.admit(from_session_id=b, to_session_id=a)
    assert (first.hop_count, reply.hop_count) == (1, 2)
    with pytest.raises(PeerBudgetExceededError) as exc:
        await roster.admit(from_session_id=a, to_session_id=b)
    assert exc.value.budget is PeerBudget.HOPS

    # Hops received before the budget window no longer count.
    stale = datetime.now(UTC) - PEER_BUDGET_WINDOW - timedelta(minutes=1)
    for message in (await session.scalars(select(AgentPeerMessage))).all():
        message.created_at = stale
    await session.commit()
    assert (await roster.admit(from_session_id=a, to_session_id=b)).hop_count == 1


@pytest.mark.anyio
async def test_the_turn_budget_stops_delivery_at_its_limit(
    session: AsyncSession, role: Role
) -> None:
    _, (a, b) = await _grouped_sessions(session, role, 2, max_turns=2)
    roster = AgentPeerRosterService(session, role)

    await roster.admit(from_session_id=a, to_session_id=b)
    ticket = await roster.admit(from_session_id=a, to_session_id=b)
    with pytest.raises(PeerBudgetExceededError) as exc:
        await roster.admit(from_session_id=a, to_session_id=b)
    assert exc.value.budget is PeerBudget.TURNS

    # A withdrawn delivery gives its turn back.
    await roster.withdraw(ticket.message_id)
    await roster.admit(from_session_id=a, to_session_id=b)


# --- Delivery ------------------------------------------------------------------


class _Backend:
    def __init__(self, *, steering: bool = True, enqueuing: bool = True) -> None:
        self.steering = steering
        self.enqueuing = enqueuing
        self.steer = AsyncMock(return_value=True)
        self.enqueue = AsyncMock(return_value=True)
        self.turn_start_state = AsyncMock(return_value="missing")


class _Delivery:
    """An AgentSessionService whose DB and Temporal edges are stubbed."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, backend: _Backend, *, busy: bool
    ) -> None:
        workspace_id = uuid.uuid4()
        role = Role(
            type="service",
            service_id="tracecat-mcp",
            workspace_id=workspace_id,
            organization_id=uuid.uuid4(),
            scopes=frozenset({"agent:execute"}),
        )
        db = SimpleNamespace(rollback=AsyncMock(), commit=AsyncMock())
        self.service = AgentSessionService(cast(Any, db), role)
        self.sender = uuid.uuid4()
        self.recipient = uuid.uuid4()
        self.ticket = PeerTicket(
            message_id=uuid.uuid4(), group_id=uuid.uuid4(), hop_count=3
        )
        self.running_run = uuid.uuid4()
        self.message_run = uuid.uuid4()
        self.backend = backend

        self.roster = Mock(
            admit=AsyncMock(return_value=self.ticket), withdraw=AsyncMock()
        )
        monkeypatch.setattr(
            session_service_module,
            "AgentPeerRosterService",
            Mock(return_value=self.roster),
        )
        monkeypatch.setattr(session_service_module, "_PEER_SETTLE_BACKOFF_SECONDS", 0)

        service = cast(Any, self.service)
        service.get_session = AsyncMock(return_value=SimpleNamespace(title="Sender"))
        self.start = AsyncMock(
            side_effect=SessionTurnActiveError(self.running_run)
            if busy
            else [RunStarted(run_id=self.message_run)]
        )
        service.start_message = self.start
        recipient_row = SimpleNamespace(curr_run_id=self.running_run)
        admission = Mock(raise_if_refused=Mock())
        service._load_message_session = AsyncMock(
            return_value=(recipient_row, backend, admission)
        )
        service._message_run = AsyncMock(return_value=self.message_run)
        service._reload_current_run = AsyncMock()
        service.get_turn_lifecycle = AsyncMock(
            return_value=(TurnLifecycle.RUNNING, self.running_run)
        )

    async def deliver(self, *, interrupt: bool = False):
        return await self.service.deliver_peer_message(
            from_session_id=self.sender,
            to_session_id=self.recipient,
            text="hello",
            interrupt=interrupt,
        )


@pytest.mark.anyio
async def test_an_idle_peer_starts_a_turn_with_the_attributed_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = _Delivery(monkeypatch, _Backend(), busy=False)

    result = await delivery.deliver()

    assert (result.delivery, result.run_id) == (
        PeerDelivery.STARTED,
        delivery.message_run,
    )
    assert result.hop_count == 3
    call = delivery.start.await_args
    assert call is not None
    assert call.args == (delivery.recipient,)
    assert call.kwargs["request_id"] == str(delivery.ticket.message_id)
    assert call.kwargs["origin"] is UserMessageOrigin.TRACECAT
    assert call.kwargs["from_session_id"] == delivery.sender
    assert call.kwargs["hop_count"] == 3
    assert str(delivery.sender) in call.kwargs["text"]
    assert call.kwargs["text"].endswith("hello")
    delivery.roster.withdraw.assert_not_awaited()


@pytest.mark.anyio
async def test_a_busy_peer_gets_the_message_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _Backend()
    delivery = _Delivery(monkeypatch, backend, busy=True)

    result = await delivery.deliver()

    assert (result.delivery, result.run_id) == (
        PeerDelivery.QUEUED,
        delivery.message_run,
    )
    backend.steer.assert_not_awaited()
    args = backend.enqueue.await_args
    assert args is not None
    assert args.args[:2] == (delivery.running_run, delivery.message_run)
    assert args.kwargs == {
        "author_id": None,
        "origin": UserMessageOrigin.TRACECAT,
        "from_session_id": delivery.sender,
        "hop_count": 3,
    }


@pytest.mark.anyio
async def test_a_busy_peer_is_steered_when_the_sender_interrupts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _Backend()
    delivery = _Delivery(monkeypatch, backend, busy=True)

    result = await delivery.deliver(interrupt=True)

    assert (result.delivery, result.run_id) == (
        PeerDelivery.STEERED,
        delivery.running_run,
    )
    backend.enqueue.assert_not_awaited()
    args = backend.steer.await_args
    assert args is not None
    assert args.args[:2] == (delivery.running_run, delivery.message_run)
    assert args.kwargs["from_session_id"] == delivery.sender
    assert args.kwargs["hop_count"] == 3


@pytest.mark.anyio
async def test_a_refused_queue_starts_a_new_turn_instead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _Backend()
    backend.enqueue.return_value = False
    delivery = _Delivery(monkeypatch, backend, busy=True)
    # The settling turn releases the session before the retry.
    delivery.start.side_effect = [
        SessionTurnActiveError(delivery.running_run),
        RunStarted(run_id=delivery.message_run),
    ]

    result = await delivery.deliver()

    assert result.delivery is PeerDelivery.STARTED
    assert delivery.start.await_count == 2
    backend.enqueue.assert_awaited_once()


@pytest.mark.anyio
async def test_a_refused_delivery_gives_its_budget_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = _Delivery(
        monkeypatch, _Backend(steering=False, enqueuing=False), busy=True
    )

    with pytest.raises(PeerBusyError):
        await delivery.deliver()

    delivery.roster.withdraw.assert_awaited_once_with(delivery.ticket.message_id)


# --- Gateway tools -----------------------------------------------------------------


def _role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-agent-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
    )


def _claims() -> MCPTokenClaims:
    return MCPTokenClaims(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        allowed_actions=[],
        allowed_internal_tools=list(PEER_INTERNAL_TOOL_NAMES),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("group_id", [None, uuid.uuid4()])
async def test_peer_tools_are_granted_only_to_sessions_in_a_group(
    monkeypatch: pytest.MonkeyPatch, group_id: uuid.UUID | None
) -> None:
    plugin_tools._loaded_plugins.cache_clear()
    monkeypatch.setattr(plugin_tools, "entry_points", lambda group: [])
    monkeypatch.setattr(
        AgentPeerRosterService, "group_of", AsyncMock(return_value=group_id)
    )
    try:
        grant = await session_plugin_grant(_role(), uuid.uuid4())
    finally:
        plugin_tools._loaded_plugins.cache_clear()

    expected = [] if group_id is None else sorted(PEER_INTERNAL_TOOL_NAMES)
    assert [tool.name for tool in grant.tools] == expected
    assert all(not tool.requires_approval for tool in grant.tools)


def test_peer_tools_are_root_only_in_the_sandboxed_runtime() -> None:
    role = _role()
    assert role.workspace_id is not None
    definitions = internal_tools.get_peer_internal_tool_definitions()
    executor = SandboxedAgentExecutor(
        input=AgentExecutorInput(
            session_id=uuid.uuid4(),
            workspace_id=role.workspace_id,
            user_prompt="hi",
            config=AgentConfig(model_name="m", model_provider="p"),
            role=role,
            mcp_auth_token="mcp",
            llm_gateway_auth_token="llm",
            allowed_actions=dict(definitions),
        )
    )
    payload = executor._build_runtime_init_payload()
    assert payload.root_only_actions == sorted(PEER_INTERNAL_TOOL_NAMES)


@pytest.mark.anyio
async def test_list_peers_tool_refuses_a_session_outside_a_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        AgentPeerRosterService,
        "list_peers",
        AsyncMock(side_effect=PeerAccessError("This session is not in a peer group")),
    )
    handler = internal_tools.INTERNAL_TOOL_HANDLERS[PEER_LIST_PEERS_TOOL]
    with pytest.raises(InternalToolError, match="not in a peer group"):
        await handler({}, _claims())


@pytest.mark.anyio
async def test_send_message_tool_delivers_as_the_gateway_not_a_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = _claims()
    to_session = uuid.uuid4()
    deliver = AsyncMock(
        return_value=SimpleNamespace(
            delivery=PeerDelivery.QUEUED, message_id=uuid.uuid4(), hop_count=2
        )
    )
    monkeypatch.setattr(AgentSessionService, "deliver_peer_message", deliver)
    handler = internal_tools.INTERNAL_TOOL_HANDLERS[PEER_SEND_MESSAGE_TOOL]

    result = await handler(
        {"session_id": str(to_session), "message": "status?", "interrupt": True},
        claims,
    )

    assert result["status"] == "queued"
    assert deliver.await_args is not None
    assert deliver.await_args.kwargs == {
        "from_session_id": claims.session_id,
        "to_session_id": to_session,
        "text": "status?",
        "interrupt": True,
    }
    with pytest.raises(InternalToolError, match="Invalid arguments"):
        await handler({"session_id": str(to_session), "message": ""}, claims)


@pytest.mark.anyio
async def test_send_message_tool_reports_a_spent_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        AgentSessionService,
        "deliver_peer_message",
        AsyncMock(
            side_effect=PeerBudgetExceededError("hop limit", budget=PeerBudget.HOPS)
        ),
    )
    handler = internal_tools.INTERNAL_TOOL_HANDLERS[PEER_SEND_MESSAGE_TOOL]
    with pytest.raises(InternalToolError, match="hop limit"):
        await handler({"session_id": str(uuid.uuid4()), "message": "hi"}, _claims())
