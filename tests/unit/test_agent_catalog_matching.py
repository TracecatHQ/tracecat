"""Cloud model resolution against bundled models.dev matching data."""

import uuid
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config as tracecat_config
from tracecat.agent.catalog import cloud_resolution
from tracecat.agent.catalog.cloud_matching import (
    enrich_cloud_catalog_metadata,
    resolve_cloud_model_profile,
    strip_derived_catalog_facts,
)
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.server_facts import (
    compute_stored_auto_match,
    resolve_catalog_row_facts,
)
from tracecat.agent.catalog.types import (
    AZURE_MODEL_ID_METADATA_KEY,
    CatalogModelFacts,
)
from tracecat.agent.gateway_credentials import org_credential_secret_name
from tracecat.auth.types import Role
from tracecat.db.models import Organization, OrganizationSecret
from tracecat.secrets.encryption import encrypt_keyvalues
from tracecat.secrets.schemas import SecretKeyValue, SecretType


def _auto_matched_cloud_facts(
    model_provider: str,
    metadata: dict[str, Any],
    *,
    model_name: str = "",
) -> CatalogModelFacts:
    assignment = compute_stored_auto_match(model_provider, model_name, metadata)
    return resolve_catalog_row_facts(
        metadata,
        organization_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        model_provider=model_provider,
        matched_model_id=assignment.matched_model_id,
        match_source=assignment.match_source,
    )


_APP_PROFILE_ARN = (
    "arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/synthetic"
)


@pytest.mark.parametrize(
    ("provider", "metadata", "model_name", "base_model"),
    [
        ("bedrock", {"inference_profile_id": "eu.anthropic.claude-sonnet-4-6"}, "", "anthropic/claude-sonnet-4-6"),
        ("bedrock", {"inference_profile_id": _APP_PROFILE_ARN, "foundation_model_id": "amazon.nova-2-lite-v1:0"}, "", "amazon/nova-2-lite"),
        # An unknown regional prefix falls back to the foundation ID.
        ("bedrock", {"inference_profile_id": "ca.amazon.nova-pro-v1:0"}, "", "amazon/nova-pro"),
        ("vertex_ai", {"vertex_model": "claude-sonnet-4-6@default"}, "", "anthropic/claude-sonnet-4-6"),
        ("vertex_ai", {"vertex_model": "claude-haiku-4-5@20251001"}, "", "anthropic/claude-haiku-4-5-20251001"),
        # A dashed date suffix is tried as Vertex's @date version.
        ("vertex_ai", {"vertex_model": "claude-haiku-4-5-20251001"}, "", "anthropic/claude-haiku-4-5-20251001"),
        ("vertex_ai", {"vertex_model": "publishers/anthropic/models/claude-opus-4-6"}, "", "anthropic/claude-opus-4-6"),
        ("vertex_ai", {"vertex_model": "gemini-3.1-pro-preview"}, "", "google/gemini-3.1-pro-preview"),
        ("azure_ai", {"azure_ai_model_name": "claude-sonnet-4-6"}, "", "anthropic/claude-sonnet-4-6"),
        ("azure_openai", {"deployment_name": "my-prod-deployment", "azure_model_id": "gpt-5.4"}, "", "openai/gpt-5.4"),
        ("azure_openai", {"deployment_name": "gpt-5.4"}, "", "openai/gpt-5.4"),
        # A deployment name that misses falls back to the row's model name.
        ("azure_openai", {"deployment_name": "unmapped-custom-deployment"}, "gpt-4o", "openai/gpt-4o"),
    ],
)  # fmt: skip
def test_cloud_metadata_resolves_to_base_model_facts_and_live_price(
    provider: str, metadata: dict[str, Any], model_name: str, base_model: str
) -> None:
    enriched = enrich_cloud_catalog_metadata(provider, metadata, model_name=model_name)
    facts = _auto_matched_cloud_facts(provider, metadata, model_name=model_name)

    assert enriched["base_model"] == base_model
    assert enriched["max_input_tokens"] > 0
    # Cloud prices resolve live from the snapshot, never frozen in metadata.
    assert "input_cost_per_token" not in enriched
    assert facts.price_rates is not None
    assert facts.price_rates["input_cost_per_token"] > 0


@pytest.mark.parametrize(
    ("provider", "metadata", "model_name"),
    [
        ("vertex_ai", {"vertex_model": "nonexistent-model-xyz"}, None),
        ("azure_openai", {"deployment_name": "unmapped-custom-deployment"}, "unmapped-custom-model"),
    ],
)  # fmt: skip
def test_unknown_cloud_model_stays_unresolved(
    provider: str, metadata: dict[str, Any], model_name: str | None
) -> None:
    assert (
        resolve_cloud_model_profile(provider, metadata, model_name=model_name) is None
    )
    enriched = enrich_cloud_catalog_metadata(provider, metadata, model_name=model_name)
    assert "base_model" not in enriched
    assert "reasoning_levels" not in enriched


