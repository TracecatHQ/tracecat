"""Contract between the LLM gateway and the API's federated credential route."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, Field

FEDERATED_CREDENTIALS_PATH = "/internal/llm-federation/credentials"


class FederatedCredentialsRequest(BaseModel):
    provider: str
    catalog_id: uuid.UUID


class FederatedCredentialsResponse(BaseModel):
    credentials: dict[str, str]
    """Exchanged token fields to merge over the stored credentials."""
    expires_in: int | None = Field(default=None)
    """Token lifetime in seconds reported by the provider, when available."""


class FederatedSettingsErrorDetail(BaseModel):
    """400 detail: the stored workload identity settings are invalid."""

    message: str
    field: str


class FederatedExchangeErrorDetail(BaseModel):
    """502 detail: the provider refused or failed the token exchange."""

    provider: str
    reason: str
    retryable: bool


class FederatedModelAccessErrorDetail(BaseModel):
    """403 detail: the workspace cannot use the catalog row."""

    kind: Literal["model_not_enabled"]
    message: str


class FederatedCredentialsNotFoundDetail(BaseModel):
    """404 detail: the catalog row or its org credentials do not exist."""

    kind: Literal["credentials_not_found"]
    message: str
