"""Single provider registry, validation gate, and exchange dispatch for WIF."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Literal, overload

import httpx

from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS, PROVIDER_KEY_CHECKS
from tracecat.agent.exceptions import ProviderFederationSettingsError
from tracecat.agent.federation.exchange import (
    ANTHROPIC_AUDIENCE,
    AZURE_AUDIENCE,
    OPENAI_AUDIENCE,
    exchange_anthropic,
    exchange_azure,
    exchange_openai,
)
from tracecat.agent.federation.issuer import mint_assertion
from tracecat.agent.federation.schemas import FederatedCredentialsResponse
from tracecat.agent.federation.types import (
    AnthropicFederation,
    AzureFederation,
    ExchangedToken,
    FederationSettings,
    OpenAIFederation,
)
from tracecat.agent.schemas import JwksPasteFormat, ProviderAuthMethod
from tracecat.identifiers import OrganizationID, WorkspaceID

_AZURE_REGISTRATION_HINT = (
    "In Microsoft Entra, open your app registration › Certificates & secrets › "
    "Federated credentials and add an Other issuer credential with these values."
)


@dataclass(frozen=True, slots=True)
class FederatedProviderSpec[S: FederationSettings]:
    """Complete workload identity definition for one LLM provider."""

    required_fields: tuple[str, ...]
    static_fields: tuple[str, ...]
    audience: str
    token_field: str
    parse_settings: Callable[[Mapping[str, str]], S]
    exchange: Callable[[S, str], Awaitable[ExchangedToken]]
    jwks_paste_format: JwksPasteFormat
    registration_hint: str
    flag_field: str | None = None
    optional_fields: tuple[str, ...] = ()

    @property
    def trigger_field(self) -> str:
        return self.flag_field or self.required_fields[0]

    def is_opted_in(self, credentials: Mapping[str, str]) -> bool:
        """Return whether ``credentials`` carry the provider's WIF trigger."""
        if self.flag_field is not None:
            return credentials.get(self.flag_field) == "true"
        return any(credentials.get(key) for key in self.required_fields)

    def field_auth_method(self, key: str) -> ProviderAuthMethod | None:
        """Return the auth method ``key`` belongs to, or None when shared."""
        if key in self.static_fields:
            return "api_key"
        if self.flag_field is None and key in (
            *self.required_fields,
            *self.optional_fields,
        ):
            return "workload_identity"
        return None

    def validate_and_parse(self, provider: str, credentials: Mapping[str, str]) -> S:
        """Validate credentials and parse them into ``S`` once."""
        label = _label(provider)
        # A stored static credential must never silently win over federation.
        if present := [key for key in self.static_fields if credentials.get(key)]:
            raise ProviderFederationSettingsError(
                f"{label} workload identity cannot be combined with {', '.join(present)}.",
                field=present[0],
            )
        if missing := [key for key in self.required_fields if not credentials.get(key)]:
            raise ProviderFederationSettingsError(
                f"{label} workload identity requires {', '.join(missing)}.",
                field=missing[0],
            )
        return self.parse_settings(credentials)

    def require_opted_in_and_parse(
        self, provider: str, credentials: Mapping[str, str]
    ) -> S:
        """Single runtime gate: require opt-in, validate, and parse into ``S``."""
        if not self.is_opted_in(credentials):
            raise ProviderFederationSettingsError(
                f"{_label(provider)} credentials do not use workload identity.",
                field=self.trigger_field,
            )
        return self.validate_and_parse(provider, credentials)

    async def resolve(
        self,
        provider: str,
        credentials: Mapping[str, str],
        *,
        organization_id: OrganizationID,
        workspace_id: WorkspaceID | None,
    ) -> FederatedCredentialsResponse:
        """Validate once, mint an RS256 assertion, and exchange it for a token."""
        settings = self.require_opted_in_and_parse(provider, credentials)
        assertion = await mint_assertion(
            organization_id=organization_id,
            workspace_id=workspace_id,
            audience=self.audience,
        )
        exchanged = await self.exchange(settings, assertion)
        return FederatedCredentialsResponse(
            credentials={self.token_field: exchanged.token},
            expires_in=exchanged.expires_in,
        )


type AnyFederatedProviderSpec = (
    FederatedProviderSpec[OpenAIFederation]
    | FederatedProviderSpec[AnthropicFederation]
    | FederatedProviderSpec[AzureFederation]
)


def _parse_openai(credentials: Mapping[str, str]) -> OpenAIFederation:
    return OpenAIFederation(
        identity_provider_id=credentials["OPENAI_IDENTITY_PROVIDER_ID"],
        service_account_id=credentials["OPENAI_SERVICE_ACCOUNT_ID"],
    )