def test_bedrock_regional_profile_costs_more_than_global() -> None:
    regional = _auto_matched_cloud_facts(
        "bedrock", {"inference_profile_id": "eu.anthropic.claude-sonnet-4-6"}
    )
    global_ = _auto_matched_cloud_facts(
        "bedrock", {"inference_profile_id": "global.anthropic.claude-sonnet-4-6"}
    )
    assert regional.price_rates is not None and global_.price_rates is not None
    assert (
        regional.price_rates["input_cost_per_token"]
        > global_.price_rates["input_cost_per_token"]
    )


def test_azure_openai_match_carries_long_context_tier() -> None:
    facts = _auto_matched_cloud_facts("azure_openai", {"deployment_name": "gpt-5.4"})
    assert facts.price_rates is not None
    assert "input_cost_per_token_above_272k_tokens" in facts.price_rates


def test_strip_derived_facts_clears_stale_limits_levels_and_tier_prices() -> None:
    matched: dict[str, Any] = {
        **enrich_cloud_catalog_metadata(
            "azure_openai", {"deployment_name": "gpt-5.4", "display_name": "Prod GPT"}
        ),
        "input_cost_per_token_above_272k_tokens": 5e-6,
    }
    assert "max_input_tokens" in matched

    retargeted = enrich_cloud_catalog_metadata(
        "azure_openai",
        {**strip_derived_catalog_facts(matched), "deployment_name": "unmapped-custom"},
    )

    assert retargeted == {
        "display_name": "Prod GPT",
        "deployment_name": "unmapped-custom",
    }


@pytest.mark.parametrize(
    "metadata",
    [
        {"inference_profile_id": "us-gov.anthropic.claude-sonnet-4-5-20250929-v1:0"},
        {"inference_profile_id": "arn:aws:bedrock:us-east-1:111111111111:inference-profile/us.anthropic.claude-sonnet-4-5-20250929-v1:0"},
        {"inference_profile_id": _APP_PROFILE_ARN, "foundation_model_id": "anthropic.claude-sonnet-4-6"},
    ],
)  # fmt: skip
def test_bedrock_claude_profiles_inherit_reasoning_levels(
    metadata: dict[str, Any],
) -> None:
    facts = _auto_matched_cloud_facts("bedrock", metadata)
    assert facts.reasoning_levels is not None
    assert ReasoningLevel.HIGH in facts.reasoning_levels


@pytest.mark.parametrize(
    ("model_id", "base_model", "limits"),
    [
        ("deepseek.v3-v1:0", "deepseek/deepseek-v3.1", (163_840, 81_920)),
        ("qwen.qwen3-32b-v1:0", "alibaba/qwen3-32b", (32_768, 16_384)),
    ],
)
def test_cloud_row_keeps_provider_specific_limits_over_base_model(
    model_id: str, base_model: str, limits: tuple[int, int]
) -> None:
    metadata = enrich_cloud_catalog_metadata("bedrock", {"model_id": model_id})
    facts = _auto_matched_cloud_facts("bedrock", metadata)
    assert metadata["base_model"] == base_model
    assert (facts.max_input_tokens, facts.max_output_tokens) == limits
    assert facts.reasoning_levels == (ReasoningLevel.OFF, ReasoningLevel.HIGH)


@pytest.fixture
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(tracecat_config, "TRACECAT__DB_ENCRYPTION_KEY", key)
    return key


async def _seed_org_provider_secret(
    session: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    values: dict[str, str],
    encryption_key: str,
) -> None:
    session.add(
        OrganizationSecret(
            organization_id=organization_id,
            name=org_credential_secret_name(provider),
            type=SecretType.CUSTOM.value,
            encrypted_keys=encrypt_keyvalues(
                [
                    SecretKeyValue(key=key, value=SecretStr(val))
                    for key, val in values.items()
                ],
                key=encryption_key,
            ),
        )
    )
    await session.commit()


