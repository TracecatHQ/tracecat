"""Internal route behind ``core.notifications.send`` on the Action Gateway."""

from __future__ import annotations

from fastapi import APIRouter, status

from tracecat.auth.dependencies import ExecutorWorkspaceRole
from tracecat.db.dependencies import AsyncDBSession
from tracecat.notifications.router import send_message_or_http_error
from tracecat.notifications.schemas import MessageCreate, MessageQueued
from tracecat.notifications.service import NotificationSendService

router = APIRouter(
    prefix="/internal/notifications",
    tags=["internal-notifications"],
    include_in_schema=False,
)


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def send_message(
    *, role: ExecutorWorkspaceRole, session: AsyncDBSession, params: MessageCreate
) -> MessageQueued:
    """Queue a message from a workflow or agent.

    The user or service account the run acts as needs ``workspace:read``,
    and ``notification:broadcast`` to send to the whole workspace; the
    executor's own scopes do not count.
    """
    return await send_message_or_http_error(
        NotificationSendService(session, role), params
    )
