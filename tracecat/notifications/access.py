"""Who a notification request acts for."""

from __future__ import annotations

from tracecat.auth.types import Role
from tracecat.exceptions import TracecatAuthorizationError
from tracecat.identifiers import UserID


def require_user_id(role: Role) -> UserID:
    """The user a request acts for.

    Subscriptions, inboxes and preferences belong to a person, so service and
    executor roles without a user are refused.

    Raises:
        TracecatAuthorizationError: The role has no user.
    """
    if role.user_id is None:
        raise TracecatAuthorizationError("This operation needs a user")
    return role.user_id
