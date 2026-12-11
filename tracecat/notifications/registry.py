"""Code registry of notification types.

A notification type declares its payload, the resource it is about, who
receives it, and how to turn the payload into a title, body and link. Fan-out
looks a queued notification's type up here by its key.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from typing import Any, ClassVar

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.notifications.types import Audience, Rendered, ResourceRef

TITLE_MAX_LENGTH = 255
BODY_MAX_LENGTH = 2000
LINK_MAX_LENGTH = 2048


class NotificationType[P: BaseModel](ABC):
    """One kind of notification.

    Subclasses set ``key`` (for example ``case.comment_created``) and
    ``payload_model``, and implement the three methods.
    """

    key: ClassVar[str]
    payload_model: type[P]
    default_enabled: ClassVar[bool] = True
    """Whether users receive this type before they change their preferences."""

    @abstractmethod
    def resource(self, payload: P) -> ResourceRef | None:
        """The resource the notification is about, if any."""

    @abstractmethod
    def audiences(self, payload: P) -> list[Audience]:
        """Who receives the notification, before filtering."""

    @abstractmethod
    async def render(
        self, session: AsyncSession, workspace_id: uuid.UUID, payload: P
    ) -> Rendered:
        """The notification's text. Runs once per event, at fan-out."""


type AnyNotificationType = NotificationType[Any]
"""A notification type with any payload model.

The payload model appears only in method parameters, so a concrete type such
as ``NotificationType[CommentPayload]`` is not a ``NotificationType[BaseModel]``.
The registry holds mixed types; fan-out validates each payload against its
type's own ``payload_model`` before calling it.
"""

_TYPES: dict[str, AnyNotificationType] = {}


def register(notification_type: AnyNotificationType) -> None:
    """Add a notification type. Raises if its key is already registered."""
    key = notification_type.key
    if key in _TYPES and _TYPES[key] is not notification_type:
        raise ValueError(f"Notification type {key!r} is already registered")
    _TYPES[key] = notification_type


def get_type(key: str) -> AnyNotificationType | None:
    """Look a notification type up by key."""
    return _TYPES.get(key)


def registered_types() -> list[AnyNotificationType]:
    """Every registered notification type, in registration order."""
    return list(_TYPES.values())


class UnknownNotificationTypeError(Exception):
    """No notification type is registered under the key."""


class InvalidNotificationPayloadError(Exception):
    """The payload does not match its notification type."""


def parse_payload(
    type_key: str, raw: dict[str, object]
) -> tuple[AnyNotificationType, BaseModel]:
    """Look a type up and validate a stored payload against it.

    Raises:
        UnknownNotificationTypeError: No type has this key.
        InvalidNotificationPayloadError: The payload does not match the type.
    """
    notification_type = get_type(type_key)
    if notification_type is None:
        raise UnknownNotificationTypeError(f"Unknown notification type {type_key!r}")
    try:
        payload = notification_type.payload_model.model_validate(raw)
    except ValidationError as e:
        raise InvalidNotificationPayloadError(
            f"Invalid payload for notification type {type_key!r}: "
            f"{e.error_count()} errors"
        ) from e
    return notification_type, payload
