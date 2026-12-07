"""Record the case and task assignees that deleting a user clears."""

from __future__ import annotations

import uuid
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.cases.event_schemas import (
    AssigneeChangedEvent,
    CaseEventVariant,
    TaskAssigneeChangedEvent,
)
from tracecat.cases.events import CaseEventsService
from tracecat.contexts import ctx_role
from tracecat.db.models import Case, CaseTask, User, Workspace


async def record_user_unassigned(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Record an assignee change on every case and task assigned to a user.

    Call in the same transaction, right before deleting the user: the
    delete sets those assignees to null through the foreign keys, so the
    cases would otherwise lose them with no trace. Users are deleted by a
    platform superuser, whose session bypasses tenant row-level security,
    so this reaches every workspace. The changes are credited to that
    superuser, or to Tracecat when no user is in context. Does not commit.

    Args:
        session: The session that deletes the user.
        user_id: The user being deleted.
    """
    # Locking the user blocks new assignments to them until the delete.
    await session.execute(
        select(User)
        .where(User.id == user_id)  # pyright: ignore[reportArgumentType]
        .with_for_update()
    )
    by_workspace: defaultdict[
        tuple[uuid.UUID, uuid.UUID], list[tuple[uuid.UUID, CaseEventVariant]]
    ] = defaultdict(list)
    cases = await session.execute(
        select(Case.workspace_id, Workspace.organization_id, Case.id)
        .join(Workspace, Workspace.id == Case.workspace_id)
        .where(Case.assignee_id == user_id)
        .order_by(Case.id)
    )
    for workspace_id, organization_id, case_id in cases.tuples():
        by_workspace[workspace_id, organization_id].append(
            (case_id, AssigneeChangedEvent(old=user_id, new=None))
        )
    tasks = await session.execute(
        select(
            CaseTask.workspace_id,
            Workspace.organization_id,
            CaseTask.case_id,
            CaseTask.id,
            CaseTask.title,
        )
        .join(Workspace, Workspace.id == CaseTask.workspace_id)
        .where(CaseTask.assignee_id == user_id)
        .order_by(CaseTask.id)
    )
    for workspace_id, organization_id, case_id, task_id, title in tasks.tuples():
        by_workspace[workspace_id, organization_id].append(
            (
                case_id,
                TaskAssigneeChangedEvent(
                    task_id=task_id, title=title, old=user_id, new=None
                ),
            )
        )
    actor = ctx_role.get()
    actor_id = actor.user_id if actor is not None else None
    for (workspace_id, organization_id), items in by_workspace.items():
        role = Role(
            type="user" if actor_id is not None else "service",
            user_id=actor_id,
            workspace_id=workspace_id,
            organization_id=organization_id,
            service_id="tracecat-api",
            is_platform_superuser=actor_id is not None,
        )
        await CaseEventsService(session, role).record_removed_values(items)
