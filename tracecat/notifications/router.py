"""HTTP routes for the notification inbox, preferences and sending.

The inbox and preferences belong to the requesting user across the
organization, so they are not workspace-scoped. Sending a message is.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.auth.dependencies import OrgUserRole, WorkspaceActorRouteRole
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.notifications.enums import (
    NotificationResourceType,
    NotificationStatus,
)
from tracecat.notifications.schemas import (
    MessageCreate,
    MessageQueued,
    NotificationBulkRead,
    NotificationBulkReadResult,
    NotificationPreferenceRead,
    NotificationPreferenceUpdate,
    NotificationRead,
    NotificationUpdate,
    UnreadCount,
)
from tracecat.notifications.service import (
    MessageRateLimitError,
    NotificationInboxService,
    NotificationPreferencesService,
    NotificationSendService,
)
from tracecat.pagination import CursorPaginatedResponse, PageParams

router = APIRouter(prefix="/notifications", tags=["notifications"])
preferences_router = APIRouter(
    prefix="/notification-preferences", tags=["notifications"]
)
send_router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("", response_model=CursorPaginatedResponse[NotificationRead])
async def list_notifications(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    workspace_id: uuid.UUID | None = Query(None, description="Only this workspace"),
    unread_only: bool = Query(False),
    archived: bool = Query(False, description="List archived items instead"),
    status: NotificationStatus | None = Query(
        None, description="Which items to list; replaces unread_only and archived"
    ),
    type: str | None = Query(None, description="Only this notification type"),
    resource_type: NotificationResourceType | None = Query(
        None, description="Only items about this kind of resource"
    ),
    resource_id: uuid.UUID | None = Query(
        None, description="Only items about this resource"
    ),
    limit: int = Query(
        config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(None, description="Continuation cursor"),
) -> CursorPaginatedResponse[NotificationRead]:
    """List the requesting user's notifications across workspaces, newest first."""
    return await NotificationInboxService(session, role).list_notifications(
        PageParams(limit=limit, cursor=cursor),
        workspace_id=workspace_id,
        unread_only=unread_only,
        archived=archived,
        status=status,
        type_key=type,
        resource_type=resource_type,
        resource_id=resource_id,
    )


@router.get("/unread-count")
async def get_unread_count(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    workspace_id: uuid.UUID | None = Query(None, description="Only this workspace"),
) -> UnreadCount:
    """Count the requesting user's unread notifications."""
    count = await NotificationInboxService(session, role).unread_count(
        workspace_id=workspace_id
    )
    return UnreadCount(count=count)


@router.patch("")
async def mark_all_notifications_read(
    *, role: OrgUserRole, session: AsyncDBSession, params: NotificationBulkRead
) -> NotificationBulkReadResult:
    """Mark every unread notification read, optionally in one workspace."""
    updated = await NotificationInboxService(session, role).mark_all_read(
        workspace_id=params.workspace_id
    )
    return NotificationBulkReadResult(updated=updated)


@router.patch("/{notification_id}")
async def update_notification(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    notification_id: uuid.UUID,
    params: NotificationUpdate,
) -> NotificationRead:
    """Mark one notification read or unread, or archive or restore it."""
    try:
        (updated,) = await NotificationInboxService(session, role).update_notifications(
            [notification_id], params
        )
        return updated
    except TracecatNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@preferences_router.get("")
async def list_notification_preferences(
    *, role: OrgUserRole, session: AsyncDBSession
) -> list[NotificationPreferenceRead]:
    """List every notification type and whether the requesting user receives it."""
    return await NotificationPreferencesService(session, role).list_preferences()


@preferences_router.put("/{type_key}")
async def set_notification_preference(
    *,
    role: OrgUserRole,
    session: AsyncDBSession,
    type_key: str,
    params: NotificationPreferenceUpdate,
) -> NotificationPreferenceRead:
    """Turn one notification type on or off for the requesting user."""
    try:
        return await NotificationPreferencesService(session, role).set_preference(
            type_key, params.enabled
        )
    except TracecatNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


async def send_message_or_http_error(
    service: NotificationSendService, params: MessageCreate
) -> MessageQueued:
    """Send a message, mapping its errors to HTTP responses."""
    try:
        await service.send_message(params)
    except TracecatValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except MessageRateLimitError as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc
    return MessageQueued()


@send_router.post("", status_code=status.HTTP_202_ACCEPTED)
async def send_message(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, params: MessageCreate
) -> MessageQueued:
    """Send a message to named members, or to every member of the workspace.

    Needs ``workspace:read``; sending to the whole workspace also needs
    ``notification:broadcast``.
    """
    return await send_message_or_http_error(
        NotificationSendService(session, role), params
    )
