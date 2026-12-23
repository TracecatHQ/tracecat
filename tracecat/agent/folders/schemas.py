"""Pydantic schemas for agent folder resources."""

import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, TypeAdapter, model_validator

from tracecat.agent.preset.schemas import (
    INHERITED_MODEL_SENTINEL,
    AgentPresetToolSummary,
    is_inherited_model,
)
from tracecat.core.schemas import Schema
from tracecat.tags.schemas import TagRead


class AgentFolderRead(Schema):
    id: uuid.UUID
    name: str
    path: str
    workspace_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


class AgentFolderCreate(BaseModel):
    name: str
    parent_path: str = "/"


class AgentFolderUpdate(BaseModel):
    name: str | None = None


class AgentFolderMove(BaseModel):
    new_parent_path: str | None = None


class AgentFolderDelete(BaseModel):
    recursive: bool = False


class AgentFolderDirectoryItem(AgentFolderRead):
    type: Literal["folder"]
    num_items: int
    """Direct children: subfolders plus agent presets."""
    num_agents: int
    """Agent presets anywhere under the folder, at any depth."""


class AgentPresetDirectoryItem(BaseModel):
    """Agent preset as a directory item."""

    type: Literal["preset"]
    id: uuid.UUID
    name: str
    slug: str
    description: str | None
    use_in_chat: bool = Field(default=False)
    inherit_default_model: bool = Field(default=False)
    model_provider: str | None = None
    model_name: str | None = None
    folder_id: uuid.UUID | None
    tags: list[TagRead]
    tool_summary: AgentPresetToolSummary = Field(default_factory=AgentPresetToolSummary)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def normalize_inherited_model_fields(self) -> Self:
        # Derived from the stored sentinel pair; never raises.
        if self.inherit_default_model or is_inherited_model(
            self.model_name, self.model_provider
        ):
            self.inherit_default_model = True
            self.model_name = None
            self.model_provider = None
        elif (
            self.model_name == INHERITED_MODEL_SENTINEL
            or self.model_provider == INHERITED_MODEL_SENTINEL
        ):
            self.model_name = None
            self.model_provider = None
        return self


DirectoryItem = Annotated[
    AgentPresetDirectoryItem | AgentFolderDirectoryItem,
    Field(discriminator="type"),
]
DirectoryItemAdapter: TypeAdapter[DirectoryItem] = TypeAdapter(DirectoryItem)
