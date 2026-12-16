"""API schemas for resource subscriptions."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from tracecat.notifications.enums import (
    NotificationResourceType,
    SubscriptionReason,
    SubscriptionState,
)


class MySubscriptionRead(BaseModel):
    """The requesting user's subscription to one resource."""

    resource_type: NotificationResourceType
    resource_id: uuid.UUID
    state: SubscriptionState | None = Field(
        default=None,
        description="Null when the user has neither subscribed nor muted.",
    )
    reason: SubscriptionReason | None = Field(
        default=None, description="Why the subscription exists, when it does."
    )


class MySubscriptionUpdate(BaseModel):
    """Subscribe to, or mute, a resource."""

    model_config = ConfigDict(extra="forbid")

    state: SubscriptionState


class SubscriberRead(BaseModel):
    """A user subscribed to a resource."""

    model_config = ConfigDict(from_attributes=True)

    user_id: uuid.UUID
    reason: SubscriptionReason
    created_at: datetime
