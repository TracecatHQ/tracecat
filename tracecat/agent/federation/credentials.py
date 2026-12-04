"""Workload identity rules for org provider credentials; no network access."""

from __future__ import annotations

from dataclasses import dataclass

from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS, PROVIDER_KEY_CHECKS
from tracecat.agent.exceptions import ProviderFederationSettingsError
from tracecat.agent.provider.service import is_official_provider_base_url
from tracecat.agent.schemas import ProviderAuthMethod


@dataclass(frozen=True, slots=True)
class _FederationFields:
    required: tuple[str, ...]
    static: tuple[str, ...]
    """Static credentials that federation replaces; one is required without it."""
    flag: str | None = None
    """Stored switch for providers whose required IDs static auth also uses."""
    optional: tuple[str, ...] = ()

    @property
    def trigger_field(self) -> str:
        return self.flag or self.required[0]


_AZURE_FIELDS = _FederationFields(
    required=("AZURE_TENANT_ID", "AZURE_CLIENT_ID"),
    static=("AZURE_API_KEY", "AZURE_AD_TOKEN", "AZURE_CLIENT_SECRET"),
    flag="AZURE_USE_WORKLOAD_IDENTITY",
)
_FEDERATION_FIELDS: dict[str, _FederationFields] = {
    "openai": _FederationFields(
        required=("OPENAI_IDENTITY_PROVIDER_ID", "OPENAI_SERVICE_ACCOUNT_ID"),
        static=("OPENAI_API_KEY",),
    ),
    "anthropic": _FederationFields(
        required=(
            "ANTHROPIC_ORGANIZATION_ID",
            "ANTHROPIC_FEDERATION_RULE_ID",
            "ANTHROPIC_SERVICE_ACCOUNT_ID",
        ),
        static=("ANTHROPIC_API_KEY",),
        optional=("ANTHROPIC_WORKSPACE_ID",),
    ),
    "azure_openai": _AZURE_FIELDS,
    "azure_ai": _AZURE_FIELDS,
}


def _label(provider: str) -> str:
    return PROVIDER_CREDENTIAL_CONFIGS[provider].label


def supports_workload_identity(provider: str) -> bool:
    """Return whether the provider's org credentials can use workload identity."""
    return provider in _FEDERATION_FIELDS


def _require_federation_fields(provider: str) -> _FederationFields:
    if (fields := _FEDERATION_FIELDS.get(provider)) is None:
        raise ProviderFederationSettingsError(
            f"{provider} does not support workload identity.", field=""
        )
    return fields


def uses_workload_identity(provider: str, credentials: dict[str, str]) -> bool:
    """Return whether the stored credentials opt into workload identity."""
    if (fields := _FEDERATION_FIELDS.get(provider)) is None:
        return False
    if fields.flag is not None:
        return credentials.get(fields.flag) == "true"
    return any(credentials.get(key) for key in fields.required)


def field_auth_method(provider: str, key: str) -> ProviderAuthMethod | None:
    """Return the auth method a credential field belongs to; None when shared."""
    if (fields := _FEDERATION_FIELDS.get(provider)) is None:
        return None
    # Base URLs stay shared so a federated save still hits the official-host check.
    if key in fields.static:
        return "api_key"
    if fields.flag is None and key in (*fields.required, *fields.optional):
        return "workload_identity"
    return None


def ensure_federated_base_url(provider: str, base_url: str | None) -> None:
    """Federated tokens are only ever sent to the provider's own API host.

    Raises:
        ProviderFederationSettingsError: ``base_url`` is not an official host.
    """
    check = PROVIDER_KEY_CHECKS.get(provider)
    if check is None or check.base_url_field is None or not base_url:
        return
    if not is_official_provider_base_url(provider, base_url):
        raise ProviderFederationSettingsError(
            f"{_label(provider)} workload identity requires the provider's "
            "official base URL.",
            field=check.base_url_field,
        )


def validate_federation_settings(provider: str, credentials: dict[str, str]) -> None:
    """Reject credentials that do not fully and exclusively use workload identity.

    Raises:
        ProviderFederationSettingsError: Naming the first offending field.
    """
    fields = _require_federation_fields(provider)
    if not uses_workload_identity(provider, credentials):
        raise ProviderFederationSettingsError(
            f"{_label(provider)} credentials do not use workload identity.",
            field=fields.trigger_field,
        )
    _validate_federation_fields(provider, fields, credentials)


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


