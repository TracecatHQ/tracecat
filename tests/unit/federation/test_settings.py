"""Unit tests for federation settings parsing, save rules, URL pinning, and embeddings."""

from __future__ import annotations

import uuid

import pytest
from pydantic import SecretStr

from tests.unit.federation.conftest import (
    ANTHROPIC_FEDERATED,
    AZURE_FEDERATED,
    OPENAI_FEDERATED,
    OPENROUTER_FEDERATED,
)
from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS
from tracecat.agent.exceptions import ProviderFederationSettingsError
from tracecat.agent.federation import credentials as credentials_module
from tracecat.agent.federation.types import (
    AnthropicFederation,
    AzureFederation,
    FederationSettings,
    OpenAIFederation,
    OpenRouterFederation,
)
from tracecat.agent.schemas import ProviderAuthMethod
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.search.embeddings.selection import select_configuration
from tracecat.search.embeddings.types import (
    EmbeddingError,
    EmbeddingErrorCode,
    EmbeddingProvider,
    ProviderConnection,
)
from tracecat.secrets.encryption import encrypt_keyvalues
from tracecat.secrets.schemas import SecretKeyValue


@pytest.mark.parametrize(
    ("provider", "credentials", "expected"),
    [
        ("openai", {"OPENAI_API_KEY": "sk-1"}, None),
        (
            "openai",
            OPENAI_FEDERATED,
            OpenAIFederation(identity_provider_id="idp_1", service_account_id="sa_1"),
        ),
        (
            "anthropic",
            {**ANTHROPIC_FEDERATED, "ANTHROPIC_WORKSPACE_ID": ""},
            AnthropicFederation(
                organization_id="ant-org",
                federation_rule_id="fdrl_1",
                service_account_id="svac_1",
                workspace_id=None,
            ),
        ),
        ("azure_openai", {"AZURE_TENANT_ID": "t", "AZURE_CLIENT_ID": "c"}, None),
        (
            "azure_ai",
            AZURE_FEDERATED,
            AzureFederation(tenant_id="tenant", client_id="client"),
        ),
        ("openrouter", {"OPENROUTER_API_KEY": "sk-or-1"}, None),
        (
            "openrouter",
            {
                "OPENROUTER_FEDERATION_POLICY_ID": (
                    "urn:uuid:4B2F7D1E-8C3A-4E5F-9A6B-1C2D3E4F5A6B"
                )
            },
            OpenRouterFederation(
                federation_policy_id="4b2f7d1e-8c3a-4e5f-9a6b-1c2d3e4f5a6b"
            ),
        ),
        (
            "openrouter",
            OPENROUTER_FEDERATED,
            OpenRouterFederation(
                federation_policy_id="4b2f7d1e-8c3a-4e5f-9a6b-1c2d3e4f5a6b"
            ),
        ),
        ("gemini", {"GEMINI_API_KEY": "k"}, None),
    ],
)
def test_parse_federation_settings_single_runtime_gate(
    provider: str,
    credentials: dict[str, str],
    expected: FederationSettings | None,
) -> None:
    assert (
        credentials_module.parse_federation_settings(provider, credentials) == expected
    )


