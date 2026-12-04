"""Workload identity rules for org provider credentials; no network access."""

from __future__ import annotations

from dataclasses import dataclass

from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS, PROVIDER_KEY_CHECKS
from tracecat.agent.exceptions import ProviderFederationSettingsError
from tracecat.agent.gateway_providers import parse_passthrough_flag
from tracecat.agent.provider.service import is_official_provider_base_url


@dataclass(frozen=True, slots=True)
class _FederationFields:
    required: tuple[str, ...]
    static: tuple[str, ...]
    """Static credentials that federation replaces; one is required without it."""
    flag: str | None = None
    """Boolean field that turns federation on; otherwise any required field does."""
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


def uses_workload_identity(provider: str, credentials: dict[str, str]) -> bool:
    """Return whether the stored credentials opt into workload identity."""
    if (fields := _FEDERATION_FIELDS.get(provider)) is None:
        return False
    if fields.flag is not None:
        return parse_passthrough_flag(credentials.get(fields.flag))
    return any(credentials.get(key) for key in fields.required)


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
    if (fields := _FEDERATION_FIELDS.get(provider)) is None:
        raise ProviderFederationSettingsError(
            f"{provider} does not support workload identity.", field=""
        )
    label = _label(provider)
    if not uses_workload_identity(provider, credentials):
        raise ProviderFederationSettingsError(
            f"{label} credentials do not use workload identity.",
            field=fields.trigger_field,
        )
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


def validate_credential_settings(provider: str, credentials: dict[str, str]) -> None:
    """Save-time rule: a static credential or complete workload identity settings.

    Raises:
        ProviderFederationSettingsError: Naming the first offending field.
    """
    if (fields := _FEDERATION_FIELDS.get(provider)) is None:
        return
    if uses_workload_identity(provider, credentials):
        validate_federation_settings(provider, credentials)
    elif not any(credentials.get(key) for key in fields.static):
        alternatives = "an API key, client secret," if fields.flag else "an API key"
        raise ProviderFederationSettingsError(
            f"{_label(provider)} requires {alternatives} or workload identity.",
            field=fields.flag or fields.static[0],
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


def keep_unchanged_federation_flag(
    provider: str, submitted: dict[str, str]
) -> dict[str, str]:
    """Treat an off flag without a static credential as unchanged.

    The credentials dialog cannot show the stored flag, so it always submits off.
    """
    fields = _FEDERATION_FIELDS.get(provider)
    if (
        fields is None
        or fields.flag is None
        or parse_passthrough_flag(submitted.get(fields.flag))
        or any(submitted.get(key) for key in fields.static)
    ):
        return submitted
    return {**submitted, fields.flag: ""}


def drop_replaced_credentials(
    provider: str, merged: dict[str, str], submitted: dict[str, str]
) -> dict[str, str]:
    """Drop stored fields of the auth method an update switches away from.

    The credentials dialog cannot blank stored fields, so the stored static keys
    (switching to federation) or federation fields (switching to a static key)
    are removed instead of tripping the conflict check.
    """
    fields = _FEDERATION_FIELDS.get(provider)
    if fields is None or not uses_workload_identity(provider, merged):
        return merged
    federation = (*fields.required, *fields.optional)
    # Flag-less providers switch back by submitting only a static key.
    switching_back = (
        fields.flag is None
        and any(submitted.get(key) for key in fields.static)
        and not any(submitted.get(key) for key in federation)
    )
    replaced = federation if switching_back else fields.static
    return {
        key: value
        for key, value in merged.items()
        if key not in replaced or submitted.get(key)
    }
