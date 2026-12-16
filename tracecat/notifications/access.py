"""Who a notification request acts for, and who belongs to a workspace."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import Membership
from tracecat.exceptions import TracecatAuthorizationError
from tracecat.identifiers import UserID


def require_user_id(role: Role) -> UserID:
    """The user a request acts for.

    Subscriptions, inboxes and preferences belong to a person, so service and
    executor roles without a user are refused.

    Raises:
        TracecatAuthorizationError: The role has no user.
    """
    if role.user_id is None:
        raise TracecatAuthorizationError("This operation needs a user")
    return role.user_id


async def workspace_members(
    session: AsyncSession, workspace_id: uuid.UUID
) -> set[uuid.UUID]:
    """The users who are currently members of the workspace."""
    return set(
        (
            await session.scalars(
                select(Membership.user_id).where(
                    Membership.workspace_id == workspace_id
                )
            )
        ).all()
    )
