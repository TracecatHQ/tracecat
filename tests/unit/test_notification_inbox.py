"""The inbox, preferences, and sending messages."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests._forms_utils import create_org_user
from tests._notification_utils import INTAKE_SCOPES, create_workspace_member
from tracecat.auth.types import Role
from tracecat.change_sets.enums import ChangeActorType
from tracecat.contexts import (
    ExecutorProvenance,
    ctx_agent_session_id,
    ctx_executor_provenance,
)
from tracecat.db.models import Notification, NotificationOutbox, User, Workspace
from tracecat.db.rls import set_rls_context
from tracecat.db.tenant_rls import (
    enable_group_member_table_rls,
    enable_notification_special_rls,
    enable_org_optional_workspace_table_rls,
    enable_org_table_rls,
    enable_parent_scoped_table_rls,
    enable_scope_table_rls,
    enable_workspace_special_rls,
    enable_workspace_table_rls,
)
from tracecat.exceptions import (
    ScopeDeniedError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.notifications import dispatch
from tracecat.notifications import service as notification_service
from tracecat.notifications.builtin import MessagePayload
from tracecat.notifications.enums import (
    NotificationResourceType,
    NotificationStatus,
)
from tracecat.notifications.resources import WORKSPACE_READ_SCOPE
from tracecat.notifications.schemas import MessageCreate, NotificationUpdate
from tracecat.notifications.service import (
    BROADCAST_SCOPE,
    MessageRateLimitError,
    NotificationInboxService,
    NotificationPreferencesService,
    NotificationSendService,
)
from tracecat.pagination import PageParams
from tracecat.redis import rate_limit as redis_rate_limit

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
async def bypass_session(session: AsyncSession) -> AsyncIterator[None]:
    """Route the fan-out worker's sessions to the test transaction."""

    @contextlib.asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise

    await session.execute(delete(NotificationOutbox))
    with patch.object(
        dispatch, "get_async_session_bypass_rls_context_manager", _session
    ):
        yield


