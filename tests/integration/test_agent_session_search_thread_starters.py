"""Integration coverage for a channel thread's starter shown as Created by."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.channels import threads as channel_threads
from tracecat.agent.channels.enums import ChannelBotProvider
from tracecat.agent.channels.messages import ChannelMessage, ChannelMessageSender
from tracecat.agent.common.stream_types import HarnessType
from tracecat.agent.session.enums import UserMessageOrigin
from tracecat.agent.session.search import AgentSessionSearchService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.authz.membership import ensure_member
from tracecat.db.models import (
    AgentChannelBot,
    AgentChannelUser,
    AgentPreset,
    AgentSession,
    AgentSessionHistory,
    AgentSessionThread,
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
    pi: bool,
) -> AgentSessionHistory:
    text = ChannelMessage(
        provider=ChannelBotProvider.SLACK,
        text="hello",
        sender=ChannelMessageSender(
            provider_user_id=slack_user_id, provider_team_id=TEAM
        ),
    ).render()
    message = {"role": "user", "content": text}
    # Pi keeps its native entry; Claude keeps the SDK message.
    content = (
        {"t": "entry", "rec": {"kind": "pi.user", "model": [message]}}
        if pi
        else {"type": "user", "message": message}
    )
    return AgentSessionHistory(
        workspace_id=workspace_id,
        session_id=session_id,
        content=content,
        kind="chat-message",
        origin=UserMessageOrigin.CHANNEL,
        author_id=author_id,
    )


async def test_created_by_is_who_sent_the_threads_first_channel_message(
    session: AsyncSession,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert svc_role.workspace_id is not None
    assert svc_role.organization_id is not None
    workspace_id = svc_role.workspace_id
    organization_id = svc_role.organization_id
    monkeypatch.setattr(
        channel_threads, "is_org_entitled", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        channel_threads,
        "get_channel_bot_admin",
        lambda: Mock(thread_channel_id=Mock(return_value="C1")),
    )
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

    preset = AgentPreset(
        workspace_id=workspace_id,
        name="p",
        slug=f"p-{uuid.uuid4().hex}",
        model_name="m",
        model_provider="p",
    )
    session.add(preset)
    await session.flush()
    bot = AgentChannelBot(
        workspace_id=workspace_id,
        agent_preset_id=preset.id,
        provider="slack",
        manifest_version=1,
        encrypted_credentials=b"",
    )
    titles = (
        "authored",
        "linked_later",
        "pi_linked_later",
        "unlinked_root",
        "removed",
        "outsider",
        "created",
        "workflow_started",
        "unthreaded",
    )
    rows = {title: _channel_session(workspace_id, title) for title in titles}
    rows["created"].created_by = creator.id
    rows["workflow_started"].source_wf_exec_id = f"wf_synthetic/exec_{uuid.uuid4().hex}"
    session.add_all([bot, *rows.values()])
    await session.flush()
    session.add_all(
        AgentSessionThread(
            session_id=row.id,
            workspace_id=workspace_id,
            bot_id=bot.id,
            provider_thread_id={
                "provider": "slack",
                "team_id": TEAM,
                "channel_id": "C1",
                "thread_ts": f"1.{i}",
            },
        )
        for i, row in enumerate(rows.values())
        if row.title != "unthreaded"
    )
    await session.flush()
    # Inserted in order, so the first row per session is its root message.
    for title, slack_user_id, author_id, pi in (
        ("authored", "U-starter", starter.id, False),
        ("authored", "U-replier", replier.id, False),
        ("linked_later", "U-later", None, False),
        ("pi_linked_later", "U-later", None, True),
        ("unlinked_root", "U-nobody", None, False),
        ("unlinked_root", "U-replier", replier.id, False),
        ("removed", "U-removed", None, False),
        ("outsider", "U-outsider", None, False),
        ("created", "U-starter", starter.id, False),
        ("workflow_started", "U-starter", starter.id, False),
        ("unthreaded", "U-starter", starter.id, False),
    ):
        session.add(
            _prompt(workspace_id, rows[title].id, slack_user_id, author_id, pi=pi)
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
        "removed": None,
        "outsider": None,
        "created": creator.id,
        # Its first channel message is a reply to the workflow's prompt.
        "workflow_started": None,
        "unthreaded": None,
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
