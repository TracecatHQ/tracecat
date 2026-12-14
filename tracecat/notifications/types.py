"""Domain types for notifications and resource subscriptions."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from tracecat.notifications.enums import NotificationResourceType


@dataclass(frozen=True, slots=True)
class ResourceRef:
    """A polymorphic pointer to one resource in a workspace."""

    resource_type: NotificationResourceType
    resource_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class SubscribersAudience:
    """Everyone subscribed to the notification's resource, except who muted it.

    The resource comes from the notification type, so a type with this
    audience must name one.
    """


@dataclass(frozen=True, slots=True)
class UsersAudience:
    """Named users. They are direct targets: mute does not apply to them."""

    user_ids: tuple[uuid.UUID, ...]


@dataclass(frozen=True, slots=True)
class WorkspaceAudience:
    """Every current member of the workspace."""


type Audience = SubscribersAudience | UsersAudience | WorkspaceAudience


@dataclass(frozen=True, slots=True)
class Rendered:
    """A notification's text, rendered once at fan-out."""

    title: str
    body: str | None = None
    link: str | None = None
