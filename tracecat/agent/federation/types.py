"""Domain value types for provider workload identity federation."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class OpenAIFederation:
    identity_provider_id: str
    service_account_id: str


@dataclass(frozen=True, slots=True)
class AnthropicFederation:
    organization_id: str
    federation_rule_id: str
    service_account_id: str
    workspace_id: str | None


@dataclass(frozen=True, slots=True)
class AzureFederation:
    tenant_id: str
    client_id: str


type FederationSettings = OpenAIFederation | AnthropicFederation | AzureFederation


@dataclass(frozen=True, slots=True)
class ExchangedToken:
    """Short-lived provider access token and its reported lifetime in seconds."""

    token: str = field(repr=False)
    expires_in: int | None = None


@dataclass(frozen=True, slots=True)
class FederatedCredentialsResult:
    """Exchanged token fields and reported lifetime returned to the gateway."""

    credentials: dict[str, str] = field(repr=False)
    expires_in: int | None = None
