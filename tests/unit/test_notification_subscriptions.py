"""Subscriptions to resources: auto-join, mute, access checks and listing."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests._forms_utils import create_org_user
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate
from tracecat.cases.service import CasesService
from tracecat.db.models import User, Workspace
from tracecat.exceptions import (
    ScopeDeniedError,
    TracecatAuthorizationError,
    TracecatNotFoundError,
)
from tracecat.notifications.enums import (
    NotificationResourceType,
    SubscriptionReason,
    SubscriptionState,
)
from tracecat.notifications.subscriptions.service import (
    NotificationSubscriptionService,
)
from tracecat.notifications.types import ResourceRef
from tracecat.pagination import PageParams

pytestmark = pytest.mark.usefixtures("db")


async def _user(session: AsyncSession, workspace: Workspace) -> User:
    return await create_org_user(
        session,
        workspace.organization_id,
        email=f"notify-{uuid.uuid4().hex[:8]}@example.com",
    )


def _role(
    workspace: Workspace, user_id: uuid.UUID, scopes: frozenset[str] = ADMIN_SCOPES
) -> Role:
    return Role(
        type="user",
        workspace_id=workspace.id,
        organization_id=workspace.organization_id,
        user_id=user_id,
        service_id="tracecat-api",
        scopes=scopes,
    )


@pytest.fixture
async def owner(session: AsyncSession, svc_workspace: Workspace) -> User:
    return await _user(session, svc_workspace)


@pytest.fixture
async def case_ref(
    session: AsyncSession, svc_workspace: Workspace, owner: User
) -> ResourceRef:
    case = await CasesService(session, _role(svc_workspace, owner.id)).create_case(
        CaseCreate(
            summary="Synthetic case",
            description="Synthetic case for subscription tests",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    return ResourceRef(resource_type=NotificationResourceType.CASE, resource_id=case.id)


def _service(
    session: AsyncSession,
    workspace: Workspace,
    user: User,
    scopes: frozenset[str] = ADMIN_SCOPES,
) -> NotificationSubscriptionService:
    return NotificationSubscriptionService(session, _role(workspace, user.id, scopes))


@pytest.mark.anyio
async def test_auto_join_adds_a_subscribed_row(
    session: AsyncSession, svc_workspace: Workspace, owner: User, case_ref: ResourceRef
) -> None:
    service = _service(session, svc_workspace, owner)

    await service.ensure_subscribed(case_ref, owner.id, SubscriptionReason.CREATOR)

    row = await service.get(case_ref, owner.id)
    assert row is not None
    assert row.state == SubscriptionState.SUBSCRIBED
    assert row.reason == SubscriptionReason.CREATOR


@pytest.mark.anyio
async def test_auto_join_never_overrides_a_mute(
    session: AsyncSession, svc_workspace: Workspace, owner: User, case_ref: ResourceRef
) -> None:
    service = _service(session, svc_workspace, owner)
    await service.set_state(case_ref, owner.id, SubscriptionState.MUTED)

    await service.ensure_subscribed(case_ref, owner.id, SubscriptionReason.COMMENTER)

    row = await service.get(case_ref, owner.id)
    assert row is not None
    assert row.state == SubscriptionState.MUTED


@pytest.mark.anyio
async def test_mute_keeps_the_reason_and_subscribe_marks_it_manual(
    session: AsyncSession, svc_workspace: Workspace, owner: User, case_ref: ResourceRef
) -> None:
    service = _service(session, svc_workspace, owner)
    await service.ensure_subscribed(case_ref, owner.id, SubscriptionReason.ASSIGNEE)

    muted = await service.set_state(case_ref, owner.id, SubscriptionState.MUTED)
    assert (muted.state, muted.reason) == (
        SubscriptionState.MUTED,
        SubscriptionReason.ASSIGNEE,
    )

    subscribed = await service.set_state(
        case_ref, owner.id, SubscriptionState.SUBSCRIBED
    )
    assert (subscribed.state, subscribed.reason) == (
        SubscriptionState.SUBSCRIBED,
        SubscriptionReason.MANUAL,
    )


@pytest.mark.anyio
async def test_get_mine_is_empty_before_any_choice(
    session: AsyncSession, svc_workspace: Workspace, owner: User, case_ref: ResourceRef
) -> None:
    mine = await _service(session, svc_workspace, owner).get_mine(case_ref)

    assert mine.state is None
    assert mine.reason is None


@pytest.mark.anyio
async def test_set_mine_needs_the_resource_read_scope(
    session: AsyncSession, svc_workspace: Workspace, owner: User, case_ref: ResourceRef
) -> None:
    service = _service(
        session, svc_workspace, owner, scopes=frozenset({"workflow:read"})
    )

    with pytest.raises(ScopeDeniedError) as exc_info:
        await service.set_mine(case_ref, SubscriptionState.SUBSCRIBED)
    assert exc_info.value.missing_scopes == ["case:read"]


@pytest.mark.anyio
async def test_unknown_resource_is_not_found(
    session: AsyncSession, svc_workspace: Workspace, owner: User
) -> None:
    missing = ResourceRef(
        resource_type=NotificationResourceType.WORKFLOW, resource_id=uuid.uuid4()
    )

    with pytest.raises(TracecatNotFoundError):
        await _service(session, svc_workspace, owner).get_mine(missing)


@pytest.mark.anyio
async def test_a_resource_in_another_workspace_is_not_found(
    session: AsyncSession, svc_workspace: Workspace, owner: User, case_ref: ResourceRef
) -> None:
    other = Workspace(
        name=f"other-{uuid.uuid4().hex[:8]}",
        organization_id=svc_workspace.organization_id,
    )
    session.add(other)
    await session.flush()

    with pytest.raises(TracecatNotFoundError):
        await _service(session, other, owner).get_mine(case_ref)


@pytest.mark.anyio
async def test_only_users_have_their_own_subscription(
    session: AsyncSession, svc_workspace: Workspace, case_ref: ResourceRef
) -> None:
    role = Role(
        type="service",
        workspace_id=svc_workspace.id,
        organization_id=svc_workspace.organization_id,
        service_id="tracecat-executor",
        scopes=ADMIN_SCOPES,
    )

    with pytest.raises(TracecatAuthorizationError):
        await NotificationSubscriptionService(session, role).get_mine(case_ref)


@pytest.mark.anyio
async def test_list_subscribers_leaves_out_muted_users(
    session: AsyncSession, svc_workspace: Workspace, owner: User, case_ref: ResourceRef
) -> None:
    follower = await _user(session, svc_workspace)
    muter = await _user(session, svc_workspace)
    service = _service(session, svc_workspace, owner)
    await service.ensure_subscribed(case_ref, owner.id, SubscriptionReason.CREATOR)
    await service.ensure_subscribed(case_ref, follower.id, SubscriptionReason.COMMENTER)
    await service.set_state(case_ref, muter.id, SubscriptionState.MUTED)

    page = await service.list_subscribers(case_ref, PageParams(limit=10))

    assert {item.user_id for item in page.items} == {owner.id, follower.id}