@pytest.mark.parametrize(
    ("provider", "auth_method", "credentials", "field", "match"),
    [
        (
            "openai",
            "workload_identity",
            {**OPENAI_FEDERATED, "OPENAI_API_KEY": "sk-1"},
            "OPENAI_API_KEY",
            "OpenAI workload identity cannot be combined with OPENAI_API_KEY",
        ),
        (
            "openai",
            "workload_identity",
            {"OPENAI_IDENTITY_PROVIDER_ID": "idp_1"},
            "OPENAI_SERVICE_ACCOUNT_ID",
            "requires OPENAI_SERVICE_ACCOUNT_ID",
        ),
        (
            "openai",
            "workload_identity",
            {},
            "OPENAI_IDENTITY_PROVIDER_ID",
            "requires OPENAI_IDENTITY_PROVIDER_ID, OPENAI_SERVICE_ACCOUNT_ID",
        ),
        (
            "openai",
            "workload_identity",
            {**OPENAI_FEDERATED, "OPENAI_BASE_URL": "https://evil.example/v1"},
            "OPENAI_BASE_URL",
            "official base URL",
        ),
        (
            "anthropic",
            "workload_identity",
            {"ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1"},
            "ANTHROPIC_ORGANIZATION_ID",
            "requires ANTHROPIC_ORGANIZATION_ID, ANTHROPIC_SERVICE_ACCOUNT_ID",
        ),
        (
            "anthropic",
            "workload_identity",
            {**ANTHROPIC_FEDERATED, "ANTHROPIC_BASE_URL": "https://proxy.example.com"},
            "ANTHROPIC_BASE_URL",
            "official base URL",
        ),
        (
            "azure_openai",
            "workload_identity",
            {"AZURE_USE_WORKLOAD_IDENTITY": "true", "AZURE_CLIENT_ID": "client"},
            "AZURE_TENANT_ID",
            "requires AZURE_TENANT_ID",
        ),
        (
            "openrouter",
            "workload_identity",
            {"OPENROUTER_BASE_URL": "https://openrouter.ai/api/v1"},
            "OPENROUTER_FEDERATION_POLICY_ID",
            "requires OPENROUTER_FEDERATION_POLICY_ID",
        ),
        (
            "openrouter",
            "workload_identity",
            {
                **OPENROUTER_FEDERATED,
                "OPENROUTER_BASE_URL": "https://gateway.example.com/api/v1",
            },
            "OPENROUTER_BASE_URL",
            "official base URL",
        ),
        (
            "openrouter",
            "workload_identity",
            {"OPENROUTER_FEDERATION_POLICY_ID": "policy-1"},
            "OPENROUTER_FEDERATION_POLICY_ID",
            "must be a UUID",
        ),
        (
            "openrouter",
            "workload_identity",
            {**OPENROUTER_FEDERATED, "OPENROUTER_PASSTHROUGH": "true"},
            "OPENROUTER_PASSTHROUGH",
            "cannot be combined with passthrough",
        ),
        (
            "openai",
            "api_key",
            {},
            "OPENAI_API_KEY",
            "OpenAI requires an API key",
        ),
        (
            "openrouter",
            "api_key",
            {"OPENROUTER_BASE_URL": "https://openrouter.ai/api/v1"},
            "OPENROUTER_API_KEY",
            "OpenRouter requires an API key",
        ),
        (
            "azure_ai",
            "api_key",
            {"AZURE_TENANT_ID": "tenant", "AZURE_CLIENT_ID": "client"},
            "AZURE_API_KEY",
            "requires an API key, Entra token, or client secret",
        ),
    ],
)
def test_prepare_credentials_for_save_rejects_invalid_settings(
    provider: str,
    auth_method: ProviderAuthMethod,
    credentials: dict[str, str],
    field: str,
    match: str,
) -> None:
    if (
        provider == "openai"
        and auth_method == "workload_identity"
        and "OPENAI_API_KEY" in credentials
    ):
        with pytest.raises(ProviderFederationSettingsError, match=match) as exc:
            credentials_module.parse_federation_settings(provider, credentials)
        assert exc.value.field == field
        return

    with pytest.raises(ProviderFederationSettingsError, match=match) as exc:
        credentials_module.prepare_credentials_for_save(
            provider, auth_method, credentials
        )
    assert exc.value.field == field


def test_prepare_credentials_for_save_rejects_implicit_method_conflict() -> None:
    with pytest.raises(
        ProviderFederationSettingsError, match="auth_method='api_key'"
    ) as exc:
        credentials_module.prepare_credentials_for_save(
            "openai",
            "workload_identity",
            {**OPENAI_FEDERATED, "OPENAI_API_KEY": "sk-new"},
            submitted={"OPENAI_API_KEY": "sk-new"},
        )
    assert exc.value.field == "OPENAI_API_KEY"