@pytest.fixture(autouse=True)
def no_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests send freely; the rate limit test restores the real count."""
    monkeypatch.setattr(
        notification_service, "count_in_window", AsyncMock(return_value=None)
    )


def _user_role(
    workspace: Workspace,
    user: User,
    *,
    scopes: frozenset[str] = frozenset({WORKSPACE_READ_SCOPE}),
    with_workspace: bool = True,
) -> Role:
    return Role(
        type="user",
        user_id=user.id,
        organization_id=workspace.organization_id,
        workspace_id=workspace.id if with_workspace else None,
        service_id="tracecat-api",
        scopes=scopes,
    )


def _executor_role(workspace: Workspace, user_id: uuid.UUID | None) -> Role:
    return Role(
        type="service",
        service_id="tracecat-executor",
        user_id=user_id,
        organization_id=workspace.organization_id,
        workspace_id=workspace.id,
    )


async def _send(session: AsyncSession, role: Role, **fields: object) -> None:
    await NotificationSendService(session, role).send_message(
        MessageCreate.model_validate(fields)
    )
    while await dispatch.dispatch_batch():
        pass


def _inbox(
    session: AsyncSession, workspace: Workspace, user: User
) -> NotificationInboxService:
    return NotificationInboxService(
        session, _user_role(workspace, user, with_workspace=False)
    )


@pytest.mark.anyio
async def test_a_message_to_named_users_reaches_their_inbox(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    sender = await create_workspace_member(session, svc_workspace)
    recipient = await create_workspace_member(session, svc_workspace)
    bystander = await create_workspace_member(session, svc_workspace)

    await _send(
        session,
        _user_role(svc_workspace, sender),
        title="Please review case 42",
        body="It escalated overnight.",
        link="/workspaces/synthetic/cases/synthetic",
        user_ids=[str(recipient.id)],
    )

    page = await _inbox(session, svc_workspace, recipient).list_notifications(
        PageParams(limit=10)
    )
    (item,) = page.items
    assert (item.type, item.title, item.body, item.link) == (
        "message",
        "Please review case 42",
        "It escalated overnight.",
        "/workspaces/synthetic/cases/synthetic",
    )
    assert (item.actor_type, item.actor_id) == (ChangeActorType.USER, sender.id)
    assert item.actor_name == sender.email
    assert (
        await _inbox(session, svc_workspace, bystander).list_notifications(
            PageParams(limit=10)
        )
    ).items == []


@pytest.mark.anyio
async def test_read_archive_and_unread_count(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    sender = await create_workspace_member(session, svc_workspace)
    recipient = await create_workspace_member(session, svc_workspace)
    for title in ("First", "Second", "Third"):
        await _send(
            session,
            _user_role(svc_workspace, sender),
            title=title,
            user_ids=[str(recipient.id)],
        )
    inbox = _inbox(session, svc_workspace, recipient)
    assert await inbox.unread_count() == 3

    newest, middle, oldest = (
        await inbox.list_notifications(PageParams(limit=10))
    ).items
    assert [newest.title, middle.title, oldest.title] == ["Third", "Second", "First"]

    read = (
        await inbox.update_notifications([newest.id], NotificationUpdate(read=True))
    )[0]
    assert read.read_at is not None
    await inbox.update_notifications([middle.id], NotificationUpdate(archived=True))
    assert await inbox.unread_count() == 1
    assert [
        item.title
        for item in (await inbox.list_notifications(PageParams(limit=10))).items
    ] == ["Third", "First"]
    assert [
        item.title
        for item in (
            await inbox.list_notifications(PageParams(limit=10), archived=True)
        ).items
    ] == ["Second"]

    (unread,) = await inbox.update_notifications(
        [newest.id], NotificationUpdate(read=False)
    )
    assert unread.read_at is None
    assert await inbox.mark_all_read() == 2
    assert await inbox.unread_count() == 0


@pytest.mark.anyio
async def test_list_filters_by_status_type_and_resource(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    recipient = await create_workspace_member(session, svc_workspace)
    case_id = uuid.uuid4()
    now = datetime.now(UTC)

    def _item(title: str, **fields: Any) -> Notification:
        return Notification(
            workspace_id=svc_workspace.id,
            user_id=recipient.id,
            event_id=uuid.uuid4(),
            actor_type=ChangeActorType.SYSTEM,
            title=title,
            **{"type": "message", **fields},
        )

    session.add_all(
        [
            _item("unread"),
            _item("read", read_at=now),
            _item("archived", archived_at=now),
            _item(
                "about a case",
                type="synthetic.case_event",
                resource_type=NotificationResourceType.CASE,
                resource_id=case_id,
            ),
        ]
    )
    await session.flush()
    inbox = _inbox(session, svc_workspace, recipient)

    async def _titles(**filters: Any) -> set[str]:
        page = await inbox.list_notifications(PageParams(limit=10), **filters)
        return {item.title for item in page.items}

    assert await _titles(status=NotificationStatus.INBOX) == {
        "unread",
        "read",
        "about a case",
    }
    assert await _titles(status=NotificationStatus.UNREAD) == {"unread", "about a case"}
    assert await _titles(status=NotificationStatus.READ) == {"read"}
    assert await _titles(status=NotificationStatus.ARCHIVED) == {"archived"}
    assert await _titles(status=NotificationStatus.ALL) == {
        "unread",
        "read",
        "archived",
        "about a case",
    }
    assert await _titles(
        status=NotificationStatus.ALL, type_key="synthetic.case_event"
    ) == {"about a case"}
    assert await _titles(
        resource_type=NotificationResourceType.CASE, resource_id=case_id
    ) == {"about a case"}
    assert await _titles(resource_id=uuid.uuid4()) == set()
    # `status` wins over the older flags.
    assert await _titles(status=NotificationStatus.READ, archived=True) == {"read"}


@pytest.mark.anyio
async def test_another_users_notification_is_not_found(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    sender = await create_workspace_member(session, svc_workspace)
    recipient = await create_workspace_member(session, svc_workspace)
    await _send(
        session,
        _user_role(svc_workspace, sender),
        title="Private",
        user_ids=[str(recipient.id)],
    )
    item_id = await session.scalar(
        select(Notification.id).where(Notification.user_id == recipient.id)
    )
    assert item_id is not None

    with pytest.raises(TracecatNotFoundError):
        await _inbox(session, svc_workspace, sender).update_notifications(
            [item_id], NotificationUpdate(read=True)
        )


@pytest.mark.anyio
async def test_items_disappear_when_the_user_leaves_the_workspace(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    sender = await create_workspace_member(session, svc_workspace)
    recipient = await create_workspace_member(session, svc_workspace)
    await _send(
        session,
        _user_role(svc_workspace, sender),
        title="Before you left",
        user_ids=[str(recipient.id)],
    )
    # Synthetic item in a workspace the recipient never joined.
    other = Workspace(
        name=f"other-{uuid.uuid4().hex[:8]}",
        organization_id=svc_workspace.organization_id,
    )
    session.add(other)
    await session.flush()
    session.add(
        Notification(
            workspace_id=other.id,
            user_id=recipient.id,
            event_id=uuid.uuid4(),
            type="message",
            actor_type=ChangeActorType.SYSTEM,
            title="Not a member here",
        )
    )
    await session.flush()

    inbox = _inbox(session, svc_workspace, recipient)
    assert [
        item.title
        for item in (await inbox.list_notifications(PageParams(limit=10))).items
    ] == ["Before you left"]
    assert await inbox.unread_count() == 1


@pytest.mark.anyio
async def test_turning_message_off_stops_new_messages(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    sender = await create_workspace_member(session, svc_workspace)
    recipient = await create_workspace_member(session, svc_workspace)
    preferences = NotificationPreferencesService(
        session, _user_role(svc_workspace, recipient, with_workspace=False)
    )
    (message,) = [
        p for p in await preferences.list_preferences() if p.type == "message"
    ]
    assert (message.enabled, message.default_enabled) == (True, True)

    turned_off = await preferences.set_preference("message", False)
    assert turned_off.enabled is False
    await _send(
        session,
        _user_role(svc_workspace, sender),
        title="You will not see this",
        user_ids=[str(recipient.id)],
    )

    assert await _inbox(session, svc_workspace, recipient).unread_count() == 0


@pytest.mark.anyio
async def test_an_unknown_preference_type_is_not_found(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    user = await create_workspace_member(session, svc_workspace)
    preferences = NotificationPreferencesService(
        session, _user_role(svc_workspace, user, with_workspace=False)
    )

    with pytest.raises(TracecatNotFoundError):
        await preferences.set_preference("not.a.type", False)


@pytest.mark.anyio
async def test_a_workspace_broadcast_needs_the_broadcast_scope(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    admin = await create_workspace_member(session, svc_workspace)
    member = await create_workspace_member(session, svc_workspace)

    with pytest.raises(ScopeDeniedError):
        await _send(
            session,
            _user_role(svc_workspace, member),
            title="Nope",
            to_workspace=True,
        )

    await _send(
        session,
        _user_role(
            svc_workspace,
            admin,
            scopes=frozenset({WORKSPACE_READ_SCOPE, BROADCAST_SCOPE}),
        ),
        title="Maintenance tonight",
        to_workspace=True,
    )
    assert await _inbox(session, svc_workspace, member).unread_count() == 1
    assert await _inbox(session, svc_workspace, admin).unread_count() == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("attributed_scopes", "allowed"),
    [
        (frozenset({WORKSPACE_READ_SCOPE, BROADCAST_SCOPE}), True),
        (frozenset({WORKSPACE_READ_SCOPE}), False),
        (None, False),
    ],
    ids=["user-with-scope", "user-without-scope", "no-user"],
)
async def test_a_workflow_broadcasts_only_with_its_users_scope(
    session: AsyncSession,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    attributed_scopes: frozenset[str] | None,
    allowed: bool,
) -> None:
    starter = await create_workspace_member(session, svc_workspace)
    await create_workspace_member(session, svc_workspace)
    monkeypatch.setattr(
        notification_service,
        "compute_attributed_principal_scopes",
        AsyncMock(return_value=attributed_scopes),
    )
    role = _executor_role(
        svc_workspace, starter.id if attributed_scopes is not None else None
    )
    token = ctx_executor_provenance.set(
        ExecutorProvenance(
            wf_id="wf-synthetic",
            wf_exec_id="wf-synthetic/exec-synthetic",
            service_account_id=None,
            tool_call_id=None,
        )
    )
    try:
        if allowed:
            await _send(session, role, title="From a workflow", to_workspace=True)
            outbox_or_inbox = await session.scalar(
                select(Notification.actor_via).limit(1)
            )
            assert outbox_or_inbox == "workflow"
        else:
            with pytest.raises(ScopeDeniedError):
                await _send(session, role, title="From a workflow", to_workspace=True)
    finally:
        ctx_executor_provenance.reset(token)


@pytest.mark.anyio
async def test_a_message_to_a_non_member_is_rejected(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    sender = await create_workspace_member(session, svc_workspace)
    outsider = await create_org_user(
        session, svc_workspace.organization_id, email="outsider@example.com"
    )

    with pytest.raises(TracecatValidationError, match="member of this workspace"):
        await _send(
            session,
            _user_role(svc_workspace, sender),
            title="Hello",
            user_ids=[str(outsider.id)],
        )


class _FakePipeline:
    def __init__(self, counts: dict[str, int]) -> None:
        self._counts = counts
        self._key = ""

    def incr(self, key: str) -> None:
        self._key = key

    def expire(self, key: str, seconds: int, *, nx: bool) -> None:
        del key, seconds, nx

    async def execute(self) -> list[int | bool]:
        self._counts[self._key] = self._counts.get(self._key, 0) + 1
        return [self._counts[self._key], True]


class _FakeRedis:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    async def _get_client(self) -> _FakeRedis:
        return self

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self.counts)


@pytest.mark.anyio
async def test_a_sender_over_the_rate_limit_is_refused(
    session: AsyncSession,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeRedis()
    monkeypatch.setattr(
        redis_rate_limit, "get_redis_client", AsyncMock(return_value=fake)
    )
    monkeypatch.setattr(
        notification_service, "count_in_window", redis_rate_limit.count_in_window
    )
    monkeypatch.setattr(notification_service, "MESSAGES_PER_MINUTE", 2)
    sender = await create_workspace_member(session, svc_workspace)
    recipient = await create_workspace_member(session, svc_workspace)
    role = _user_role(svc_workspace, sender)

    for _ in range(2):
        await _send(session, role, title="Ping", user_ids=[str(recipient.id)])
    with pytest.raises(MessageRateLimitError) as exc_info:
        await _send(session, role, title="Ping", user_ids=[str(recipient.id)])
    assert 1 <= exc_info.value.retry_after <= 60
    (key,) = fake.counts
    assert key.startswith(
        f"notifications:messages:{svc_workspace.id}:user:{sender.id}:"
    )


@pytest.mark.parametrize(
    "link",
    [
        "https://evil.example.com",
        "//evil.example.com/login",
        "/\t/evil.example.com",
        "/\\evil.example.com",
        "javascript:alert(1)",
        "/api/auth/oauth/connect",
        "/API?x=1",
        "/x/../api/x",
        "/%2e%2e/api/x",
        "/./api/x",
        "/apix",
        "/%2Fapi/x",
        "/workspaces//api",
        "/authorize?client_id=x",
        "/mcp",
        "/workspaces",
    ],
)
def test_a_message_link_must_be_an_app_path(link: str) -> None:
    """Only pages under /workspaces/ and /organization/ are allowed."""
    with pytest.raises(
        ValidationError,
        match="link must be a Tracecat page path under /workspaces/ or /organization/",
    ):
        MessagePayload(title="Hi", link=link, to_workspace=True)


def test_a_message_has_exactly_one_audience() -> None:
    with pytest.raises(ValidationError, match="either user_ids or to_workspace"):
        MessagePayload(title="Hi", user_ids=[uuid.uuid4()], to_workspace=True)
    with pytest.raises(ValidationError, match="either user_ids or to_workspace"):
        MessagePayload(title="Hi")


@pytest.mark.anyio
async def test_an_intake_only_member_cannot_send(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    requester = await create_workspace_member(
        session, svc_workspace, scopes=INTAKE_SCOPES
    )
    recipient = await create_workspace_member(session, svc_workspace)

    with pytest.raises(ScopeDeniedError):
        await _send(
            session,
            _user_role(svc_workspace, requester, scopes=INTAKE_SCOPES),
            title="Hello",
            user_ids=[str(recipient.id)],
        )


@pytest.mark.anyio
async def test_updates_apply_to_all_items_or_none(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    sender = await create_workspace_member(session, svc_workspace)
    recipient = await create_workspace_member(session, svc_workspace)
    await _send(
        session,
        _user_role(svc_workspace, sender),
        title="Mine",
        user_ids=[str(recipient.id)],
    )
    inbox = _inbox(session, svc_workspace, recipient)
    (item,) = (await inbox.list_notifications(PageParams(limit=10))).items

    with pytest.raises(TracecatNotFoundError):
        await inbox.update_notifications(
            [item.id, uuid.uuid4()], NotificationUpdate(read=True)
        )

    assert await inbox.unread_count() == 1


def test_an_update_must_change_something() -> None:
    with pytest.raises(ValidationError, match="Set read, archived, or both"):
        NotificationUpdate()


def _rate_key(
    role: Role,
    *,
    service_account_id: uuid.UUID | None = None,
    agent_session_id: uuid.UUID | None = None,
    wf_id: str = "wf-one",
) -> str:
    """The rate-limit key inside a workflow run, optionally from an agent."""
    provenance = ctx_executor_provenance.set(
        ExecutorProvenance(
            wf_id=wf_id,
            wf_exec_id=f"{wf_id}/exec",
            service_account_id=service_account_id,
            tool_call_id=None,
        )
    )
    session = ctx_agent_session_id.set(agent_session_id)
    try:
        return notification_service._sender_key(role)
    finally:
        ctx_agent_session_id.reset(session)
        ctx_executor_provenance.reset(provenance)


@pytest.mark.anyio
async def test_runs_that_act_as_nobody_are_rate_limited_per_workflow(
    svc_workspace: Workspace,
) -> None:
    assert _rate_key(_executor_role(svc_workspace, None)) == "workflow:wf-one"


@pytest.mark.anyio
async def test_agents_share_their_users_rate_limit(svc_workspace: Workspace) -> None:
    """A new agent session does not get its user's budget afresh."""
    user_id = uuid.uuid4()
    role = _executor_role(svc_workspace, user_id)

    assert {_rate_key(role, agent_session_id=uuid.uuid4()) for _ in range(2)} == {
        f"user:{user_id}"
    }


