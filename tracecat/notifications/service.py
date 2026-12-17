"""The notification inbox, preferences, and sending messages."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Final

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tracecat.auth.credentials import compute_attributed_principal_scopes
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope
from tracecat.change_sets.actors import current_actor_identity, current_provenance
from tracecat.contexts import ctx_agent_session_id
from tracecat.db.models import Membership, Notification, NotificationPreference
from tracecat.exceptions import (
    ScopeDeniedError,
    TracecatException,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.notifications.access import require_user_id, workspace_members
from tracecat.notifications.builtin import MESSAGE, MessagePayload
from tracecat.notifications.enums import (
    NotificationResourceType,
    NotificationStatus,
)
from tracecat.notifications.outbox import enqueue_notification
from tracecat.notifications.registry import get_type, registered_types
from tracecat.notifications.resources import WORKSPACE_READ_SCOPE
from tracecat.notifications.schemas import (
    NotificationPreferenceRead,
    NotificationRead,
    NotificationUpdate,
)
from tracecat.pagination import CursorPaginatedResponse, PageParams, paginate
from tracecat.redis.rate_limit import count_in_window
from tracecat.service import BaseOrgService, BaseWorkspaceService

BROADCAST_SCOPE: Final = "notification:broadcast"
# Stops an agent or workflow stuck in a loop from flooding inboxes.
MESSAGES_PER_MINUTE: Final = 30


class MessageRateLimitError(TracecatException):
    """The sender queued too many messages in the current window."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(
            f"Too many messages from this sender; retry in {retry_after} seconds"
        )
        self.retry_after = retry_after


async def check_message_rate(workspace_id: uuid.UUID, sender: str) -> None:
    """Count one message against the sender's cap in the workspace.

    Args:
        workspace_id: The workspace the message is sent in.
        sender: A stable key for the sender, such as ``user:<id>``.

    Raises:
        MessageRateLimitError: The sender is over the cap.
    """
    retry_after = await count_in_window(
        f"notifications:messages:{workspace_id}:{sender}",
        limit=MESSAGES_PER_MINUTE,
    )
    if retry_after is not None:
        raise MessageRateLimitError(retry_after)


