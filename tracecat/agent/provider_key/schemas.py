"""Schemas for named LLM provider keys and their bindings."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from tracecat.agent.provider_key.enums import ProviderKeyAuthMethod


class AgentProviderKeyCreate(BaseModel):
    """Create a named provider key."""

    provider: str = Field(..., min_length=1, max_length=100)
    name: str = Field(..., min_length=1, max_length=255)
    auth_method: ProviderKeyAuthMethod = Field(
        default=ProviderKeyAuthMethod.API_KEY,
        description=(
            "workload_identity stores the provider's federation settings instead"
            " of a secret. Only providers that support workload identity accept it."
        ),
    )
    credentials: dict[str, SecretStr] = Field(
        ...,
        description="Values keyed by the provider's credential field keys. Write-only.",
    )


class AgentProviderKeyUpdate(BaseModel):
    """Rename a provider key or replace its values in place."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    auth_method: ProviderKeyAuthMethod | None = Field(
        default=None,
        description="Switch the key's auth method. Requires credentials for that method.",
    )
    credentials: dict[str, SecretStr] | None = Field(
        default=None,
        description=(
            "The full set of credential fields to store. A blank value keeps the"
            " stored value; omitted fields are removed. Write-only."
        ),
    )


class AgentProviderKeyWorkloadIdentityRead(BaseModel):
    """What the provider's trust rule for a workload identity key must match."""

    issuer_url: str
    subject: str


class AgentProviderKeyRead(BaseModel):
    """A provider key without its values."""

    id: UUID
    provider: str
    name: str
    auth_method: ProviderKeyAuthMethod
    credential_keys: list[str] = Field(
        ..., description="Names of the stored credential fields."
    )
    is_corrupted: bool = Field(
        default=False,
        description="The stored values cannot be decrypted. Re-enter every value to repair.",
    )
    workload_identity: AgentProviderKeyWorkloadIdentityRead | None = Field(
        default=None,
        description="Set for workload identity keys.",
    )
    created_at: datetime
    updated_at: datetime


class AgentProviderKeyBindingCreate(BaseModel):
    """Bind a provider key to a workspace, or to one agent preset in it."""

    key_id: UUID
    workspace_id: UUID = Field(
        ..., description="The workspace to bind, or the preset's workspace."
    )
    preset_id: UUID | None = Field(
        default=None,
        description="Bind to this agent preset instead of the whole workspace.",
    )


class AgentProviderKeyBindingRead(BaseModel):
    """A provider key's binding to a workspace, or to one agent preset in it."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    key_id: UUID
    provider: str
    preset_id: UUID | None
    workspace_id: UUID = Field(
        ..., description="The bound workspace, or the bound preset's workspace."
    )
    created_at: datetime


class AgentProviderKeyWorkspaceFallbackRead(BaseModel):
    """Whether a workspace may use the organization's default provider credentials."""

    workspace_id: UUID
    allow_default_provider_credentials: bool = Field(
        ...,
        description=(
            "Whether agents in the workspace may use the organization's default"
            " provider credentials when no preset or workspace key is bound."
        ),
    )


class AgentProviderKeyWorkspaceFallbackUpdate(BaseModel):
    """Set whether a workspace may use the organization's default provider credentials."""

    allow_default_provider_credentials: bool
