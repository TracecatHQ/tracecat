"""Built-in notification types.

Import this module wherever notifications are queued or fanned out, so every
built-in type is registered in that process. Product features add their
types here.
"""

from __future__ import annotations

import re
import uuid
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, raiseload

from tracecat.cases.mentions import render_mentions_as_text
from tracecat.db.models import Case, CaseComment
from tracecat.notifications.enums import NotificationResourceType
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
    ResourceRef,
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
        return [UsersAudience(user_ids=tuple(payload.user_ids))]

    async def render(
        self, session: AsyncSession, workspace_id: uuid.UUID, payload: MessagePayload
    ) -> Rendered:
        del session, workspace_id
        return Rendered(title=payload.title, body=payload.body, link=payload.link)


# Characters the comment editor escapes with a backslash when it saves Markdown.
_MARKDOWN_ESCAPE = re.compile(r"\\([\\`*_\[\]~])")


def _comment_text(content: str) -> str:
    """A comment as inbox text, which is shown as is and not as Markdown.

    Undoes the editor's escaping, so ``file\\_name`` reads ``file_name``. It
    writes only these three entities; ``html.unescape`` would also turn the
    ``&region=`` of a URL into ``®ion=``.
    """
    text = _MARKDOWN_ESCAPE.sub(r"\1", render_mentions_as_text(content))
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


class UserMentionedPayload(BaseModel):
    """People mentioned in one case comment."""

    model_config = ConfigDict(extra="forbid")

    case_id: uuid.UUID
    comment_id: uuid.UUID
    user_ids: list[uuid.UUID] = Field(min_length=1)


class CaseUserMentionedType(NotificationType[UserMentionedPayload]):
    """The ``case.user_mentioned`` type: a case comment mentioned the user.

    The mentioned people are direct targets, so muting the case does not
    silence it. Fan-out drops anyone who can't read the case.
    """

    key = "case.user_mentioned"
    payload_model = UserMentionedPayload

    def resource(self, payload: UserMentionedPayload) -> ResourceRef:
        return ResourceRef(NotificationResourceType.CASE, payload.case_id)

    def audiences(self, payload: UserMentionedPayload) -> list[Audience]:
        return [UsersAudience(user_ids=tuple(payload.user_ids))]

    async def render(
        self,
        session: AsyncSession,
        workspace_id: uuid.UUID,
        payload: UserMentionedPayload,
    ) -> Rendered:
        case = await session.scalar(
            select(Case)
            .options(load_only(Case.id, Case.case_number, Case.summary), raiseload("*"))
            .where(Case.workspace_id == workspace_id, Case.id == payload.case_id)
        )
        if case is None:
            return Rendered(title="Mentioned you in a deleted case")
        # Deleting a comment keeps its row and its text; don't show the text.
        content = await session.scalar(
            select(CaseComment.content).where(
                CaseComment.workspace_id == workspace_id,
                CaseComment.id == payload.comment_id,
                CaseComment.deleted_at.is_(None),
            )
        )
        return Rendered(
            title=f"Mentioned you in {case.short_id}: {case.summary}",
            body=_comment_text(content) if content else None,
            link=f"/workspaces/{workspace_id}/cases/{case.id}?tab=comments",
        )


MESSAGE = MessageType()
register(MESSAGE)
CASE_USER_MENTIONED = CaseUserMentionedType()
register(CASE_USER_MENTIONED)
