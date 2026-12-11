"""Generic subscriptions to resources such as cases, workflows and agents."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tracecat.authz.controls import has_scope
from tracecat.db.models import NotificationSubscription
from tracecat.exceptions import ScopeDeniedError, TracecatNotFoundError
from tracecat.identifiers import UserID
from tracecat.notifications.access import require_user_id
from tracecat.notifications.enums import SubscriptionReason, SubscriptionState
from tracecat.notifications.resources import read_scope, resource_exists
from tracecat.notifications.subscriptions.schemas import (
    MySubscriptionRead,
    SubscriberRead,
)
from tracecat.notifications.types import ResourceRef
from tracecat.pagination import CursorPaginatedResponse, PageParams, paginate
from tracecat.service import BaseWorkspaceService

_CONFLICT_KEY = ["workspace_id", "resource_type", "resource_id", "user_id"]


class NotificationSubscriptionService(BaseWorkspaceService):
    """Read and change who follows a resource.

    The writes never commit: each runs in the caller's session, so it commits
    or rolls back with the caller's own change.
    """

    service_name = "notification_subscriptions"

    async def ensure_subscribed(
        self,
        resource: ResourceRef,
        user_id: UserID,
        reason: SubscriptionReason,
    ) -> None:
        """Auto-join a user to a resource.

        A user who already has a row, subscribed or muted, keeps it as it is,
        so auto-join never overrides an opt-out.
        """
        statement = (
            pg_insert(NotificationSubscription)
            .values(
                id=uuid.uuid4(),
                workspace_id=self.workspace_id,
                user_id=user_id,
                resource_type=resource.resource_type,
                resource_id=resource.resource_id,
                state=SubscriptionState.SUBSCRIBED,
                reason=reason,
            )
            .on_conflict_do_nothing(index_elements=_CONFLICT_KEY)
        )
        await self.session.execute(statement)

    async def set_state(
        self,
        resource: ResourceRef,
        user_id: UserID,
        state: SubscriptionState,
    ) -> NotificationSubscription:
        """Record a user's own choice to subscribe to, or mute, a resource.

        Subscribing marks the row ``manual``. Muting keeps the original reason,
        so the row still says why the user was following.
        """
        statement = pg_insert(NotificationSubscription).values(
            id=uuid.uuid4(),
            workspace_id=self.workspace_id,
            user_id=user_id,
            resource_type=resource.resource_type,
            resource_id=resource.resource_id,
            state=state,
            reason=SubscriptionReason.MANUAL,
        )
        updates: dict[str, object] = {"state": state, "updated_at": func.now()}
        if state == SubscriptionState.SUBSCRIBED:
            updates["reason"] = SubscriptionReason.MANUAL
        statement = (
            statement.on_conflict_do_update(index_elements=_CONFLICT_KEY, set_=updates)
            .returning(NotificationSubscription)
            # The row may already be in this session; take the returned values.
            .execution_options(populate_existing=True)
        )
        result = await self.session.execute(statement)
        return result.scalar_one()

    async def get(
        self, resource: ResourceRef, user_id: UserID
    ) -> NotificationSubscription | None:
        """Return the user's row for a resource, if any."""
        return await self.session.scalar(
            select(NotificationSubscription).where(
                NotificationSubscription.workspace_id == self.workspace_id,
                NotificationSubscription.resource_type == resource.resource_type,
                NotificationSubscription.resource_id == resource.resource_id,
                NotificationSubscription.user_id == user_id,
            )
        )

    async def require_readable(self, resource: ResourceRef) -> None:
        """Check that the caller can read the resource and that it exists.

        Raises:
            ScopeDeniedError: The caller lacks the resource type's read scope.
            TracecatNotFoundError: No such resource in this workspace.
        """
        scope = read_scope(resource.resource_type)
        if not has_scope(self.role.scopes or frozenset(), scope):
            raise ScopeDeniedError(required_scopes=[scope], missing_scopes=[scope])
        if not await resource_exists(self.session, self.workspace_id, resource):
            raise TracecatNotFoundError(
                f"{resource.resource_type.value} {resource.resource_id} not found"
            )

    async def get_mine(self, resource: ResourceRef) -> MySubscriptionRead:
        """The requesting user's subscription to a resource they can read."""
        user_id = require_user_id(self.role)
        await self.require_readable(resource)
        row = await self.get(resource, user_id)
        return _my_read(resource, row)

    async def set_mine(
        self, resource: ResourceRef, state: SubscriptionState
    ) -> MySubscriptionRead:
        """Subscribe the requesting user to, or mute, a resource they can read."""
        user_id = require_user_id(self.role)
        await self.require_readable(resource)
        row = await self.set_state(resource, user_id, state)
        await self.session.commit()
        return _my_read(resource, row)

    async def list_subscribers(
        self, resource: ResourceRef, page: PageParams
    ) -> CursorPaginatedResponse[SubscriberRead]:
        """Page through the users subscribed to a resource, oldest first."""
        await self.require_readable(resource)
        statement = select(NotificationSubscription).where(
            NotificationSubscription.workspace_id == self.workspace_id,
            NotificationSubscription.resource_type == resource.resource_type,
            NotificationSubscription.resource_id == resource.resource_id,
            NotificationSubscription.state == SubscriptionState.SUBSCRIBED,
        )
        result = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(
                NotificationSubscription.created_at.asc(),
                NotificationSubscription.id.asc(),
            ),
        )
        return CursorPaginatedResponse(
            items=[_subscriber_read(row) for row in result.items],
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
        )


def _my_read(
    resource: ResourceRef, row: NotificationSubscription | None
) -> MySubscriptionRead:
    return MySubscriptionRead(
        resource_type=resource.resource_type,
        resource_id=resource.resource_id,
        state=row.state if row else None,
        reason=row.reason if row else None,
    )


def _subscriber_read(row: NotificationSubscription) -> SubscriberRead:
    return SubscriberRead(
        user_id=row.user_id, reason=row.reason, created_at=row.created_at
    )
