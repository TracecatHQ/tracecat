"""Built-in notification types.

Import this module wherever notifications are queued or fanned out, so every
built-in type is registered in that process. Product features add their
types here.
"""

from __future__ import annotations

import uuid
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.notifications.registry import (
    BODY_MAX_LENGTH,
    LINK_MAX_LENGTH,
    TITLE_MAX_LENGTH,
    NotificationType,
    is_app_link,
    register,
)
from tracecat.notifications.types import (
    Audience,
    Rendered,
    UsersAudience,
    WorkspaceAudience,
)

MAX_MESSAGE_RECIPIENTS = 1000


class MessagePayload(BaseModel):
    """A free-form message from a person, agent or workflow.

    It goes either to named users or to every member of the workspace.
    """

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=TITLE_MAX_LENGTH)
    body: str | None = Field(default=None, max_length=BODY_MAX_LENGTH)
    link: str | None = Field(
        default=None,
        max_length=LINK_MAX_LENGTH,
        description=(
            "A Tracecat page path under /workspaces/ or /organization/, "
            "such as /workspaces/{id}/cases/{id}."
        ),
    )
    user_ids: list[uuid.UUID] = Field(
        default_factory=list, max_length=MAX_MESSAGE_RECIPIENTS
    )
    to_workspace: bool = Field(
        default=False, description="Send to every member of the workspace."
    )

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, title: str) -> str:
        if not title.strip():
            raise ValueError("title must not be blank")
        return title

    @field_validator("link")
    @classmethod
    def _link_in_app(cls, link: str | None) -> str | None:
        if link is not None and not is_app_link(link):
            raise ValueError(
                "link must be a Tracecat page path under /workspaces/ or "
                "/organization/, for example /workspaces/<id>/cases"
            )
        return link

    @model_validator(mode="after")
    def _one_audience(self) -> Self:
        if self.to_workspace == bool(self.user_ids):
            raise ValueError("Set either user_ids or to_workspace, not both")
        return self


class MessageType(NotificationType[MessagePayload]):
    """The ``message`` type: title, body and link as the sender wrote them."""

    key = "message"
    payload_model = MessagePayload

    def resource(self, payload: MessagePayload) -> None:
        del payload

    def audiences(self, payload: MessagePayload) -> list[Audience]:
        if payload.to_workspace:
            return [WorkspaceAudience()]
        return [UsersAudience(user_ids=tuple(dict.fromkeys(payload.user_ids)))]

    async def render(
        self, session: AsyncSession, workspace_id: uuid.UUID, payload: MessagePayload
    ) -> Rendered:
        del session, workspace_id
        return Rendered(title=payload.title, body=payload.body, link=payload.link)


MESSAGE = MessageType()
register(MESSAGE)
