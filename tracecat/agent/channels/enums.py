"""Enums shared across channel bots and channel users."""

from enum import StrEnum


class ChannelBotProvider(StrEnum):
    SLACK = "slack"


class ChannelAccessPolicy(StrEnum):
    """Who may act on an agent through a channel; set per bot, never versioned."""

    LINKED_ONLY = "linked_only"
    """Only linked org members may message, stop, or approve."""
    LINKED_APPROVALS = "linked_approvals"
    """Anyone may message or stop; approving needs a linked member."""
    OPEN = "open"
    """No linking needed."""