class NotificationInboxService(BaseOrgService):
    """The requesting user's inbox across the organization's workspaces.

    Only items in workspaces where the user is still a member are visible, so
    a removed member's old items disappear without a cleanup job.
    """

    service_name = "notification_inbox"

    def _visible(self, workspace_id: uuid.UUID | None) -> list[ColumnElement[bool]]:
        user_id = require_user_id(self.role)
        member_of = select(Membership.workspace_id).where(
            Membership.user_id == user_id,
            Membership.organization_id == self.organization_id,
        )
        clauses = [
            Notification.user_id == user_id,
            Notification.workspace_id.in_(member_of),
        ]
        if workspace_id is not None:
            clauses.append(Notification.workspace_id == workspace_id)
        return clauses

    async def list_notifications(
        self,
        page: PageParams,
        *,
        workspace_id: uuid.UUID | None = None,
        unread_only: bool = False,
        archived: bool = False,
        status: NotificationStatus | None = None,
        type_key: str | None = None,
        resource_type: NotificationResourceType | None = None,
        resource_id: uuid.UUID | None = None,
    ) -> CursorPaginatedResponse[NotificationRead]:
        """Page through the inbox, newest first.

        Args:
            page: Page size and continuation cursor.
            workspace_id: Only items from this workspace.
            unread_only: Only items not yet read. Ignored when ``status`` is set.
            archived: List archived items instead of the inbox. Ignored when
                ``status`` is set.
            status: Which items to list; replaces ``unread_only`` and
                ``archived``.
            type_key: Only items of this notification type.
            resource_type: Only items about this kind of resource.
            resource_id: Only items about this resource.
        """
        statement = select(Notification).where(*self._visible(workspace_id))
        is_unread = Notification.read_at.is_(None)
        is_archived = Notification.archived_at.is_not(None)
        match status:
            case None:
                if unread_only:
                    statement = statement.where(is_unread)
                statement = statement.where(is_archived if archived else ~is_archived)
            case NotificationStatus.INBOX:
                statement = statement.where(~is_archived)
            case NotificationStatus.UNREAD:
                statement = statement.where(~is_archived, is_unread)
            case NotificationStatus.READ:
                statement = statement.where(~is_archived, ~is_unread)
            case NotificationStatus.ARCHIVED:
                statement = statement.where(is_archived)
            case NotificationStatus.ALL:
                pass
        if type_key is not None:
            statement = statement.where(Notification.type == type_key)
        if resource_type is not None:
            statement = statement.where(Notification.resource_type == resource_type)
        if resource_id is not None:
            statement = statement.where(Notification.resource_id == resource_id)
        result = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(Notification.created_at.desc(), Notification.id.desc()),
        )
        return CursorPaginatedResponse(
            items=[NotificationRead.model_validate(row) for row in result.items],
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
        )

    async def unread_count(self, *, workspace_id: uuid.UUID | None = None) -> int:
        """Count unread items still in the inbox."""
        count = await self.session.scalar(
            select(func.count()).where(
                *self._visible(workspace_id),
                Notification.read_at.is_(None),
                Notification.archived_at.is_(None),
            )
        )
        return count or 0

    async def update_notifications(
        self, notification_ids: Sequence[uuid.UUID], params: NotificationUpdate
    ) -> list[NotificationRead]:
        """Mark items read or unread, or archive or restore them, all or none.

        Raises:
            TracecatNotFoundError: Some item is not in the user's inbox;
                nothing changes.
        """
        ids = list(dict.fromkeys(notification_ids))
        values: dict[str, object] = {"updated_at": func.now()}
        if params.read is not None:
            values["read_at"] = func.now() if params.read else None
        if params.archived is not None:
            values["archived_at"] = func.now() if params.archived else None
        result = await self.session.execute(
            update(Notification)
            .where(*self._visible(None), Notification.id.in_(ids))
            .values(values)
            .returning(Notification)
            .execution_options(populate_existing=True)
        )
        updated = [NotificationRead.model_validate(row) for row in result.scalars()]
        if len(updated) != len(ids):
            await self.session.rollback()
            found = {item.id for item in updated}
            missing = ", ".join(str(i) for i in ids if i not in found)
            raise TracecatNotFoundError(f"Notifications not found: {missing}")
        await self.session.commit()
        return updated

    async def mark_all_read(self, *, workspace_id: uuid.UUID | None = None) -> int:
        """Mark every unread item in the inbox read. Returns how many changed.

        Archived items are left as they are, matching ``unread_count``.
        """
        result = await self.session.execute(
            update(Notification)
            .where(
                *self._visible(workspace_id),
                Notification.read_at.is_(None),
                Notification.archived_at.is_(None),
            )
            .values(read_at=func.now(), updated_at=func.now())
            .returning(Notification.id)
        )
        updated = len(result.scalars().all())
        await self.session.commit()
        return updated


