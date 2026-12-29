"""Mentioning workspace members in case comments.

A mention goes from the comment, through the notification and case trigger
outboxes, to an inbox item and a workflow run.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests._forms_utils import create_org_user
from tests._notification_utils import INTAKE_SCOPES, create_workspace_member
from tests.unit.test_case_trigger_outbox import (
    _add_trigger,
    _dispatch_mocks,
    _dispatch_only_row,
)
from tracecat.auth.types import Role
from tracecat.cases.enums import (
    CaseEventType,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    MentionTargetType,
)
from tracecat.cases.events import CaseEventsService
from tracecat.cases.schemas import CaseCommentCreate, CaseCommentUpdate, CaseCreate
from tracecat.cases.service import CaseCommentsService, CasesService
from tracecat.contexts import ctx_run
from tracecat.db.models import (
    Case,
    CaseCommentMention,
    CaseEvent,
    Notification,
    NotificationOutbox,
    User,
    Workspace,
)
from tracecat.dsl.schemas import RunContext
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.notifications import dispatch
from tracecat.notifications.builtin import CASE_USER_MENTIONED

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


@pytest.fixture(autouse=True)
async def bypass_session(session: AsyncSession) -> AsyncIterator[None]:
    """Route both dispatchers' sessions to the test transaction."""

    @contextlib.asynccontextmanager
    async def _session(**_: object) -> AsyncIterator[AsyncSession]:
        yield session

    await session.execute(delete(NotificationOutbox))
    targets = (
        "tracecat.notifications.dispatch",
        "tracecat.cases.triggers.dispatch",
    )
    with contextlib.ExitStack() as stack:
        for target in targets:
            stack.enter_context(
                patch(
                    f"{target}.get_async_session_bypass_rls_context_manager", _session
                )
            )
        yield


