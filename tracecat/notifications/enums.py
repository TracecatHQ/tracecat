"""Enums for notifications and resource subscriptions."""

from enum import StrEnum


class NotificationResourceType(StrEnum):
    """A kind of resource that users can subscribe to."""

    CASE = "case"
    WORKFLOW = "workflow"
    AGENT_PRESET = "agent_preset"


class SubscriptionState(StrEnum):
    """Whether a user follows a resource or has muted it."""

    SUBSCRIBED = "subscribed"
    MUTED = "muted"
    """The user opted out. Auto-join never turns a muted row back on."""


class SubscriptionReason(StrEnum):
    """Why a subscription row exists."""

    CREATOR = "creator"
    ASSIGNEE = "assignee"
    COMMENTER = "commenter"
    OWNER = "owner"
    MANUAL = "manual"
    """The user clicked Subscribe."""


class NotificationChannel(StrEnum):
    """Where a notification is delivered."""

    IN_APP = "in_app"
