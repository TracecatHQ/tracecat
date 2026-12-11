"""Registry of resource types that users can subscribe to.

Each resource type names the scope a user needs to read it, and how to check
that a resource of that type exists in a workspace.
"""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import ColumnElement, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.db.models import AgentPreset, Case, Workflow
from tracecat.notifications.enums import NotificationResourceType
from tracecat.notifications.types import ResourceRef

READ_SCOPES: Final[dict[NotificationResourceType, str]] = {
    NotificationResourceType.CASE: "case:read",
    NotificationResourceType.WORKFLOW: "workflow:read",
    NotificationResourceType.AGENT_PRESET: "agent:read",
}
"""The scope a user needs to follow, or be notified about, each resource type."""


WORKSPACE_READ_SCOPE: Final = "workspace:read"
"""What a person needs for a notification about no resource, such as a
message, so members limited to forms (intake) neither send nor receive one."""


def read_scope(resource_type: NotificationResourceType | None) -> str:
    """Return the scope needed to read a resource of this type.

    A notification about no resource needs ``workspace:read``.
    """
    if resource_type is None:
        return WORKSPACE_READ_SCOPE
    return READ_SCOPES[resource_type]


def _in_workspace(
    workspace_id: uuid.UUID, resource: ResourceRef
) -> ColumnElement[bool]:
    match resource.resource_type:
        case NotificationResourceType.CASE:
            return (Case.workspace_id == workspace_id) & (
                Case.id == resource.resource_id
            )
        case NotificationResourceType.WORKFLOW:
            return (Workflow.workspace_id == workspace_id) & (
                Workflow.id == resource.resource_id
            )
        case NotificationResourceType.AGENT_PRESET:
            return (
                (AgentPreset.workspace_id == workspace_id)
                & (AgentPreset.id == resource.resource_id)
                & AgentPreset.deleted_at.is_(None)
            )


async def resource_exists(
    session: AsyncSession, workspace_id: uuid.UUID, resource: ResourceRef
) -> bool:
    """Whether the resource exists in the workspace."""
    return bool(
        await session.scalar(
            select(exists().where(_in_workspace(workspace_id, resource)))
        )
    )
