"""API schemas for the notification inbox, preferences and sending."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.notifications.builtin import MessagePayload
from tracecat.notifications.enums import NotificationResourceType


class NotificationRead(BaseModel):
    """One item in the requesting user's inbox."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    type: str
    resource_type: NotificationResourceType | None = Field(default=None)
    resource_id: uuid.UUID | None = Field(default=None)
    actor_type: ChangeActorType
    actor_id: uuid.UUID | None = Field(default=None)
    actor_via: ChangeVia | None = Field(default=None)
    actor_name: str | None = Field(
        default=None, description="The sender's name when it was sent."
    )
    title: str
    body: str | None = Field(default=None)
    link: str | None = Field(default=None)
    read_at: datetime | None = Field(default=None)
    archived_at: datetime | None = Field(default=None)
    created_at: datetime


class NotificationUpdate(BaseModel):
    """Mark items read or unread, or archive or restore them."""

    model_config = ConfigDict(extra="forbid")

    read: bool | None = Field(default=None)
    archived: bool | None = Field(default=None)

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if self.read is None and self.archived is None:
            raise ValueError("Set read, archived, or both")
        return self


class NotificationBulkRead(BaseModel):
    """Mark every unread item read, optionally in one workspace only."""

    model_config = ConfigDict(extra="forbid")

    read: Literal[True] = Field(default=True)
    workspace_id: uuid.UUID | None = Field(default=None)


class NotificationBulkReadResult(BaseModel):
    """How many items changed."""

    updated: int


class UnreadCount(BaseModel):
    """Unread, unarchived items in the requesting user's inbox."""

    count: int


class NotificationPreferenceRead(BaseModel):
    """Whether the requesting user receives one notification type."""

    type: str
    enabled: bool
    default_enabled: bool


class NotificationPreferenceUpdate(BaseModel):
    """Turn one notification type on or off."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


class MessageCreate(MessagePayload):
    """Send a message to named users, or to every member of the workspace.

    Sending to the whole workspace needs the ``notification:broadcast`` scope.
    """


class MessageQueued(BaseModel):
    """The message is queued; recipients receive it shortly."""

    status: Literal["queued"] = Field(default="queued")