@pytest.mark.anyio
async def test_a_service_account_run_is_charged_to_the_account(
    svc_workspace: Workspace,
) -> None:
    """The run's service account is checked before its user, as scopes are."""
    service_account_id = uuid.uuid4()
    role = _executor_role(svc_workspace, uuid.uuid4())

    assert (
        _rate_key(role, service_account_id=service_account_id)
        == f"service_account:{service_account_id}"
    )


@pytest.mark.anyio
async def test_an_agent_acting_as_nobody_is_limited_per_session(
    svc_workspace: Workspace,
) -> None:
    """Each agent tool call runs under a new random workflow ID.

    Keying on that ID would give every message a fresh budget, so an agent
    with no user or service account is keyed on its session instead.
    """
    session_id = uuid.uuid4()
    role = _executor_role(svc_workspace, None)
    keys = {
        _rate_key(role, agent_session_id=session_id, wf_id=str(uuid.uuid4()))
        for _ in range(3)
    }
    assert keys == {f"agent:{session_id}"}


@pytest.mark.parametrize(
    "link",
    [
        "/workspaces/ws/cases/c",
        "/workspaces/ws/cases?view=open#top",
        "/organization/settings/rbac",
        "/workspaces/ws/inbox/",
    ],
)
def test_app_page_links_are_allowed(link: str) -> None:
    assert MessagePayload(title="Hi", link=link, to_workspace=True).link == link


