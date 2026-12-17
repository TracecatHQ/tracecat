"""Contract between the LLM gateway and the API's federated credential route."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, Field

FEDERATED_CREDENTIALS_PATH = "/internal/workload-identity/credentials"

type FederatedErrorKind = Literal[
    "model_not_enabled",
    "credentials_not_found",
    "invalid_settings",
    "provider_exchange_failed",
    "signing_key_unavailable",
]


class FederatedCredentialsRequest(BaseModel):
    provider: str
    catalog_id: uuid.UUID | None = Field(default=None)
    preset_id: uuid.UUID | None = Field(default=None)
    """Preset whose bound key the run uses; resolves as the gateway did."""


class FederatedCredentialsResponse(BaseModel):
    credentials: dict[str, str] = Field(repr=False)
    """Exchanged token fields to merge over the stored credentials."""
    expires_in: int | None = Field(default=None)
    """Token lifetime in seconds reported by the provider, when available."""


class FederatedErrorDetail(BaseModel):
    """Unified structured error body for the internal federation route."""

    kind: FederatedErrorKind
    message: str
    field: str = Field(default="")
    provider: str | None = Field(default=None)
    retryable: bool = Field(default=False)
