"""Cloud model resolution against bundled models.dev matching data."""

import uuid
from decimal import Decimal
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
from tracecat.agent.usage.pricing import cost_at_catalog_rates
from tracecat.agent.usage.types import LLMUsage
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


def test_bedrock_regional_profile_uses_region_price_and_base_limits() -> None:
    eu_meta = {"inference_profile_id": "eu.anthropic.claude-sonnet-4-6"}
    global_meta = {"inference_profile_id": "global.anthropic.claude-sonnet-4-6"}
    eu = enrich_cloud_catalog_metadata("bedrock", eu_meta)

    assert eu["base_model"] == "anthropic/claude-sonnet-4-6"
    assert eu["max_input_tokens"] > 0
    assert eu["max_output_tokens"] > 0
    assert "high" in eu["reasoning_levels"]
    # Cloud prices resolve live from the snapshot instead of being frozen in metadata.
    assert "input_cost_per_token" not in eu

    eu_facts = _auto_matched_cloud_facts("bedrock", eu_meta)
    global_facts = _auto_matched_cloud_facts("bedrock", global_meta)
    assert eu_facts.price_rates is not None and global_facts.price_rates is not None
    # Regional Bedrock profiles carry a 10% premium over global profiles.
    assert (
        eu_facts.price_rates["input_cost_per_token"]
        > global_facts.price_rates["input_cost_per_token"]
    )
    assert (
        cost_at_catalog_rates(
            LLMUsage(input_tokens=1000, output_tokens=100), eu_facts.price_rates
        )
        is not None
    )


def test_bedrock_application_profile_arn_resolves_via_foundation_model_id() -> None:
    metadata = {
        "inference_profile_id": (
            "arn:aws:bedrock:us-east-1:000000000000:"
            "application-inference-profile/synthetic-nova"
        ),
        "foundation_model_id": "amazon.nova-2-lite-v1:0",
    }
    enriched = enrich_cloud_catalog_metadata("bedrock", metadata)
    facts = _auto_matched_cloud_facts("bedrock", metadata)

    assert enriched["base_model"] == "amazon/nova-2-lite"
    assert enriched["max_input_tokens"] > 0
    assert "input_cost_per_token" not in enriched
    assert "high" in enriched["reasoning_levels"]
    assert facts.price_rates is not None
    assert facts.price_rates["input_cost_per_token"] > 0


def test_bedrock_unknown_regional_prefix_falls_back_to_foundation_id() -> None:
    metadata = {"inference_profile_id": "ca.amazon.nova-pro-v1:0"}
    enriched = enrich_cloud_catalog_metadata("bedrock", metadata)
    facts = _auto_matched_cloud_facts("bedrock", metadata)

    assert enriched["base_model"] == "amazon/nova-pro"
    assert enriched["max_input_tokens"] > 0
    assert facts.price_rates is not None
    assert facts.price_rates["input_cost_per_token"] > 0


@pytest.mark.parametrize(
    ("vertex_model", "expected_base"),
    [
        ("claude-sonnet-4-6@default", "anthropic/claude-sonnet-4-6"),
        ("claude-sonnet-4-6", "anthropic/claude-sonnet-4-6"),
        ("claude-haiku-4-5@20251001", "anthropic/claude-haiku-4-5-20251001"),
        ("claude-haiku-4-5-20251001", "anthropic/claude-haiku-4-5-20251001"),
        (
            "publishers/anthropic/models/claude-opus-4-6",
            "anthropic/claude-opus-4-6",
        ),
        ("gemini-3.1-pro-preview", "google/gemini-3.1-pro-preview"),
    ],
)
def test_vertex_normalizes_and_inherits_limits_levels_and_price(
    vertex_model: str, expected_base: str
) -> None:
    metadata = {"vertex_model": vertex_model}
    enriched = enrich_cloud_catalog_metadata("vertex_ai", metadata)
    facts = _auto_matched_cloud_facts("vertex_ai", metadata)

    assert enriched["base_model"] == expected_base
    assert enriched["max_input_tokens"] > 0
    assert enriched["max_output_tokens"] > 0
    assert "input_cost_per_token" not in enriched
    assert facts.price_rates is not None
    assert facts.price_rates["input_cost_per_token"] > 0


