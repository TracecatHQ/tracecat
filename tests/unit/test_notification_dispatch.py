"""Notification fan-out, driven end to end through the outbox.

Four test-only notification types stand in for the product examples:

1. Subscriber audience (a comment on a followed case).
2. A direct user plus subscribers, queued from Temporal (a failed run).
3. Every workspace member (an agent broadcasting).
4. A system actor from a background job (an optimization suggestion).
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from typing import ClassVar
from unittest.mock import patch

import pytest
from pydantic import BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from tests._forms_utils import create_org_user
from tests._notification_utils import INTAKE_SCOPES, create_workspace_member
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.change_sets.actors import ActorIdentity
from tracecat.change_sets.enums import ChangeActorType
from tracecat.db.models import (
    Notification,
    NotificationOutbox,
    Workspace,
)
from tracecat.notifications import dispatch, registry
from tracecat.notifications.activities import (
    EnqueueNotificationInput,
    enqueue_notification_activity,
)
from tracecat.notifications.enums import (
    NotificationResourceType,
    SubscriptionReason,
    SubscriptionState,
)
from tracecat.notifications.outbox import enqueue_notification
from tracecat.notifications.registry import NotificationType
from tracecat.notifications.subscriptions.service import (
    NotificationSubscriptionService,
)
from tracecat.notifications.types import (
    Audience,
    Rendered,
    ResourceRef,
    SubscribersAudience,
    UsersAudience,
    WorkspaceAudience,
)

pytestmark = pytest.mark.usefixtures("db")


class ResourcePayload(BaseModel):
    resource_type: NotificationResourceType
    resource_id: uuid.UUID
    link: str = "/workspaces/synthetic/cases/synthetic"


class DirectPayload(ResourcePayload):
    user_id: uuid.UUID


class BroadcastPayload(BaseModel):
    title: str


class _Base[P: BaseModel](NotificationType[P]):
    render_calls: ClassVar[int] = 0
    fail_renders: ClassVar[int] = 0

    async def render(
        self, session: AsyncSession, workspace_id: uuid.UUID, payload: P
    ) -> Rendered:
        del session, workspace_id
        type(self).render_calls += 1
        if type(self).fail_renders > 0:
            type(self).fail_renders -= 1
            raise RuntimeError("synthetic render failure")
        link = payload.link if isinstance(payload, ResourcePayload) else None
        title = payload.title if isinstance(payload, BroadcastPayload) else "Changed"
        return Rendered(title=title, body="Synthetic body", link=link)


class SubscribersType(_Base[ResourcePayload]):
    key = "test.subscribers"
    payload_model = ResourcePayload

    def resource(self, payload: ResourcePayload) -> ResourceRef:
        return ResourceRef(payload.resource_type, payload.resource_id)

    def audiences(self, payload: ResourcePayload) -> list[Audience]:
        return [SubscribersAudience()]


class DirectAndSubscribersType(_Base[DirectPayload]):
    key = "test.direct_and_subscribers"
    payload_model = DirectPayload

    def resource(self, payload: DirectPayload) -> ResourceRef:
        return ResourceRef(payload.resource_type, payload.resource_id)

    def audiences(self, payload: DirectPayload) -> list[Audience]:
        return [
            UsersAudience(user_ids=(payload.user_id,)),
            SubscribersAudience(),
        ]


class WorkspaceType(_Base[BroadcastPayload]):
    key = "test.workspace"
    payload_model = BroadcastPayload

    def resource(self, payload: BroadcastPayload) -> None:
        del payload

    def audiences(self, payload: BroadcastPayload) -> list[Audience]:
        del payload
        return [WorkspaceAudience()]


SUBSCRIBERS = SubscribersType()
DIRECT_AND_SUBSCRIBERS = DirectAndSubscribersType()
WORKSPACE = WorkspaceType()
TEST_TYPES = (SUBSCRIBERS, DIRECT_AND_SUBSCRIBERS, WORKSPACE)


@pytest.fixture(autouse=True)
def test_types(monkeypatch: pytest.MonkeyPatch) -> None:
    for notification_type in TEST_TYPES:
        type(notification_type).render_calls = 0
        type(notification_type).fail_renders = 0
        monkeypatch.setitem(registry._TYPES, notification_type.key, notification_type)


@pytest.fixture(autouse=True)
async def bypass_session(session: AsyncSession) -> AsyncIterator[None]:
    """Route every session the outbox code opens to the test transaction."""

    @contextlib.asynccontextmanager
    async def _session(**_: object) -> AsyncIterator[AsyncSession]:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise

    await session.execute(delete(NotificationOutbox))
    with (
        patch.object(
            dispatch, "get_async_session_bypass_rls_context_manager", _session
        ),
        patch(
            "tracecat.notifications.activities.get_async_session_tenant_context_manager",
            _session,
        ),
    ):
        yield


def _subscriptions(
    session: AsyncSession, workspace: Workspace
) -> NotificationSubscriptionService:
    role = Role(
        type="service",
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )
    return NotificationSubscriptionService(session, role)


async def _inbox(session: AsyncSession) -> dict[uuid.UUID, Notification]:
    rows = await session.scalars(select(Notification))
    return {row.user_id: row for row in rows}


async def _drain() -> None:
    while await dispatch.dispatch_batch():
        pass


async def _outbox(session: AsyncSession) -> list[NotificationOutbox]:
    return list(
        (
            await session.scalars(
                select(NotificationOutbox).execution_options(populate_existing=True)
            )
        ).all()
    )


@pytest.mark.anyio
async def test_subscribers_get_it_except_muted_actor_and_non_readers(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    actor = await create_workspace_member(session, svc_workspace)
    follower = await create_workspace_member(session, svc_workspace)
    muter = await create_workspace_member(session, svc_workspace)
    non_reader = await create_workspace_member(
        session, svc_workspace, scopes=frozenset()
    )
    outsider = await create_org_user(
        session, svc_workspace.organization_id, email="outsider@example.com"
    )
    case = ResourceRef(NotificationResourceType.CASE, uuid.uuid4())
    subscriptions = _subscriptions(session, svc_workspace)
    for user in (actor, follower, non_reader, outsider):
        await subscriptions.ensure_subscribed(
            case, user.id, SubscriptionReason.COMMENTER
        )
    await subscriptions.set_state(case, muter.id, SubscriptionState.MUTED)

    await enqueue_notification(
        session,
        workspace_id=svc_workspace.id,
        notification_type=SUBSCRIBERS,
        payload=ResourcePayload(
            resource_type=case.resource_type, resource_id=case.resource_id
        ),
        actor=ActorIdentity(type=ChangeActorType.USER, id=actor.id),
    )
    await _drain()

    inbox = await _inbox(session)
    assert set(inbox) == {follower.id}
    item = inbox[follower.id]
    assert (item.title, item.body, item.link) == (
        "Changed",
        "Synthetic body",
        "/workspaces/synthetic/cases/synthetic",
    )
    assert (item.resource_type, item.resource_id) == (
        case.resource_type,
        case.resource_id,
    )
    assert (item.actor_type, item.actor_id) == (ChangeActorType.USER, actor.id)
    assert item.actor_name == actor.email
    assert await _outbox(session) == []


@pytest.mark.anyio
async def test_a_direct_target_is_notified_even_if_muted_when_queued_from_temporal(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    triggerer = await create_workspace_member(session, svc_workspace)
    follower = await create_workspace_member(session, svc_workspace)
    workflow = ResourceRef(NotificationResourceType.WORKFLOW, uuid.uuid4())
    subscriptions = _subscriptions(session, svc_workspace)
    await subscriptions.set_state(workflow, triggerer.id, SubscriptionState.MUTED)
    await subscriptions.ensure_subscribed(
        workflow, follower.id, SubscriptionReason.OWNER
    )

    await ActivityEnvironment().run(
        enqueue_notification_activity,
        EnqueueNotificationInput(
            workspace_id=svc_workspace.id,
            type=DIRECT_AND_SUBSCRIBERS.key,
            payload=DirectPayload(
                resource_type=workflow.resource_type,
                resource_id=workflow.resource_id,
                user_id=triggerer.id,
            ).model_dump(mode="json"),
            actor_type=ChangeActorType.SYSTEM,
        ),
    )
    await _drain()

    assert set(await _inbox(session)) == {triggerer.id, follower.id}


@pytest.mark.anyio
async def test_the_activity_rejects_an_unknown_type_without_retrying() -> None:
    with pytest.raises(ApplicationError) as exc_info:
        await ActivityEnvironment().run(
            enqueue_notification_activity,
            EnqueueNotificationInput(
                workspace_id=uuid.uuid4(),
                type="test.not_registered",
                payload={},
                actor_type=ChangeActorType.SYSTEM,
            ),
        )
    assert exc_info.value.non_retryable


@pytest.mark.anyio
async def test_a_workspace_audience_reaches_every_member_but_the_actor(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    actor = await create_workspace_member(session, svc_workspace)
    members = [await create_workspace_member(session, svc_workspace) for _ in range(3)]
    await create_org_user(
        session, svc_workspace.organization_id, email="not-a-member@example.com"
    )

    await enqueue_notification(
        session,
        workspace_id=svc_workspace.id,
        notification_type=WORKSPACE,
        payload=BroadcastPayload(title="Maintenance tonight"),
        actor=ActorIdentity(type=ChangeActorType.USER, id=actor.id),
    )
    await _drain()

    inbox = await _inbox(session)
    assert set(inbox) >= {member.id for member in members}
    assert actor.id not in inbox
    assert {row.title for row in inbox.values()} == {"Maintenance tonight"}
    assert len({row.event_id for row in inbox.values()}) == 1


@pytest.mark.anyio
async def test_a_system_actor_reaches_agent_preset_subscribers(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    owner = await create_workspace_member(session, svc_workspace)
    preset = ResourceRef(NotificationResourceType.AGENT_PRESET, uuid.uuid4())
    await _subscriptions(session, svc_workspace).ensure_subscribed(
        preset, owner.id, SubscriptionReason.OWNER
    )

    await enqueue_notification(
        session,
        workspace_id=svc_workspace.id,
        notification_type=SUBSCRIBERS,
        payload=ResourcePayload(
            resource_type=preset.resource_type, resource_id=preset.resource_id
        ),
        actor=ActorIdentity(type=ChangeActorType.SYSTEM),
    )
    await _drain()

    inbox = await _inbox(session)
    assert set(inbox) == {owner.id}
    assert inbox[owner.id].actor_type == ChangeActorType.SYSTEM


@pytest.mark.anyio
async def test_a_user_removed_from_the_workspace_gets_nothing(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    former = await create_org_user(
        session, svc_workspace.organization_id, email="former@example.com"
    )

    await enqueue_notification(
        session,
        workspace_id=svc_workspace.id,
        notification_type=DIRECT_AND_SUBSCRIBERS,
        payload=DirectPayload(
            resource_type=NotificationResourceType.CASE,
            resource_id=uuid.uuid4(),
            user_id=former.id,
        ),
        actor=ActorIdentity(type=ChangeActorType.SYSTEM),
    )
    await _drain()

    assert await _inbox(session) == {}
    assert await _outbox(session) == []


@pytest.mark.anyio
async def test_a_failed_attempt_retries_later_without_duplicates(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    # The failed attempt rolls the session back, expiring loaded objects.
    member_id = (await create_workspace_member(session, svc_workspace)).id
    WorkspaceType.fail_renders = 1
    await enqueue_notification(
        session,
        workspace_id=svc_workspace.id,
        notification_type=WORKSPACE,
        payload=BroadcastPayload(title="Retry me"),
        actor=ActorIdentity(type=ChangeActorType.SYSTEM),
    )

    await _drain()
    (row,) = await _outbox(session)
    assert row.attempts == 1
    assert row.next_attempt_at is not None
    assert row.last_error == "RuntimeError: synthetic render failure"
    assert await _inbox(session) == {}

    await session.execute(update(NotificationOutbox).values(next_attempt_at=func.now()))
    claimed = await dispatch.claim_rows(session)
    assert await dispatch.fan_out_row(claimed[0]) == "delivered"
    # The same claim again finds its lease gone and writes nothing.
    assert await dispatch.fan_out_row(claimed[0]) == "lease_lost"

    inbox = await _inbox(session)
    assert member_id in inbox
    assert len([row for row in inbox.values() if row.title == "Retry me"]) == len(inbox)
    assert await _outbox(session) == []


@pytest.mark.anyio
async def test_an_unknown_type_stops_retrying(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    session.add(
        NotificationOutbox(
            workspace_id=svc_workspace.id,
            type="test.not_registered",
            payload={},
            actor_type=ChangeActorType.SYSTEM,
        )
    )
    await session.flush()

    await _drain()

    (row,) = await _outbox(session)
    assert row.next_attempt_at is None
    assert row.last_error == "Unknown notification type 'test.not_registered'"


@pytest.mark.anyio
async def test_a_row_out_of_attempts_stops_instead_of_being_claimed(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    session.add(
        NotificationOutbox(
            workspace_id=svc_workspace.id,
            type=WORKSPACE.key,
            payload={"title": "Never"},
            actor_type=ChangeActorType.SYSTEM,
            attempts=dispatch.MAX_ATTEMPTS,
        )
    )
    await session.flush()

    assert await dispatch.claim_rows(session) == []

    (row,) = await _outbox(session)
    assert row.next_attempt_at is None
    assert row.last_error == dispatch.LEASE_EXPIRED_ERROR


@pytest.mark.anyio
async def test_a_link_outside_the_app_is_dropped(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    follower = await create_workspace_member(session, svc_workspace)
    case = ResourceRef(NotificationResourceType.CASE, uuid.uuid4())
    await _subscriptions(session, svc_workspace).ensure_subscribed(
        case, follower.id, SubscriptionReason.MANUAL
    )

    await enqueue_notification(
        session,
        workspace_id=svc_workspace.id,
        notification_type=SUBSCRIBERS,
        payload=ResourcePayload(
            resource_type=case.resource_type,
            resource_id=case.resource_id,
            link="//evil.example.com/login",
        ),
        actor=ActorIdentity(type=ChangeActorType.SYSTEM),
    )
    await _drain()

    assert (await _inbox(session))[follower.id].link is None


@pytest.mark.anyio
async def test_enqueue_rejects_an_unregistered_type(
    session: AsyncSession, svc_workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(registry._TYPES, WORKSPACE.key)

    with pytest.raises(ValueError, match="is not registered"):
        await enqueue_notification(
            session,
            workspace_id=svc_workspace.id,
            notification_type=WORKSPACE,
            payload=BroadcastPayload(title="Nope"),
            actor=ActorIdentity(type=ChangeActorType.SYSTEM),
        )


@pytest.mark.anyio
async def test_intake_only_members_never_receive_a_workspace_message(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    member = await create_workspace_member(session, svc_workspace)
    requester = await create_workspace_member(
        session, svc_workspace, scopes=INTAKE_SCOPES
    )

    await enqueue_notification(
        session,
        workspace_id=svc_workspace.id,
        notification_type=WORKSPACE,
        payload=BroadcastPayload(title="Rotate the credentials"),
        actor=ActorIdentity(type=ChangeActorType.SYSTEM),
    )
    await _drain()

    inbox = await _inbox(session)
    assert member.id in inbox
    assert requester.id not in inbox


class ResourcelessSubscribersType(_Base[BroadcastPayload]):
    key = "test.resourceless_subscribers"
    payload_model = BroadcastPayload

    def resource(self, payload: BroadcastPayload) -> None:
        del payload

    def audiences(self, payload: BroadcastPayload) -> list[Audience]:
        del payload
        return [SubscribersAudience()]


@pytest.mark.anyio
async def test_a_subscribers_audience_needs_a_resource(
    session: AsyncSession, svc_workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    resourceless = ResourcelessSubscribersType()
    monkeypatch.setitem(registry._TYPES, resourceless.key, resourceless)

    with pytest.raises(ValueError, match="names no resource"):
        await enqueue_notification(
            session,
            workspace_id=svc_workspace.id,
            notification_type=resourceless,
            payload=BroadcastPayload(title="Nope"),
            actor=ActorIdentity(type=ChangeActorType.SYSTEM),
        )
