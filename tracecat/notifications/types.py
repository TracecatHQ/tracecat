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