async def _enforce_rls(session: AsyncSession) -> str:
    """Install the production policies the inbox reads through.

    Covers ``notification`` and every table behind the derived ``Membership``
    query, plus the legacy ``membership`` table with its workspace-only
    policy. Returns a database role the policies apply to: it is neither a
    superuser nor allowed to bypass row-level security. Everything rolls back
    with the test transaction.
    """
    scripts = [
        enable_notification_special_rls(),
        enable_org_optional_workspace_table_rls("user_role_assignment"),
        enable_org_optional_workspace_table_rls("group_role_assignment"),
        enable_workspace_special_rls(),
        enable_org_table_rls("role"),
        enable_org_table_rls("group"),
        enable_group_member_table_rls(),
        enable_scope_table_rls(),
        enable_parent_scoped_table_rls("role_scope"),
        enable_workspace_table_rls("membership"),
    ]
    # Seeding left deferred FK checks queued; ALTER TABLE refuses to run past them.
    await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    for script in scripts:
        # asyncpg runs one statement per call; policy SQL has no inner semicolons.
        for statement in filter(str.strip, script.split(";")):
            await session.execute(text(statement))

    db_role = f"rls_inbox_{uuid.uuid4().hex[:12]}"
    await session.execute(text(f'CREATE ROLE "{db_role}" NOSUPERUSER NOBYPASSRLS'))
    await session.execute(text(f'GRANT USAGE ON SCHEMA public TO "{db_role}"'))
    await session.execute(
        text(f'GRANT ALL ON ALL TABLES IN SCHEMA public TO "{db_role}"')
    )
    return db_role