def parse_federation_settings(
    provider: str, credentials: dict[str, str]
) -> FederationSettings:
    """Validate stored credentials and return the provider's typed settings.

    Raises:
        ProviderFederationSettingsError: Naming the first offending field.
    """
    validate_federation_settings(provider, credentials)
    match provider:
        case "openai":
            return OpenAIFederation(
                identity_provider_id=credentials["OPENAI_IDENTITY_PROVIDER_ID"],
                service_account_id=credentials["OPENAI_SERVICE_ACCOUNT_ID"],
            )
        case "anthropic":
            return AnthropicFederation(
                organization_id=credentials["ANTHROPIC_ORGANIZATION_ID"],
                federation_rule_id=credentials["ANTHROPIC_FEDERATION_RULE_ID"],
                service_account_id=credentials["ANTHROPIC_SERVICE_ACCOUNT_ID"],
                workspace_id=credentials.get("ANTHROPIC_WORKSPACE_ID") or None,
            )
        case "azure_openai" | "azure_ai":
            return AzureFederation(
                tenant_id=credentials["AZURE_TENANT_ID"],
                client_id=credentials["AZURE_CLIENT_ID"],
            )
        case _:
            raise ProviderFederationSettingsError(
                f"{provider} does not support workload identity.", field=""
            )


def _validate_federation_fields(
    provider: str, fields: _FederationFields, credentials: dict[str, str]
) -> None:
    label = _label(provider)
    # A stored static credential must never silently win over federation.
    if present := [key for key in fields.static if credentials.get(key)]:
        raise ProviderFederationSettingsError(
            f"{label} workload identity cannot be combined with {', '.join(present)}.",
            field=present[0],
        )
    if missing := [key for key in fields.required if not credentials.get(key)]:
        raise ProviderFederationSettingsError(
            f"{label} workload identity requires {', '.join(missing)}.",
            field=missing[0],
        )
    if (check := PROVIDER_KEY_CHECKS.get(provider)) is not None:
        ensure_federated_base_url(provider, credentials.get(check.base_url_field or ""))


def validate_credential_settings(
    provider: str, auth_method: ProviderAuthMethod, credentials: dict[str, str]
) -> None:
    """Save-time rule: the chosen method's credentials are complete.

    Raises:
        ProviderFederationSettingsError: Naming the first offending field.
    """
    if (fields := _FEDERATION_FIELDS.get(provider)) is None:
        return
    if auth_method == "workload_identity":
        _validate_federation_fields(provider, fields, credentials)
    elif not any(credentials.get(key) for key in fields.static):
        alternatives = (
            "an API key, Entra token, or client secret" if fields.flag else "an API key"
        )
        raise ProviderFederationSettingsError(
            f"{_label(provider)} requires {alternatives}.", field=fields.static[0]
        )


def reject_workspace_federation(provider: str, credentials: dict[str, str]) -> None:
    """Workload identity is org-only; workspace secrets never mint tokens.

    Raises:
        ProviderFederationSettingsError: The workspace secret opts into it.
    """
    if uses_workload_identity(provider, credentials):
        raise ProviderFederationSettingsError(
            f"{_label(provider)} workload identity is only supported on "
            "organization credentials.",
            field=_FEDERATION_FIELDS[provider].trigger_field,
        )


def static_credential_fields(provider: str) -> tuple[str, ...]:
    """Return the static credentials that workload identity replaces."""
    fields = _FEDERATION_FIELDS.get(provider)
    return fields.static if fields is not None else ()


def stored_auth_method(
    provider: str, credentials: dict[str, str]
) -> ProviderAuthMethod | None:
    """Return the method stored credentials use, or None without workload identity."""
    if not supports_workload_identity(provider):
        return None
    if uses_workload_identity(provider, credentials):
        return "workload_identity"
    return "api_key"


def apply_auth_method(
    provider: str, auth_method: ProviderAuthMethod, credentials: dict[str, str]
) -> dict[str, str]:
    """Keep only fields of ``auth_method`` or shared ones; the flag follows it.

    Raises:
        ProviderFederationSettingsError: Workload identity on a provider without it.
    """
    if auth_method == "api_key" and not supports_workload_identity(provider):
        return credentials
    fields = _require_federation_fields(provider)
    kept = {
        key: value
        for key, value in credentials.items()
        if field_auth_method(provider, key) in (None, auth_method)
    }
    if fields.flag is not None:
        kept[fields.flag] = "true" if auth_method == "workload_identity" else "false"
    return kept
