"""Domain types for notifications and resource subscriptions."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from tracecat.auth.types import Role
from tracecat.change_sets.actors import current_provenance, resolve_actor_identity
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.contexts import ctx_agent_session_id
from tracecat.notifications.enums import NotificationResourceType

MAX_MESSAGE_RECIPIENTS = 1000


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


class SubscribersAudience(BaseModel):
    """Everyone subscribed to the notification's resource, except who muted it.

    The resource comes from the notification type, so a type with this
    audience must name one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["subscribers"] = Field(default="subscribers")


class UsersAudience(BaseModel):
    """Named users. They are direct targets: mute does not apply to them."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["users"] = Field(default="users")
    user_ids: tuple[uuid.UUID, ...] = Field(
        min_length=1, max_length=MAX_MESSAGE_RECIPIENTS
    )


class WorkspaceAudience(BaseModel):
    """Every current member of the workspace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["workspace"] = Field(default="workspace")


type Audience = Annotated[
    SubscribersAudience | UsersAudience | WorkspaceAudience,
    Field(discriminator="kind"),
]


@dataclass(frozen=True, slots=True)
class Rendered:
    """A notification's text, rendered once at fan-out."""

    title: str
    body: str | None = None
    link: str | None = None
