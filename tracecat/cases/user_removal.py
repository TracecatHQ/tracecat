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
from tracecat.db.models import Case, CaseTask, User, Workspace


async def record_user_unassigned(
    session: AsyncSession, user_id: uuid.UUID, *, actor_id: uuid.UUID | None
) -> None:
    """Record an assignee change on every case and task assigned to a user.

    Call in the same transaction, right before deleting the user: the
    delete sets those assignees to null through the foreign keys, so the
    cases would otherwise lose them with no trace. The session must bypass
    tenant row-level security, as a platform superuser's user delete does,
    so this reaches every workspace. Does not commit.

    Args:
        session: The session that deletes the user.
        user_id: The user being deleted.
        actor_id: The platform superuser deleting them, credited with the
            changes. None credits Tracecat.
    """
    # Locking the user blocks new assignments to them until the delete.
    # User.id is inherited from fastapi-users' SQLAlchemyBaseUserTableUUID
    # without a Mapped[] annotation, so the type checker needs an ignore here.
    await session.execute(
        select(User)
        .where(User.id == user_id)  # ty: ignore[invalid-argument-type]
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
        # Held until the delete: a case reassigned meanwhile is skipped, so
        # only assignees the delete clears are recorded.
        .with_for_update(of=Case)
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
        .with_for_update(of=CaseTask)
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