def test_azure_ai_and_azure_openai_resolve_including_long_context_tier() -> None:
    azure_ai_meta = {"azure_ai_model_name": "claude-sonnet-4-6"}
    azure_openai_meta = {
        "deployment_name": "my-prod-deployment",
        "azure_model_id": "gpt-5.4",
    }
    azure_ai = enrich_cloud_catalog_metadata("azure_ai", azure_ai_meta)
    azure_openai = enrich_cloud_catalog_metadata("azure_openai", azure_openai_meta)
    azure_ai_facts = _auto_matched_cloud_facts("azure_ai", azure_ai_meta)
    azure_openai_facts = _auto_matched_cloud_facts("azure_openai", azure_openai_meta)

    assert azure_ai["base_model"] == "anthropic/claude-sonnet-4-6"
    assert azure_ai["max_input_tokens"] > 0
    assert azure_ai_facts.price_rates is not None
    assert azure_ai_facts.price_rates["input_cost_per_token"] > 0

    assert azure_openai["base_model"] == "openai/gpt-5.4"
    assert azure_openai["max_input_tokens"] > 0
    assert azure_openai_facts.price_rates is not None
    assert azure_openai_facts.price_rates["input_cost_per_token"] > 0
    assert "input_cost_per_token_above_272k_tokens" in azure_openai_facts.price_rates
    short_cost = cost_at_catalog_rates(
        LLMUsage(input_tokens=1_000, output_tokens=100), azure_openai_facts.price_rates
    )
    long_cost = cost_at_catalog_rates(
        LLMUsage(input_tokens=300_000, output_tokens=100),
        azure_openai_facts.price_rates,
    )
    assert short_cost is not None and long_cost is not None
    assert long_cost / Decimal(300_000) > short_cost / Decimal(1_000)


def test_azure_openai_direct_deployment_name_match_without_probe() -> None:
    metadata = {"deployment_name": "gpt-5.4"}
    enriched = enrich_cloud_catalog_metadata("azure_openai", metadata)
    facts = _auto_matched_cloud_facts("azure_openai", metadata)

    assert enriched["base_model"] == "openai/gpt-5.4"
    assert enriched["max_input_tokens"] > 0
    assert facts.price_rates is not None
    assert facts.price_rates["input_cost_per_token"] > 0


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

    assert retargeted["display_name"] == "Prod GPT"
    assert retargeted["deployment_name"] == "unmapped-custom"
    assert "max_input_tokens" not in retargeted
    assert "input_cost_per_token" not in retargeted
    assert "input_cost_per_token_above_272k_tokens" not in retargeted
    assert "reasoning_levels" not in retargeted
    assert "base_model" not in retargeted


