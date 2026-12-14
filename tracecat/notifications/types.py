"""Domain types for notifications and resource subscriptions."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from tracecat.auth.types import Role
from tracecat.change_sets.actors import current_provenance, resolve_actor_identity
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.contexts import ctx_agent_session_id
from tracecat.notifications.enums import NotificationResourceType


@dataclass(frozen=True, slots=True)
class ResourceRef:
    """A polymorphic pointer to one resource in a workspace."""

    resource_type: NotificationResourceType
    resource_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class Actor:
    """Who caused a notification, using the change-set actor model.

    Workflows and MCP clients are not actors; they are how an actor acted
    (``via``). Only a ``user`` actor is left out of the recipients: an agent
    acting for a user can still notify that user. The rules live in
    ``tracecat.change_sets.actors``.
    """

    type: ChangeActorType
    id: uuid.UUID | None = None
    via: ChangeVia | None = None

    @classmethod
    def system(cls) -> Actor:
        """Tracecat itself, for background jobs with no person behind them."""
        return cls(type=ChangeActorType.SYSTEM)

    @classmethod
    def from_role(cls, role: Role | None) -> Actor:
        """Resolve the actor of the current request, as change sets do."""
        identity = resolve_actor_identity(
            role,
            provenance=current_provenance(role),
            agent_session_id=ctx_agent_session_id.get(),
        )
        return cls(type=identity.type, id=identity.id, via=identity.via)

    @property
    def user_id(self) -> uuid.UUID | None:
        """The user to leave out of the recipients, when the actor is one."""
        return self.id if self.type == ChangeActorType.USER else None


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
