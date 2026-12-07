"""A queued message's turn acts as the person it runs as, resolved when it starts."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.session import service as session_service
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.types import AgentConfig
from tracecat.auth.types import Role
from tracecat.db.models import AgentSession, User
from tracecat.exceptions import TracecatAuthorizationError
from tracecat.identifiers import OrganizationID, UserID, WorkspaceID
from tracecat.tiers import defaults as tier_defaults

pytestmark = pytest.mark.anyio


def _user(name: str) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{name}-{uuid.uuid4()}@example.com",
        first_name=name,
        hashed_password="unused",
        is_active=True,
        is_verified=True,
        is_superuser=False,
        last_login_at=None,
    )


class LiveScopes:
    """Each user's scopes as the database holds them now."""

    def __init__(self) -> None:
        self.by_user: dict[UserID, frozenset[str]] = {}

    async def __call__(
        self,
        session: AsyncSession,
        user_id: UserID,
        organization_id: OrganizationID,
        workspace_id: WorkspaceID | None,
    ) -> frozenset[str]:
        return self.by_user.get(user_id, frozenset())


@pytest.fixture
def live_scopes(monkeypatch: pytest.MonkeyPatch) -> LiveScopes:
    scopes = LiveScopes()
    monkeypatch.setattr(session_service, "query_effective_scopes", scopes)

    @asynccontextmanager
    async def build_agent_config(
        self: AgentSessionService, agent_session: AgentSession
    ) -> AsyncIterator[AgentConfig]:
        # The config is built for this service's role: record whose it is.
        yield AgentConfig(
            instructions=f"built for {self.role.user_id}",
            model_name="m",
            model_provider="p",
        )

    async def no_mentions(role: Role, agent_session: AgentSession) -> None:
        return None

    monkeypatch.setattr(AgentSessionService, "_build_agent_config", build_agent_config)
    monkeypatch.setattr(session_service, "artifact_mention_prompt", no_mentions)
    return scopes


async def _session(
    session: AsyncSession,
    role: Role,
    entity: AgentSessionEntity,
    created_by: uuid.UUID | None,
    spawned_by: uuid.UUID | None = None,
    backend_id: str = "oss",
    is_shared: bool = False,
) -> AgentSession:
    agent_session = AgentSession(
        id=uuid.uuid4(),
        title="Peer",
        workspace_id=role.workspace_id,
        entity_type=entity.value,
        entity_id=uuid.uuid4(),
        created_by=created_by,
        is_shared=is_shared,
        backend_id=backend_id,
        spawned_by_session_id=spawned_by,
    )
    session.add(agent_session)
    await session.commit()
    return agent_session


async def test_a_demoted_senders_queued_message_runs_with_their_new_role(
    session: AsyncSession, svc_role: Role, live_scopes: LiveScopes
) -> None:
    sender = _user("sender")
    session.add(sender)
    await session.flush()
    agent_session = await _session(
        session, svc_role, AgentSessionEntity.AGENT_PRESET, sender.id
    )
    # Queued while an admin; demoted before the running turn settled.
    live_scopes.by_user[sender.id] = frozenset({"agent:read", "agent:execute"})
    service = AgentSessionService(session, role=svc_role)
    run_id, peer_id = uuid.uuid4(), uuid.uuid4()

    async with service.queued_turn_context(
        agent_session.id,
        run_as_user_id=sender.id,
        run_id=run_id,
        prompt="hello",
        origin=UserMessageOrigin.TRACECAT,
        author_id=None,
        from_session_id=peer_id,
        hop_count=2,
    ) as context:
        assert context.role.type == "user"
        assert context.role.user_id == sender.id
        assert context.role.scopes is not None
        assert "agent:execute" in context.role.scopes
        assert "workflow:create" not in context.role.scopes
        assert context.config.instructions == f"built for {sender.id}"
        assert (context.run_id, context.stream_id) == (run_id, run_id)
        assert (context.prompt, context.origin, context.author_id) == (
            "hello",
            UserMessageOrigin.TRACECAT,
            None,
        )
        assert (context.from_session_id, context.hop_count) == (peer_id, 2)


