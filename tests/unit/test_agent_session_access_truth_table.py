"""Who may act on, and decide approvals in, an agent session.

A user may act on a private session they own; with ``agent:execute`` they may
also act on a shared session or one they sent a message in. A shared session
names who started it but has no owner. Deciding approvals
is acting plus ``agent:execute``.

Pinned through the surfaces that decide access, not the predicates behind them.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.session import router as session_router
from tracecat.agent.session.schemas import (
    AgentSessionPendingRead,
    AgentSessionRead,
)
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity, is_shared_at_creation
from tracecat.auth.types import Role
from tracecat.chat.enums import MessageKind
from tracecat.db.models import AgentSession, AgentSessionHistory, User

pytestmark = pytest.mark.anyio

# creator, shared, participated, agent:execute -> act, decide.
# creator: "none" = no user creator, "me" = the actor, "other" = a teammate.
# The entity type never decides access; only `is_shared` shares a session.
TRUTH_TABLE: list[tuple[str, bool, bool, bool, bool, bool]] = [
    # Owner of a private session: always acts; decides only with agent:execute.
    *[("me", False, p, x, True, x) for p in (False, True) for x in (False, True)],
    # A shared session is everyone's who may run agents, its creator included.
    *[
        (c, True, p, x, x, x)
        for c in ("none", "me", "other")
        for p in (False, True)
        for x in (False, True)
    ],
    # Someone else's private session, or one whose creator was deleted: only
    # participation with agent:execute opens it.
    *[
        (c, False, p, x, p and x, p and x)
        for c in ("none", "other")
        for p in (False, True)
        for x in (False, True)
    ],
]
assert len(TRUTH_TABLE) == 24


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


@pytest.mark.parametrize(
    ("creator", "shared", "participated", "execute", "act", "decide"),
    TRUTH_TABLE,
    ids=lambda v: str(v),
)
async def test_session_access_truth_table(
    session: AsyncSession,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
    creator: str,
    shared: bool,
    participated: bool,
    execute: bool,
    act: bool,
    decide: bool,
) -> None:
    actor, teammate = _user("actor"), _user("teammate")
    session.add_all([actor, teammate])
    await session.flush()
    created_by = {"none": None, "me": actor.id, "other": teammate.id}[creator]
    agent_session = AgentSession(
        id=uuid.uuid4(),
        title="Access",
        workspace_id=svc_role.workspace_id,
        entity_type=AgentSessionEntity.EXTERNAL_CHANNEL.value,
        entity_id=uuid.uuid4(),
        created_by=created_by,
        is_shared=shared,
        backend_id="oss",
    )
    session.add(agent_session)
    await session.flush()
    if participated:
        session.add(
            AgentSessionHistory(
                session_id=agent_session.id,
                workspace_id=svc_role.workspace_id,
                kind=MessageKind.CHAT_MESSAGE.value,
                author_id=actor.id,
                content={"type": "user", "message": {"role": "user", "content": "x"}},
            )
        )
    await session.commit()

    scopes = {"agent:read", "agent:execute"} if execute else {"agent:read"}
    role = svc_role.model_copy(
        update={"type": "user", "user_id": actor.id, "scopes": frozenset(scopes)}
    )

    # Enforced, one session: the pending list refuses actors who may not act.
    async def list_pending(self: Any, session_id: uuid.UUID) -> AgentSessionPendingRead:
        return AgentSessionPendingRead(session_id=session_id, items=[])

    monkeypatch.setattr(AgentSessionService, "list_pending", list_pending)
    try:
        await session_router.list_pending_messages(
            session_id=agent_session.id, role=role, session=session
        )
        enforced_act = True
    except HTTPException as exc:
        assert exc.status_code == 403
        enforced_act = False
    assert enforced_act is act

    # Viewed, one session.
    read = await session_router.get_session(
        session_id=agent_session.id, role=role, session=session
    )
    assert isinstance(read, AgentSessionRead)
    assert (read.is_readonly, read.can_decide_approvals) == (not act, decide)

    # Viewed, a listed page.
    listed = await AgentSessionService(session, role).list_sessions(limit=100)
    row = next(item for item in listed if item.id == agent_session.id)
    assert isinstance(row, AgentSessionRead)
    assert (row.is_readonly, row.can_decide_approvals) == (not act, decide)


async def test_deleting_a_user_keeps_their_sessions_and_their_privacy(
    session: AsyncSession, svc_role: Role
) -> None:
    creator, teammate = _user("creator"), _user("teammate")
    session.add_all([creator, teammate])
    await session.flush()
    private, shared = (
        AgentSession(
            id=uuid.uuid4(),
            title="Kept",
            workspace_id=svc_role.workspace_id,
            entity_type=AgentSessionEntity.EXTERNAL_CHANNEL.value,
            entity_id=uuid.uuid4(),
            created_by=creator.id,
            is_shared=is_shared,
            backend_id="oss",
        )
        for is_shared in (False, True)
    )
    session.add_all([private, shared])
    await session.commit()

    await session.delete(creator)
    await session.commit()
    await session.refresh(private)
    await session.refresh(shared)

    assert (private.created_by, private.is_shared) == (None, False)
    assert (shared.created_by, shared.is_shared) == (None, True)


@pytest.mark.parametrize(
    ("with_user", "entity", "fork", "shared"),
    [
        # A service's sessions and forks are shared,
        (False, AgentSessionEntity.WORKSPACE_CHAT, False, True),
        (False, AgentSessionEntity.WORKFLOW, True, True),
        # a user's own session or fork is theirs,
        (True, AgentSessionEntity.WORKSPACE_CHAT, False, False),
        (True, AgentSessionEntity.WORKFLOW, True, False),
        # and a workflow's session is shared whoever creates it.
        (True, AgentSessionEntity.WORKFLOW, False, True),
    ],
)
def test_shared_at_creation(
    with_user: bool, entity: AgentSessionEntity, fork: bool, shared: bool
) -> None:
    role = Role(
        type="user" if with_user else "service",
        service_id="tracecat-api",
        user_id=uuid.uuid4() if with_user else None,
        workspace_id=uuid.uuid4(),
    )
    assert is_shared_at_creation(role, entity, fork=fork) is shared