@contextlib.asynccontextmanager
async def _as_org_user(
    session: AsyncSession, db_role: str, workspace: Workspace, user: User
) -> AsyncIterator[None]:
    """Query as ``user`` in an organization session with no workspace set."""
    await session.execute(text(f'SET ROLE "{db_role}"'))
    try:
        await set_rls_context(
            session,
            org_id=workspace.organization_id,
            workspace_id=None,
            user_id=user.id,
            bypass=False,
        )
        yield
    finally:
        await session.execute(text("RESET ROLE"))


@pytest.mark.anyio
async def test_the_inbox_works_under_enforced_rls(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    """Membership resolves from an organization session under enforced RLS.

    The inbox runs with no workspace set. ``Membership`` is derived from role
    assignments, whose policies allow any workspace's rows in the session's
    organization, so the membership filter still finds the user's workspaces.
    """
    sender = await create_workspace_member(session, svc_workspace)
    recipient = await create_workspace_member(session, svc_workspace)
    bystander = await create_workspace_member(session, svc_workspace)
    await _send(
        session,
        _user_role(svc_workspace, sender),
        title="Visible under RLS",
        user_ids=[str(recipient.id)],
    )
    db_role = await _enforce_rls(session)

    async with _as_org_user(session, db_role, svc_workspace, recipient):
        inbox = _inbox(session, svc_workspace, recipient)
        page = await inbox.list_notifications(PageParams(limit=10))
        assert [item.title for item in page.items] == ["Visible under RLS"]
        assert await inbox.unread_count() == 1
        assert await inbox.mark_all_read() == 1

    # Control: the policies are live, so another user sees none of it.
    async with _as_org_user(session, db_role, svc_workspace, bystander):
        inbox = _inbox(session, svc_workspace, bystander)
        assert (await inbox.list_notifications(PageParams(limit=10))).items == []