@pytest.fixture
async def test_case(session: AsyncSession, svc_role: Role) -> Case:
    return await CasesService(session=session, role=svc_role).create_case(
        CaseCreate(
            summary="Synthetic alert",
            description="Mention test",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )


@contextlib.contextmanager
def _workflow_run() -> Iterator[None]:
    """Write as a workflow run does."""
    workflow_id = WorkflowUUID.new_uuid4()
    token = ctx_run.set(
        RunContext(
            wf_id=workflow_id,
            wf_exec_id=generate_exec_id(workflow_id),
            wf_run_id=uuid.uuid4(),
            environment="default",
            logical_time=datetime.now(UTC),
        )
    )
    try:
        yield
    finally:
        ctx_run.reset(token)


def _token(user: User, label: str = "Synthetic Analyst") -> str:
    return f"[@{label}](mention://user/{user.id})"


async def _events(session: AsyncSession, case: Case) -> list[CaseEvent]:
    return list(
        await session.scalars(
            select(CaseEvent).where(
                CaseEvent.case_id == case.id,
                CaseEvent.type == CaseEventType.USER_MENTIONED,
            )
        )
    )


async def _mentions(session: AsyncSession, case: Case) -> list[CaseCommentMention]:
    return list(
        await session.scalars(
            select(CaseCommentMention).where(CaseCommentMention.case_id == case.id)
        )
    )


async def _inbox(session: AsyncSession) -> dict[uuid.UUID, Notification]:
    while await dispatch.dispatch_batch():
        pass
    return {row.user_id: row for row in await session.scalars(select(Notification))}


async def test_a_mentioned_member_gets_one_inbox_item(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace, test_case: Case
) -> None:
    first = await create_workspace_member(session, svc_workspace)
    second = await create_workspace_member(session, svc_workspace)
    comments = CaseCommentsService(session=session, role=svc_role)

    comment = await comments.create_comment(
        test_case,
        CaseCommentCreate(
            content=f"{_token(second)} {_token(first)} and {_token(second)}: look"
        ),
    )

    mentions = await _mentions(session, test_case)
    assert {(m.target_type, m.target_id) for m in mentions} == {
        (MentionTargetType.USER, first.id),
        (MentionTargetType.USER, second.id),
    }
    [event] = await _events(session, test_case)
    assert event.data is not None
    assert event.data["user_ids"] == [str(second.id), str(first.id)]
    assert event.data["thread_root_id"] == str(comment.id)
    # The event names people by ID only.
    assert first.email not in str(event.data)

    inbox = await _inbox(session)
    assert set(inbox) == {first.id, second.id}
    item = inbox[first.id]
    assert item.type == CASE_USER_MENTIONED.key
    assert item.title == f"Mentioned you in {test_case.short_id}: Synthetic alert"
    assert item.body == (
        "@Synthetic Analyst @Synthetic Analyst and @Synthetic Analyst: look"
    )
    assert (
        item.link == f"/workspaces/{svc_workspace.id}/cases/{test_case.id}?tab=comments"
    )

    # The case feed gets the mentioned people's names with the event.
    feed = await CaseEventsService(
        session=session, role=svc_role
    ).list_events_with_users(test_case.id)
    assert {first.id, second.id} <= {user.id for user in feed.users}


async def test_the_inbox_shows_a_comment_without_the_editors_escapes(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace, test_case: Case
) -> None:
    member = await create_workspace_member(session, svc_workspace)
    # As the comment editor saves "@jane_doe see file_name.exe <A & B>", then a
    # URL as an API client writes it.
    url = "https://siem.example/?id=1&region=us&copy=2"
    content = (
        rf"{_token(member, label=r'jane\_doe')} see file\_name.exe &lt;A &amp; B&gt;"
        f" {url}"
    )

    await CaseCommentsService(session=session, role=svc_role).create_comment(
        test_case, CaseCommentCreate(content=content)
    )

    inbox = await _inbox(session)
    assert inbox[member.id].body == f"@jane_doe see file_name.exe <A & B> {url}"


async def test_a_user_outside_the_workspace_is_not_mentioned(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace, test_case: Case
) -> None:
    outsider = await create_org_user(
        session, svc_workspace.organization_id, email="outsider@example.com"
    )

    await CaseCommentsService(session=session, role=svc_role).create_comment(
        test_case, CaseCommentCreate(content=_token(outsider))
    )

    assert await _mentions(session, test_case) == []
    assert await _events(session, test_case) == []
    assert await _inbox(session) == {}


async def test_the_author_and_members_who_cannot_read_cases_get_nothing(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace, test_case: Case
) -> None:
    author = await create_workspace_member(session, svc_workspace)
    intake = await create_workspace_member(session, svc_workspace, scopes=INTAKE_SCOPES)
    role = svc_role.model_copy(update={"type": "user", "user_id": author.id})

    await CaseCommentsService(session=session, role=role).create_comment(
        test_case, CaseCommentCreate(content=f"{_token(author)} {_token(intake)}")
    )

    [event] = await _events(session, test_case)
    assert event.data is not None
    assert event.data["user_ids"] == [str(author.id), str(intake.id)]
    assert await _inbox(session) == {}


async def test_editing_a_comment_adds_no_mention(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace, test_case: Case
) -> None:
    member = await create_workspace_member(session, svc_workspace)
    comments = CaseCommentsService(session=session, role=svc_role)
    comment = await comments.create_comment(test_case, CaseCommentCreate(content="Hi"))

    await comments.update_comment(comment, CaseCommentUpdate(content=_token(member)))

    assert await _events(session, test_case) == []
    assert await _inbox(session) == {}


async def test_a_comment_deleted_before_fan_out_keeps_its_text_private(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace, test_case: Case
) -> None:
    member = await create_workspace_member(session, svc_workspace)
    comments = CaseCommentsService(session=session, role=svc_role)
    comment = await comments.create_comment(
        test_case, CaseCommentCreate(content=f"{_token(member)} secret")
    )

    await comments.delete_comment(comment)

    inbox = await _inbox(session)
    assert inbox[member.id].body is None


async def test_a_mention_starts_a_trigger_once_with_each_persons_email(
    session: AsyncSession, svc_role: Role, svc_workspace: Workspace, test_case: Case
) -> None:
    first = await create_workspace_member(session, svc_workspace)
    second = await create_workspace_member(session, svc_workspace)
    first.first_name, first.last_name = "Synthetic", "Analyst"
    second.first_name = second.last_name = None
    await _add_trigger(session, svc_role, event_types=["user_mentioned"])

    await CaseCommentsService(session=session, role=svc_role).create_comment(
        test_case, CaseCommentCreate(content=f"{_token(first)} {_token(second)}")
    )
    start = AsyncMock()
    with _dispatch_mocks(start):
        await _dispatch_only_row()

    start.assert_awaited_once()
    assert start.await_args is not None
    payload = start.await_args.kwargs["payload"]
    assert payload["event"]["type"] == "user_mentioned"
    assert payload["mentioned_users"] == [
        {"id": str(first.id), "email": first.email, "name": "Synthetic Analyst"},
        {"id": str(second.id), "email": second.email, "name": None},
    ]


async def test_a_comment_from_a_workflow_run_notifies_too(
    session: AsyncSession,
    svc_role: Role,
    svc_workspace: Workspace,
    test_case: Case,
) -> None:
    member = await create_workspace_member(session, svc_workspace)
    with _workflow_run():
        await CaseCommentsService(session=session, role=svc_role).create_comment(
            test_case, CaseCommentCreate(content=_token(member))
        )

    assert set(await _inbox(session)) == {member.id}
