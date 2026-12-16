"""HTTP routes for resource subscriptions.

Each route checks the resource type's own read scope (for example
``case:read`` for a case) in the service, since the type comes from the path.
Scope and authorization errors reach the app's global handlers.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.auth.dependencies import WorkspaceActorRouteRole, WorkspaceUserRouteRole
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatNotFoundError
from tracecat.notifications.enums import NotificationResourceType
from tracecat.notifications.subscriptions.schemas import (
    MySubscriptionRead,
    MySubscriptionUpdate,
    SubscriberRead,
)
from tracecat.notifications.subscriptions.service import (
    NotificationSubscriptionService,
)
from tracecat.notifications.types import ResourceRef
from tracecat.pagination import CursorPaginatedResponse, PageParams

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])


def _not_found(exc: TracecatNotFoundError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("", response_model=CursorPaginatedResponse[SubscriberRead])
async def list_subscribers(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    resource_type: NotificationResourceType = Query(...),
    resource_id: uuid.UUID = Query(...),
    limit: int = Query(
        config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(None, description="Continuation cursor"),
) -> CursorPaginatedResponse[SubscriberRead]:
    """List the users subscribed to a resource."""
    service = NotificationSubscriptionService(session, role)
    resource = ResourceRef(resource_type=resource_type, resource_id=resource_id)
    try:
        return await service.list_subscribers(
            resource, PageParams(limit=limit, cursor=cursor)
        )
    except TracecatNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get("/{resource_type}/{resource_id}/me")
async def get_my_subscription(
    *,
    role: WorkspaceUserRouteRole,
    session: AsyncDBSession,
    resource_type: NotificationResourceType,
    resource_id: uuid.UUID,
) -> MySubscriptionRead:
    """Get the requesting user's subscription to a resource."""
    service = NotificationSubscriptionService(session, role)
    resource = ResourceRef(resource_type=resource_type, resource_id=resource_id)
    try:
        return await service.get_mine(resource)
    except TracecatNotFoundError as exc:
        raise _not_found(exc) from exc


@router.put("/{resource_type}/{resource_id}/me")
async def set_my_subscription(
    *,
    role: WorkspaceUserRouteRole,
    session: AsyncDBSession,
    resource_type: NotificationResourceType,
    resource_id: uuid.UUID,
    params: MySubscriptionUpdate,
) -> MySubscriptionRead:
    """Subscribe to, or mute, a resource as the requesting user."""
    service = NotificationSubscriptionService(session, role)
    resource = ResourceRef(resource_type=resource_type, resource_id=resource_id)
    try:
        return await service.set_mine(resource, params.state)
    except TracecatNotFoundError as exc:
        raise _not_found(exc) from exc
