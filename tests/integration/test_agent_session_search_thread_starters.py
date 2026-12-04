"""Integration coverage for a channel thread's starter shown as Created by.

Runs without the channel-bot plugin or preview entitlement, so it also proves
Created by does not depend on them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.channels.enums import ChannelBotProvider
from tracecat.agent.channels.messages import ChannelMessage, ChannelMessageSender
from tracecat.agent.common.stream_types import HarnessType
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.search import AgentSessionSearchService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.authz.membership import ensure_member
from tracecat.db.models import (
    AgentChannelUser,
    AgentSession,
    AgentSessionHistory,
    Organization,
    User,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.usefixtures("db"),
]

BASE_TIME = datetime(2026, 1, 1, tzinfo=UTC)
TEAM = "T1"


async def _user(session: AsyncSession) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"user-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="unused",
        is_active=True,
        is_verified=True,
        is_superuser=False,
        last_login_at=None,
    )
    session.add(user)
    await session.flush()
    return user


def _channel_session(workspace_id: uuid.UUID, title: str) -> AgentSession:
    return AgentSession(
        workspace_id=workspace_id,
        title=title,
        entity_type=AgentSessionEntity.EXTERNAL_CHANNEL.value,
        entity_id=uuid.uuid4(),
        harness_type=HarnessType.CLAUDE_CODE,
        created_at=BASE_TIME,
        updated_at=BASE_TIME,
    )


async def _link(
    session: AsyncSession,
    organization_id: uuid.UUID,
    slack_user_id: str,
    user: User,
) -> None:
    session.add(
        AgentChannelUser(
            organization_id=organization_id,
            provider="slack",
            provider_tenant_id=TEAM,
            provider_user_id=slack_user_id,
            user_id=user.id,
        )
    )
    await session.flush()


def _prompt(
    workspace_id: uuid.UUID,
    session_id: uuid.UUID,
    slack_user_id: str,
    author_id: uuid.UUID | None,
    *,
    pi_row: bool,
    origin: UserMessageOrigin | None,
) -> AgentSessionHistory:
    text = ChannelMessage(
        provider=ChannelBotProvider.SLACK,
        text="hello",
        sender=ChannelMessageSender(
            provider_user_id=slack_user_id, provider_team_id=TEAM
        ),
    ).render()
    content: dict[str, object] = (
        # Pi stores its raw entry; only `load` reshapes it for Chat.
        {
            "v": 1,
            "t": "entry",
            "rec": {"kind": "pi.user", "model": [{"role": "user", "content": text}]},
        }
        if pi_row
        else {"type": "user", "message": {"role": "user", "content": text}}
    )
    return AgentSessionHistory(
        workspace_id=workspace_id,
        session_id=session_id,
        content=content,
        kind="chat-message",
        origin=origin,
        author_id=author_id,
    )


async def test_created_by_is_who_sent_the_threads_first_channel_message(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    assert svc_role.workspace_id is not None
    assert svc_role.organization_id is not None
    workspace_id = svc_role.workspace_id
    organization_id = svc_role.organization_id
    starter, later, replier, creator, removed, outsider = [
        await _user(session) for _ in range(6)
    ]
    for member in (starter, later, replier, creator):
        await ensure_member(session, organization_id, member.id)
    other_org = Organization(
        name="Other", slug=f"other-{uuid.uuid4().hex[:8]}", is_active=True
    )
    session.add(other_org)
    await session.flush()
    await ensure_member(session, other_org.id, outsider.id)
    # Linked after posting; a removed member and another org's link never resolve.
    await _link(session, organization_id, "U-later", later)
    await _link(session, organization_id, "U-removed", removed)
    await _link(session, other_org.id, "U-outsider", outsider)

    titles = (
        "authored",
        "linked_later",
        "pi_linked_later",
        "unlinked_root",
        "pre_origin_root",
        "removed",
        "removed_authored",
        "outsider",
        "created",
        "workflow_started",
        "not_channel",
    )
    rows = {title: _channel_session(workspace_id, title) for title in titles}
    rows["created"].created_by = creator.id
    rows["workflow_started"].source_wf_exec_id = f"wf_synthetic/exec_{uuid.uuid4().hex}"
    rows["not_channel"].entity_type = AgentSessionEntity.AGENT_PRESET.value
    session.add_all(rows.values())
    await session.flush()
    # Inserted in order, so the first row per session is its root message.
    for title, slack_user_id, author_id, pi_row, origin in (
        ("authored", "U-starter", starter.id, False, UserMessageOrigin.CHANNEL),
        ("authored", "U-replier", replier.id, False, UserMessageOrigin.CHANNEL),
        ("linked_later", "U-later", None, False, UserMessageOrigin.CHANNEL),
        ("pi_linked_later", "U-later", None, True, UserMessageOrigin.CHANNEL),
        ("unlinked_root", "U-nobody", None, False, UserMessageOrigin.CHANNEL),
        ("unlinked_root", "U-replier", replier.id, False, UserMessageOrigin.CHANNEL),
        # Pre-#4262 root row without origin followed by a later channel reply stays blank.
        ("pre_origin_root", "U-starter", None, False, None),
        ("pre_origin_root", "U-replier", replier.id, False, UserMessageOrigin.CHANNEL),
        ("removed", "U-removed", None, False, UserMessageOrigin.CHANNEL),
        # A stored author stays shown after removal, like created_by and chat authors.
        ("removed_authored", "U-removed", removed.id, False, UserMessageOrigin.CHANNEL),
        ("outsider", "U-outsider", None, False, UserMessageOrigin.CHANNEL),
        ("created", "U-starter", starter.id, False, UserMessageOrigin.CHANNEL),
        ("workflow_started", "U-starter", starter.id, False, UserMessageOrigin.CHANNEL),
        ("not_channel", "U-starter", starter.id, False, UserMessageOrigin.CHANNEL),
    ):
        session.add(
            _prompt(
                workspace_id,
                rows[title].id,
                slack_user_id,
                author_id,
                pi_row=pi_row,
                origin=origin,
            )
        )
        await session.flush()
    await session.commit()

    page = await AgentSessionSearchService(session, svc_role).list_items(limit=20)
    created_by = {
        item.title: item.created_by.id if item.created_by else None
        for item in page.items
    }

    assert {title: created_by[title] for title in titles} == {
        "authored": starter.id,
        "linked_later": later.id,
        "pi_linked_later": later.id,
        "unlinked_root": None,
        "pre_origin_root": None,
        "removed": None,
        "removed_authored": removed.id,
        "outsider": None,
        "created": creator.id,
        # Its first channel message is a reply to the workflow's prompt.
        "workflow_started": None,
        "not_channel": None,
    }
    # Display only: the session stays ownerless.
    assert (
        await session.scalar(
            select(AgentSession.created_by).where(
                AgentSession.id == rows["linked_later"].id
            )
        )
        is None
    )