async def test_a_sender_who_can_no_longer_run_agents_is_refused(
    session: AsyncSession, svc_role: Role, live_scopes: LiveScopes
) -> None:
    sender = _user("sender")
    session.add(sender)
    await session.flush()
    agent_session = await _session(
        session, svc_role, AgentSessionEntity.AGENT_PRESET, sender.id
    )
    live_scopes.by_user[sender.id] = frozenset({"agent:read"})
    service = AgentSessionService(session, role=svc_role)

    with pytest.raises(TracecatAuthorizationError):
        async with service.queued_turn_context(
            agent_session.id,
            run_as_user_id=sender.id,
            run_id=uuid.uuid4(),
            prompt="hello",
            origin=UserMessageOrigin.TRACECAT,
            author_id=None,
            from_session_id=uuid.uuid4(),
            hop_count=1,
        ):
            pytest.fail("A refused sender's turn must not be built")


@pytest.mark.parametrize(
    "entity",
    [AgentSessionEntity.WORKFLOW, AgentSessionEntity.EXTERNAL_CHANNEL],
    ids=["workflow", "channel"],
)
async def test_a_queued_message_to_a_shared_peer_runs_as_its_sender(
    session: AsyncSession,
    svc_role: Role,
    live_scopes: LiveScopes,
    entity: AgentSessionEntity,
) -> None:
    sender = _user("sender")
    session.add(sender)
    await session.flush()
    # Not the sender's session: a workflow's, or a channel a service started.
    agent_session = await _session(session, svc_role, entity, None, is_shared=True)
    live_scopes.by_user[sender.id] = frozenset({"agent:read", "agent:execute"})
    service = AgentSessionService(session, role=svc_role)

    async with service.queued_turn_context(
        agent_session.id,
        run_as_user_id=sender.id,
        run_id=uuid.uuid4(),
        prompt="hello",
        origin=UserMessageOrigin.TRACECAT,
        author_id=None,
        from_session_id=uuid.uuid4(),
        hop_count=1,
    ) as context:
        assert context.role.user_id == sender.id
        assert context.config.instructions == f"built for {sender.id}"


async def test_a_sender_who_may_not_act_on_the_session_is_refused(
    session: AsyncSession, svc_role: Role, live_scopes: LiveScopes
) -> None:
    sender, owner = _user("sender"), _user("owner")
    session.add_all([sender, owner])
    await session.flush()
    # A teammate's channel session the sender never wrote in.
    agent_session = await _session(
        session, svc_role, AgentSessionEntity.EXTERNAL_CHANNEL, owner.id
    )
    live_scopes.by_user[sender.id] = frozenset({"agent:read", "agent:execute"})
    service = AgentSessionService(session, role=svc_role)

    with pytest.raises(TracecatAuthorizationError):
        async with service.queued_turn_context(
            agent_session.id,
            run_as_user_id=sender.id,
            run_id=uuid.uuid4(),
            prompt="hello",
            origin=UserMessageOrigin.TRACECAT,
            author_id=None,
            from_session_id=uuid.uuid4(),
            hop_count=1,
        ):
            pytest.fail("A refused sender's turn must not be built")


async def _refused(
    service: AgentSessionService, session_id: uuid.UUID, user_id: UserID
) -> None:
    with pytest.raises(TracecatAuthorizationError):
        async with service.queued_turn_context(
            session_id,
            run_as_user_id=user_id,
            run_id=uuid.uuid4(),
            prompt="hello",
            origin=UserMessageOrigin.TRACECAT,
            author_id=None,
            from_session_id=uuid.uuid4(),
            hop_count=1,
        ):
            pytest.fail("A refused turn must not be built")


async def test_an_inactive_sender_is_refused(
    session: AsyncSession, svc_role: Role, live_scopes: LiveScopes
) -> None:
    sender = _user("sender")
    sender.is_active = False
    session.add(sender)
    await session.flush()
    agent_session = await _session(
        session, svc_role, AgentSessionEntity.AGENT_PRESET, sender.id
    )
    live_scopes.by_user[sender.id] = frozenset({"agent:read", "agent:execute"})

    await _refused(
        AgentSessionService(session, role=svc_role), agent_session.id, sender.id
    )


async def test_a_queued_turn_never_starts_in_a_subagent_session(
    session: AsyncSession, svc_role: Role, live_scopes: LiveScopes
) -> None:
    sender = _user("sender")
    session.add(sender)
    await session.flush()
    parent = await _session(
        session, svc_role, AgentSessionEntity.AGENT_PRESET, sender.id
    )
    child = await _session(
        session, svc_role, AgentSessionEntity.AGENT_PRESET, sender.id, parent.id
    )
    live_scopes.by_user[sender.id] = frozenset({"agent:read", "agent:execute"})

    await _refused(AgentSessionService(session, role=svc_role), child.id, sender.id)