def _parse_anthropic(credentials: Mapping[str, str]) -> AnthropicFederation:
    return AnthropicFederation(
        organization_id=credentials["ANTHROPIC_ORGANIZATION_ID"],
        federation_rule_id=credentials["ANTHROPIC_FEDERATION_RULE_ID"],
        service_account_id=credentials["ANTHROPIC_SERVICE_ACCOUNT_ID"],
        workspace_id=credentials.get("ANTHROPIC_WORKSPACE_ID") or None,
    )


def _parse_azure(credentials: Mapping[str, str]) -> AzureFederation:
    return AzureFederation(
        tenant_id=credentials["AZURE_TENANT_ID"],
        client_id=credentials["AZURE_CLIENT_ID"],
    )


_AZURE_SPEC = FederatedProviderSpec(
    required_fields=("AZURE_TENANT_ID", "AZURE_CLIENT_ID"),
    static_fields=("AZURE_API_KEY", "AZURE_AD_TOKEN", "AZURE_CLIENT_SECRET"),
    flag_field="AZURE_USE_WORKLOAD_IDENTITY",
    audience=AZURE_AUDIENCE,
    token_field="AZURE_AD_TOKEN",
    parse_settings=_parse_azure,
    exchange=exchange_azure,
    jwks_paste_format="document",
    registration_hint=_AZURE_REGISTRATION_HINT,
)

FEDERATED_PROVIDERS: dict[str, AnyFederatedProviderSpec] = {
    "openai": FederatedProviderSpec(
        required_fields=("OPENAI_IDENTITY_PROVIDER_ID", "OPENAI_SERVICE_ACCOUNT_ID"),
        static_fields=("OPENAI_API_KEY",),
        audience=OPENAI_AUDIENCE,
        token_field="OPENAI_API_KEY",
        parse_settings=_parse_openai,
        exchange=exchange_openai,
        jwks_paste_format="document",
        registration_hint=(
            "In your OpenAI organization settings, add an identity provider for this "
            "issuer and grant a service account to the subject."
        ),
    ),
    "anthropic": FederatedProviderSpec(
        required_fields=(
            "ANTHROPIC_ORGANIZATION_ID",
            "ANTHROPIC_FEDERATION_RULE_ID",
            "ANTHROPIC_SERVICE_ACCOUNT_ID",
        ),
        static_fields=("ANTHROPIC_API_KEY",),
        optional_fields=("ANTHROPIC_WORKSPACE_ID",),
        audience=ANTHROPIC_AUDIENCE,
        token_field="ANTHROPIC_API_KEY",
        parse_settings=_parse_anthropic,
        exchange=exchange_anthropic,
        jwks_paste_format="keys_array",
        registration_hint=(
            "In the Claude Console, open Settings › Workload identity, add a custom "
            "OIDC issuer, then a federation rule that matches the subject and audience."
        ),
    ),
    "azure_openai": _AZURE_SPEC,
    "azure_ai": _AZURE_SPEC,
}


def _label(provider: str) -> str:
    return PROVIDER_CREDENTIAL_CONFIGS[provider].label


def get_federated_provider(provider: str) -> AnyFederatedProviderSpec | None:
    """Return the provider's federation spec, or None when unsupported."""
    return FEDERATED_PROVIDERS.get(provider)


def require_federated_provider(provider: str) -> AnyFederatedProviderSpec:
    """Return the provider's federation spec, or raise when unsupported."""
    if (spec := FEDERATED_PROVIDERS.get(provider)) is None:
        raise ProviderFederationSettingsError(
            f"{provider} does not support workload identity.", field=""
        )
    return spec


def field_auth_method(provider: str, key: str) -> ProviderAuthMethod | None:
    """Return the auth method a credential field belongs to; None when shared."""
    if (spec := FEDERATED_PROVIDERS.get(provider)) is None:
        return None
    return spec.field_auth_method(key)


def _is_official_provider_base_url(provider: str, base_url: str) -> bool:
    """Return whether ``base_url`` uses HTTPS on the provider's official host."""
    if (check := PROVIDER_KEY_CHECKS.get(provider)) is None:
        return False
    try:
        url = httpx.URL(base_url.strip())
    except httpx.InvalidURL:
        return False
    host = url.host.lower()
    if url.scheme != "https" or url.port is not None or not host:
        return False
    return any(
        host == allowed or (allowed.startswith("*.") and host.endswith(allowed[1:]))
        for allowed in check.official_hosts
    )


