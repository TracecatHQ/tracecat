"""Channel shapes the session API embeds."""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field

from tracecat.agent.channels.enums import ChannelBotProvider


class SessionChannelThread(BaseModel):
    """The provider channel a session's linked thread is in."""

    bot_id: uuid.UUID = Field(..., description="Channel bot the thread is linked on")
    provider: ChannelBotProvider = Field(..., description="The bot's provider")
    provider_channel_id: str = Field(..., description="The provider's channel ID")
    provider_bot_user_id: str | None = Field(
        default=None, description="The bot's own provider user ID, as mentions name it"
    )
    thread_url: str | None = Field(
        default=None,
        description="Link that opens the thread in the provider, when one can be built",
    )