@pytest.mark.parametrize("entitled", [True, False], ids=["entitled", "lost"])
async def test_a_backend_the_organization_lost_refuses_the_queued_turn(
    session: AsyncSession,
    svc_role: Role,
    live_scopes: LiveScopes,
    monkeypatch: pytest.MonkeyPatch,
    entitled: bool,
) -> None:
    sender = _user("sender")
    session.add(sender)
    await session.flush()
    # Not the built-in backend: its turns need the agent runtime entitlement.
    agent_session = await _session(
        session,
        svc_role,
        AgentSessionEntity.AGENT_PRESET,
        sender.id,
        backend_id="external",
    )
    live_scopes.by_user[sender.id] = frozenset({"agent:read", "agent:execute"})
    monkeypatch.setattr(
        tier_defaults,
        "DEFAULT_ENTITLEMENTS",
        tier_defaults.DEFAULT_ENTITLEMENTS.model_copy(
            update={"agent_runtime_preview": entitled}
        ),
    )
    service = AgentSessionService(session, role=svc_role)

    if not entitled:
        await _refused(service, agent_session.id, sender.id)
        return
    async with service.queued_turn_context(
        agent_session.id,
        run_as_user_id=sender.id,
        run_id=uuid.uuid4(),
        prompt="hello",
        origin=UserMessageOrigin.TRACECAT,
        author_id=None,
        from_session_id=uuid.uuid4(),
        hop_count=1,
    ) as context:
        assert context.role.user_id == sender.id


async def test_a_queued_turn_has_no_author_but_the_person_it_runs_as(
    session: AsyncSession, svc_role: Role, live_scopes: LiveScopes
) -> None:
    """Authorship grants participation: a queued turn can't credit someone else."""
    sender, other = _user("sender"), _user("other")
    session.add_all([sender, other])
    await session.flush()
    agent_session = await _session(
        session, svc_role, AgentSessionEntity.AGENT_PRESET, sender.id
    )
    live_scopes.by_user[sender.id] = frozenset({"agent:read", "agent:execute"})
    service = AgentSessionService(session, role=svc_role)

    with pytest.raises(TracecatAuthorizationError):
        async with service.queued_turn_context(
            agent_session.id,
            run_as_user_id=sender.id,
            run_id=uuid.uuid4(),
            prompt="hello",
            origin=UserMessageOrigin.TRACECAT,
            author_id=other.id,
            from_session_id=None,
            hop_count=None,
        ):
            pytest.fail("A turn credited to someone else must not be built")
    # Their own message, queued: credited to them.
    async with service.queued_turn_context(
        agent_session.id,
        run_as_user_id=sender.id,
        run_id=uuid.uuid4(),
        prompt="hello",
        origin=UserMessageOrigin.TRACECAT,
        author_id=sender.id,
        from_session_id=None,
        hop_count=None,
    ) as context:
        assert context.author_id == sender.id


@pytest.mark.parametrize("can_edit", [True, False], ids=["editor", "demoted"])
async def test_a_builder_turn_needs_its_person_to_still_edit_agents(
    session: AsyncSession,
    svc_role: Role,
    live_scopes: LiveScopes,
    can_edit: bool,
) -> None:
    """A preset builder edits its preset, so its queued turn needs agent:update too."""
    sender = _user("sender")
    session.add(sender)
    await session.flush()
    agent_session = await _session(
        session, svc_role, AgentSessionEntity.AGENT_PRESET_BUILDER, sender.id
    )
    scopes = {"agent:read", "agent:execute"} | ({"agent:update"} if can_edit else set())
    live_scopes.by_user[sender.id] = frozenset(scopes)
    service = AgentSessionService(session, role=svc_role)

    if not can_edit:
        await _refused(service, agent_session.id, sender.id)
        return
    async with service.queued_turn_context(
        agent_session.id,
        run_as_user_id=sender.id,
        run_id=uuid.uuid4(),
        prompt="hello",
        origin=UserMessageOrigin.TRACECAT,
        author_id=None,
        from_session_id=uuid.uuid4(),
        hop_count=1,
    ) as context:
        assert context.role.user_id == sender.id