def ensure_federated_base_url(provider: str, base_url: str | None) -> None:
    """Federated tokens are only ever sent to the provider's own API host.

    Raises:
        ProviderFederationSettingsError: ``base_url`` is not an official host.
    """
    check = PROVIDER_KEY_CHECKS.get(provider)
    if check is None or check.base_url_field is None or not base_url:
        return
    if not _is_official_provider_base_url(provider, base_url):
        raise ProviderFederationSettingsError(
            f"{_label(provider)} workload identity requires the provider's "
            "official base URL.",
            field=check.base_url_field,
        )


@overload
def parse_federation_settings(
    provider: str,
    credentials: Mapping[str, str],
    *,
    required: Literal[True],
) -> FederationSettings: ...


@overload
def parse_federation_settings(
    provider: str,
    credentials: Mapping[str, str],
    *,
    required: Literal[False] = False,
) -> FederationSettings | None: ...


def parse_federation_settings(
    provider: str,
    credentials: Mapping[str, str],
    *,
    required: bool = False,
) -> FederationSettings | None:
    """Single runtime gate: validate and parse federated settings when opted in.

    Returns ``None`` when ``required`` is False and the provider is unsupported
    or the credentials do not opt into workload identity.
    """
    spec = (
        require_federated_provider(provider)
        if required
        else FEDERATED_PROVIDERS.get(provider)
    )
    if spec is None or (not required and not spec.is_opted_in(credentials)):
        return None
    return spec.require_opted_in_and_parse(provider, credentials)


def prepare_credentials_for_save(
    provider: str,
    auth_method: ProviderAuthMethod,
    credentials: Mapping[str, str],
    *,
    submitted: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Keep the chosen method's fields and validate completeness for saving.

    Pass ``submitted`` only when the caller omitted ``auth_method``; any
    non-empty submitted field belonging exclusively to the opposite auth method
    is rejected instead of silently dropped.
    """
    if auth_method == "api_key" and provider not in FEDERATED_PROVIDERS:
        return dict(credentials)
    spec = require_federated_provider(provider)
    if submitted is not None:
        opposite: ProviderAuthMethod = (
            "api_key" if auth_method == "workload_identity" else "workload_identity"
        )
        for key, value in submitted.items():
            if value and spec.field_auth_method(key) == opposite:
                raise ProviderFederationSettingsError(
                    f"{_label(provider)} uses {auth_method}; pass "
                    f"auth_method='{opposite}' to switch using {key}.",
                    field=key,
                )
    kept = {
        key: value
        for key, value in credentials.items()
        if spec.field_auth_method(key) in (None, auth_method)
    }
    if spec.flag_field is not None:
        kept[spec.flag_field] = (
            "true" if auth_method == "workload_identity" else "false"
        )

    if auth_method == "workload_identity":
        spec.validate_and_parse(provider, kept)
        if (check := PROVIDER_KEY_CHECKS.get(provider)) is not None:
            ensure_federated_base_url(provider, kept.get(check.base_url_field or ""))
    elif not any(kept.get(key) for key in spec.static_fields):
        alternatives = (
            "an API key, Entra token, or client secret"
            if spec.flag_field
            else "an API key"
        )
        raise ProviderFederationSettingsError(
            f"{_label(provider)} requires {alternatives}.",
            field=spec.static_fields[0],
        )
    return kept


def reject_workspace_federation(provider: str, credentials: Mapping[str, str]) -> None:
    """Workload identity is org-only; workspace secrets never mint tokens."""
    if (spec := FEDERATED_PROVIDERS.get(provider)) is not None and spec.is_opted_in(
        credentials
    ):
        raise ProviderFederationSettingsError(
            f"{_label(provider)} workload identity is only supported on "
            "organization credentials.",
            field=spec.trigger_field,
        )


def stored_auth_method(
    provider: str, credentials: Mapping[str, str]
) -> ProviderAuthMethod | None:
    """Return the method stored credentials use, or None when WIF is unsupported."""
    if (spec := FEDERATED_PROVIDERS.get(provider)) is None:
        return None
    return "workload_identity" if spec.is_opted_in(credentials) else "api_key"


async def resolve_federated_credentials(
    provider: str,
    credentials: Mapping[str, str],
    *,
    organization_id: OrganizationID,
    workspace_id: WorkspaceID | None,
) -> FederatedCredentialsResponse:
    """Validate stored settings once, mint an RS256 assertion, and exchange it."""
    spec = require_federated_provider(provider)
    return await spec.resolve(
        provider,
        credentials,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