def _org_admin_role(organization_id: uuid.UUID) -> Role:
    return Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=organization_id,
        service_id="tracecat-api",
        scopes=frozenset(
            {"agent:create", "agent:update", "agent:read", "org:secret:read"}
        ),
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_save_time_bedrock_application_profile_arn_resolves_foundation_model(
    session: AsyncSession,
    svc_organization: Organization,
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_org_provider_secret(
        session,
        organization_id=svc_organization.id,
        provider="bedrock",
        values={
            "AWS_ACCESS_KEY_ID": "AKIDSYNTHETIC",
            "AWS_SECRET_ACCESS_KEY": "synthetic-secret",
            "AWS_REGION": "us-east-1",
        },
        encryption_key=encryption_key,
    )
    fake_boto_client = MagicMock()
    fake_boto_client.get_inference_profile.return_value = {
        "models": [
            {
                "modelArn": (
                    "arn:aws:bedrock:us-east-1::foundation-model/"
                    "amazon.nova-2-lite-v1:0"
                )
            }
        ]
    }
    monkeypatch.setattr(
        "boto3.Session.client", lambda _self, *_args, **_kwargs: fake_boto_client
    )

    metadata: dict[str, Any] = {
        "inference_profile_id": (
            "arn:aws:bedrock:us-east-1:000000000000:"
            "application-inference-profile/synthetic-nova"
        )
    }
    probe = await cloud_resolution.load_cloud_model_probe(
        session,
        role=_org_admin_role(svc_organization.id),
        model_provider="bedrock",
        metadata=metadata,
    )
    assert probe is not None
    resolved = await cloud_resolution.probe_cloud_customer_model_id(probe)
    assert resolved == ("foundation_model_id", "amazon.nova-2-lite-v1:0")


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("deployment", "existing_metadata", "expect_probe"),
    [
        pytest.param("my-custom-prod", None, True, id="custom-deployment"),
        pytest.param("gpt-4o", None, True, id="probes-even-when-name-matches"),
        pytest.param("gpt-4o", {"deployment_name": "gpt-4o", "azure_model_id": "gpt-5.4"}, False, id="skips-when-deployment-unchanged"),
        pytest.param("new-dep", {"deployment_name": "gpt-4o", "azure_model_id": "gpt-5.4"}, True, id="probes-when-deployment-changed"),
    ],
)  # fmt: skip
async def test_save_time_azure_openai_deployment_probe(
    session: AsyncSession,
    svc_organization: Organization,
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
    deployment: str,
    existing_metadata: dict[str, Any] | None,
    expect_probe: bool,
) -> None:
    await _seed_org_provider_secret(
        session,
        organization_id=svc_organization.id,
        provider="azure_openai",
        values={
            "AZURE_API_BASE": "https://synthetic.openai.azure.com",
            "AZURE_API_VERSION": "2024-06-01",
            "AZURE_API_KEY": "synthetic-key",
        },
        encryption_key=encryption_key,
    )
    probed_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        probed_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={"id": deployment, "model": "gpt-5.4"},
            request=request,
        )

    monkeypatch.setattr(
        cloud_resolution,
        "create_outbound_http_client",
        lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            timeout=kwargs.get("timeout", 10.0),
        ),
    )

    metadata: dict[str, Any] = {"deployment_name": deployment}
    probe = await cloud_resolution.load_cloud_model_probe(
        session,
        role=_org_admin_role(svc_organization.id),
        model_provider="azure_openai",
        metadata=metadata,
        existing_metadata=existing_metadata,
    )
    if not expect_probe:
        assert probe is None
        assert probed_urls == []
        return

    assert probe is not None
    resolved = await cloud_resolution.probe_cloud_customer_model_id(probe)
    assert resolved == (AZURE_MODEL_ID_METADATA_KEY, "gpt-5.4")
    assert len(probed_urls) == 1


@pytest.mark.anyio
async def test_azure_openai_probe_failure_log_omits_deployment_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[tuple[str, dict[str, object]]] = []

    def capture_warning(msg: str, **kwargs: object) -> None:
        warnings.append((msg, kwargs))

    def fail_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(cloud_resolution.logger, "warning", capture_warning)
    monkeypatch.setattr(
        cloud_resolution,
        "create_outbound_http_client",
        lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(fail_handler),
            timeout=kwargs.get("timeout", 10.0),
        ),
    )

    probe = cloud_resolution.CloudModelProbe(
        model_provider="azure_openai",
        target_value="synthetic-deployment-alias",
        credentials={
            "AZURE_API_BASE": "https://synthetic.openai.azure.com",
            "AZURE_API_VERSION": "2024-06-01",
            "AZURE_API_KEY": "synthetic-key",
        },
    )
    assert await cloud_resolution.probe_cloud_customer_model_id(probe) is None
    assert warnings == [
        (
            "Failed to resolve Azure OpenAI deployment model",
            {"error_type": "ConnectError"},
        )
    ]