class NotificationPreferencesService(BaseOrgService):
    """The requesting user's per-type on/off switches."""

    service_name = "notification_preferences"

    async def list_preferences(self) -> list[NotificationPreferenceRead]:
        """Every registered type, with the user's choice or the default."""
        rows = await self.session.execute(
            select(NotificationPreference.type, NotificationPreference.enabled).where(
                NotificationPreference.organization_id == self.organization_id,
                NotificationPreference.user_id == require_user_id(self.role),
            )
        )
        choices = dict(rows.tuples().all())
        return [
            NotificationPreferenceRead(
                type=notification_type.key,
                enabled=choices.get(
                    notification_type.key, notification_type.default_enabled
                ),
                default_enabled=notification_type.default_enabled,
            )
            for notification_type in sorted(registered_types(), key=lambda t: t.key)
        ]

    async def set_preference(
        self, type_key: str, enabled: bool
    ) -> NotificationPreferenceRead:
        """Turn a notification type on or off for the requesting user.

        Raises:
            TracecatNotFoundError: No such notification type.
        """
        notification_type = get_type(type_key)
        if notification_type is None:
            raise TracecatNotFoundError(f"Notification type {type_key!r} not found")
        await self.session.execute(
            pg_insert(NotificationPreference)
            .values(
                organization_id=self.organization_id,
                user_id=require_user_id(self.role),
                type=type_key,
                enabled=enabled,
            )
            .on_conflict_do_update(
                index_elements=["organization_id", "user_id", "type"],
                set_={"enabled": enabled, "updated_at": func.now()},
            )
        )
        await self.session.commit()
        return NotificationPreferenceRead(
            type=type_key,
            enabled=enabled,
            default_enabled=notification_type.default_enabled,
        )


class NotificationSendService(BaseWorkspaceService):
    """Send free-form messages from people, agents and workflows."""

    service_name = "notification_send"

    async def send_message(self, params: MessagePayload) -> None:
        """Queue a message and commit it.

        Raises:
            ScopeDeniedError: The sender cannot read the workspace, or sends
                to the whole workspace without ``notification:broadcast``.
            TracecatValidationError: A named recipient is not a member of the
                workspace.
            MessageRateLimitError: The sender is over the per-minute cap.
        """
        scopes = await self._sender_scopes()
        required = [WORKSPACE_READ_SCOPE]
        if params.to_workspace:
            required.append(BROADCAST_SCOPE)
        missing = [scope for scope in required if not has_scope(scopes, scope)]
        if missing:
            raise ScopeDeniedError(required_scopes=required, missing_scopes=missing)
        if params.user_ids:
            await self._require_members(params.user_ids)
        await check_message_rate(self.workspace_id, _sender_key(self.role))
        await enqueue_notification(
            self.session,
            workspace_id=self.workspace_id,
            notification_type=MESSAGE,
            payload=params,
            actor=current_actor_identity(self.role),
        )
        await self.session.commit()

    async def _sender_scopes(self) -> frozenset[str]:
        """The scopes of whoever sends.

        A workflow or agent runs as a service principal whose static scopes
        say nothing about who started it, so its rights come from the service
        account or user the run acts as. A run that acts as nobody, such as a
        schedule, is Tracecat itself: it may message named members but never
        broadcast.
        """
        if self.role.type != "service":
            return self.role.scopes or frozenset()
        scopes = await compute_attributed_principal_scopes(self.role)
        return frozenset({WORKSPACE_READ_SCOPE}) if scopes is None else scopes

    async def _require_members(self, user_ids: list[uuid.UUID]) -> None:
        if set(user_ids) - await workspace_members(self.session, self.workspace_id):
            raise TracecatValidationError(
                "Every recipient must be a member of this workspace"
            )


def _sender_key(role: Role) -> str:
    """A stable key for the per-sender rate limit.

    Charges whoever the send acts as, in the order ``_sender_scopes`` checks
    their scopes: the run's service account, then the user. An agent acting
    for a user shares that user's budget, so a new agent session does not get
    a fresh one. Agent tokens carry no service account, so any other agent is
    keyed on its session: each agent tool call runs under a new random
    workflow ID, so that ID would never repeat. Any other
    run that acts as nobody is keyed on its workflow, so one looping schedule
    cannot spend every other workflow's budget.
    """
    provenance = current_provenance(role)
    service_account_id = (
        provenance.service_account_id if provenance else role.service_account_id
    )
    if service_account_id is not None:
        return f"service_account:{service_account_id}"
    if role.user_id is not None:
        return f"user:{role.user_id}"
    if (agent_session_id := ctx_agent_session_id.get()) is not None:
        return f"agent:{agent_session_id}"
    if provenance is not None:
        return f"workflow:{provenance.wf_id}"
    return f"service:{role.service_id}"