def test_prepare_credentials_for_save_keeps_shared_base_url_and_drops_opposite_fields() -> (
    None
):
    saved = credentials_module.prepare_credentials_for_save(
        "openai",
        "workload_identity",
        {
            **OPENAI_FEDERATED,
            "OPENAI_API_KEY": "sk-old",
            "OPENAI_BASE_URL": "https://api.openai.com/v1",
        },
    )
    assert saved == {
        **OPENAI_FEDERATED,
        "OPENAI_BASE_URL": "https://api.openai.com/v1",
    }

    azure_static = credentials_module.prepare_credentials_for_save(
        "azure_openai",
        "api_key",
        {**AZURE_FEDERATED, "AZURE_API_KEY": "k"},
    )
    assert azure_static["AZURE_USE_WORKLOAD_IDENTITY"] == "false"
    assert azure_static["AZURE_API_KEY"] == "k"
    assert azure_static["AZURE_TENANT_ID"] == "tenant"

    openrouter_shared = {
        "OPENROUTER_BASE_URL": "https://openrouter.ai/api/v1",
        "OPENROUTER_PASSTHROUGH": "false",
    }
    assert credentials_module.prepare_credentials_for_save(
        "openrouter",
        "workload_identity",
        {**OPENROUTER_FEDERATED, **openrouter_shared, "OPENROUTER_API_KEY": "sk-or"},
    ) == {**OPENROUTER_FEDERATED, **openrouter_shared}


def test_field_auth_method_tags_every_provider_field() -> None:
    openai_fields = {f.key for f in PROVIDER_CREDENTIAL_CONFIGS["openai"].fields}
    assert "OPENAI_IDENTITY_PROVIDER_ID" in openai_fields
    openai_spec = credentials_module.FEDERATED_PROVIDERS["openai"]
    assert openai_spec.field_auth_method("OPENAI_API_KEY") == "api_key"
    assert (
        openai_spec.field_auth_method("OPENAI_IDENTITY_PROVIDER_ID")
        == "workload_identity"
    )
    assert openai_spec.field_auth_method("OPENAI_BASE_URL") is None
    assert "gemini" not in credentials_module.FEDERATED_PROVIDERS


@pytest.mark.parametrize(
    ("provider", "credentials", "field"),
    [
        ("openai", OPENAI_FEDERATED, "OPENAI_IDENTITY_PROVIDER_ID"),
        ("anthropic", ANTHROPIC_FEDERATED, "ANTHROPIC_ORGANIZATION_ID"),
        ("azure_openai", AZURE_FEDERATED, "AZURE_USE_WORKLOAD_IDENTITY"),
        ("openrouter", OPENROUTER_FEDERATED, "OPENROUTER_FEDERATION_POLICY_ID"),
    ],
)
def test_workspace_credentials_never_federate(
    provider: str, credentials: dict[str, str], field: str
) -> None:
    with pytest.raises(ProviderFederationSettingsError, match="organization") as exc:
        credentials_module.reject_workspace_federation(provider, credentials)

    assert exc.value.field == field
    credentials_module.reject_workspace_federation(provider, {"OPENAI_API_KEY": "k"})


def _embedding_connection(
    provider: EmbeddingProvider, keys: dict[str, str]
) -> ProviderConnection:
    return ProviderConnection(
        provider=provider,
        models=frozenset(),
        credential_id=uuid.uuid4(),
        environment="default",
        encrypted_keys=encrypt_keyvalues(
            [SecretKeyValue(key=k, value=SecretStr(v)) for k, v in keys.items()],
            key=get_db_encryption_key(),
        ),
    )


def test_embeddings_skip_valid_federated_openai_and_reject_malformed() -> None:
    selected = select_configuration(
        [
            _embedding_connection("openai", OPENAI_FEDERATED),
            _embedding_connection("gemini", {"GEMINI_API_KEY": "g-key"}),
        ],
        preferred="openai",
    )
    assert selected is not None
    assert selected[0].spec.provider == "gemini"

    # A malformed partial federation secret must fail loudly instead of silently skipping.
    with pytest.raises(EmbeddingError) as exc_info:
        select_configuration(
            [
                _embedding_connection(
                    "openai", {"OPENAI_IDENTITY_PROVIDER_ID": "idp_only"}
                ),
                _embedding_connection("gemini", {"GEMINI_API_KEY": "g-key"}),
            ],
            preferred="openai",
        )
    assert exc_info.value.code is EmbeddingErrorCode.CREDENTIAL_INVALID