def test_unknown_cloud_model_returns_none_profile() -> None:
    assert (
        resolve_cloud_model_profile(
            "vertex_ai", {"vertex_model": "nonexistent-model-xyz"}
        )
        is None
    )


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
    metadata[resolved[0]] = resolved[1]
    enriched = enrich_cloud_catalog_metadata("bedrock", metadata)
    facts = _auto_matched_cloud_facts("bedrock", metadata)
    assert enriched["base_model"] == "amazon/nova-2-lite"
    assert "input_cost_per_token" not in enriched
    assert facts.price_rates is not None
    assert facts.price_rates["input_cost_per_token"] > 0


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("deployment", "existing_metadata", "expect_probe", "model_name"),
    [
        pytest.param("my-custom-prod", None, True, None, id="custom-deployment"),
        pytest.param(
            "gpt-4o", None, True, "gpt-4o", id="probes-even-when-name-matches"
        ),
        pytest.param(
            "gpt-4o",
            {"deployment_name": "gpt-4o", "azure_model_id": "gpt-5.4"},
            False,
            "gpt-4o",
            id="skips-when-deployment-unchanged",
        ),
        pytest.param(
            "new-dep",
            {"deployment_name": "gpt-4o", "azure_model_id": "gpt-5.4"},
            True,
            None,
            id="probes-when-deployment-changed",
        ),
    ],
)
async def test_save_time_azure_openai_deployment_probe(
    session: AsyncSession,
    svc_organization: Organization,
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
    deployment: str,
    existing_metadata: dict[str, Any] | None,
    expect_probe: bool,
    model_name: str | None,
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
    metadata[resolved[0]] = resolved[1]
    enriched = enrich_cloud_catalog_metadata(
        "azure_openai", metadata, model_name=model_name
    )
    facts = _auto_matched_cloud_facts(
        "azure_openai", metadata, model_name=model_name or ""
    )
    assert enriched["base_model"] == "openai/gpt-5.4"
    assert "input_cost_per_token" not in enriched
    assert facts.price_rates is not None
    assert facts.price_rates["input_cost_per_token"] > 0
    assert "input_cost_per_token_above_272k_tokens" in facts.price_rates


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


def test_bedrock_us_gov_and_inference_profile_arn_and_stored_base_model_resolve() -> (
    None
):
    gov = resolve_cloud_model_profile(
        "bedrock",
        {"inference_profile_id": "us-gov.anthropic.claude-sonnet-4-5-20250929-v1:0"},
    )
    assert gov is not None
    assert gov.facts.reasoning_levels is not None
    assert ReasoningLevel.HIGH in gov.facts.reasoning_levels

    arn = resolve_cloud_model_profile(
        "bedrock",
        {
            "inference_profile_id": (
                "arn:aws:bedrock:us-east-1:111111111111:inference-profile/"
                "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
            )
        },
    )
    assert arn is not None
    assert arn.facts.reasoning_levels is not None

    # Application inference profile ARN with resolved foundation_model_id inherits reasoning levels.
    app_arn_facts = _auto_matched_cloud_facts(
        "bedrock",
        {
            "inference_profile_id": (
                "arn:aws:bedrock:us-east-1:111111111111:application-inference-profile/abc123"
            ),
            "foundation_model_id": "anthropic.claude-sonnet-4-6",
        },
    )
    assert app_arn_facts.reasoning_levels is not None
    assert ReasoningLevel.HIGH in app_arn_facts.reasoning_levels


def test_azure_openai_falls_back_to_model_name_when_deployment_name_misses() -> None:
    # When deployment_name misses azure.json, model_name provides a fallback match.
    fallback = resolve_cloud_model_profile(
        "azure_openai",
        {"deployment_name": "unmapped-custom-deployment"},
        model_name="gpt-4o",
    )
    assert fallback is not None
    assert fallback.base_model == "openai/gpt-4o"

    # When both deployment_name and model_name are unrecognized, facts stay unknown.
    assert (
        resolve_cloud_model_profile(
            "azure_openai",
            {"deployment_name": "unmapped-custom-deployment"},
            model_name="unmapped-custom-model",
        )
        is None
    )
    enriched = enrich_cloud_catalog_metadata(
        "azure_openai",
        {"deployment_name": "unmapped-custom-deployment"},
        model_name="unmapped-custom-model",
    )
    assert "input_cost_per_token" not in enriched
    assert "reasoning_levels" not in enriched
    assert "base_model" not in enriched


def test_enriched_cloud_row_preserves_provider_specific_limits_over_base_model() -> (
    None
):
    deepseek_meta = enrich_cloud_catalog_metadata(
        "bedrock", {"model_id": "deepseek.v3-v1:0"}
    )
    deepseek_facts = _auto_matched_cloud_facts("bedrock", deepseek_meta)
    assert deepseek_meta["base_model"] == "deepseek/deepseek-v3.1"
    assert deepseek_facts.max_input_tokens == 163_840
    assert deepseek_facts.max_output_tokens == 81_920
    assert deepseek_facts.reasoning_levels == (ReasoningLevel.OFF, ReasoningLevel.HIGH)

    qwen_meta = enrich_cloud_catalog_metadata(
        "bedrock", {"model_id": "qwen.qwen3-32b-v1:0"}
    )
    qwen_facts = _auto_matched_cloud_facts("bedrock", qwen_meta)
    assert qwen_meta["base_model"] == "alibaba/qwen3-32b"
    assert qwen_facts.max_input_tokens == 32_768
    assert qwen_facts.max_output_tokens == 16_384
    assert qwen_facts.reasoning_levels == (ReasoningLevel.OFF, ReasoningLevel.HIGH)
