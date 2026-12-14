"""Cloud model resolution against bundled models.dev matching data."""

import uuid
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tracecat.agent.catalog import cloud_resolution
from tracecat.agent.catalog.cloud_matching import (
    AZURE_MODEL_ID_METADATA_KEY,
    enrich_cloud_catalog_metadata,
    resolve_cloud_model_profile,
    strip_derived_catalog_facts,
)
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.server_facts import resolve_catalog_row_facts
from tracecat.agent.usage.service import cost_at_catalog_rates
from tracecat.agent.usage.types import LLMUsage
from tracecat.auth.types import Role


def test_bedrock_regional_profile_uses_region_price_and_base_limits() -> None:
    eu = enrich_cloud_catalog_metadata(
        "bedrock",
        {"inference_profile_id": "eu.anthropic.claude-sonnet-4-6"},
    )
    global_profile = enrich_cloud_catalog_metadata(
        "bedrock",
        {"inference_profile_id": "global.anthropic.claude-sonnet-4-6"},
    )

    assert eu["base_model"] == "anthropic/claude-sonnet-4-6"
    assert eu["max_input_tokens"] > 0
    assert eu["max_output_tokens"] > 0
    assert "high" in eu["reasoning_levels"]
    assert eu["default_reasoning_level"] == "high"
    # Regional Bedrock profiles carry a 10% premium over global profiles.
    assert eu["input_cost_per_token"] > global_profile["input_cost_per_token"]
    assert (
        cost_at_catalog_rates(LLMUsage(input_tokens=1000, output_tokens=100), eu)
        is not None
    )


def test_bedrock_application_profile_arn_resolves_via_foundation_model_id() -> None:
    enriched = enrich_cloud_catalog_metadata(
        "bedrock",
        {
            "inference_profile_id": (
                "arn:aws:bedrock:us-east-1:000000000000:"
                "application-inference-profile/synthetic-nova"
            ),
            "foundation_model_id": "amazon.nova-2-lite-v1:0",
        },
    )

    assert enriched["base_model"] == "amazon/nova-2-lite"
    assert enriched["max_input_tokens"] > 0
    assert enriched["input_cost_per_token"] > 0
    assert "high" in enriched["reasoning_levels"]


def test_bedrock_unknown_regional_prefix_falls_back_to_foundation_id() -> None:
    enriched = enrich_cloud_catalog_metadata(
        "bedrock",
        {"inference_profile_id": "ca.amazon.nova-pro-v1:0"},
    )

    assert enriched["base_model"] == "amazon/nova-pro"
    assert enriched["max_input_tokens"] > 0
    assert enriched["input_cost_per_token"] > 0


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
    enriched = enrich_cloud_catalog_metadata(
        "vertex_ai", {"vertex_model": vertex_model}
    )

    assert enriched["base_model"] == expected_base
    assert enriched["max_input_tokens"] > 0
    assert enriched["max_output_tokens"] > 0
    assert enriched["input_cost_per_token"] > 0


def test_azure_ai_and_azure_openai_resolve_including_long_context_tier() -> None:
    azure_ai = enrich_cloud_catalog_metadata(
        "azure_ai", {"azure_ai_model_name": "claude-sonnet-4-6"}
    )
    azure_openai = enrich_cloud_catalog_metadata(
        "azure_openai",
        {"deployment_name": "my-prod-deployment", "azure_model_id": "gpt-5.4"},
    )

    assert azure_ai["base_model"] == "anthropic/claude-sonnet-4-6"
    assert azure_ai["max_input_tokens"] > 0
    assert azure_ai["input_cost_per_token"] > 0

    assert azure_openai["base_model"] == "openai/gpt-5.4"
    assert azure_openai["max_input_tokens"] > 0
    assert azure_openai["input_cost_per_token"] > 0
    assert "input_cost_per_token_above_272k_tokens" in azure_openai
    short_cost = cost_at_catalog_rates(
        LLMUsage(input_tokens=1_000, output_tokens=100), azure_openai
    )
    long_cost = cost_at_catalog_rates(
        LLMUsage(input_tokens=300_000, output_tokens=100), azure_openai
    )
    assert short_cost is not None and long_cost is not None
    assert long_cost / Decimal(300_000) > short_cost / Decimal(1_000)


def test_azure_openai_direct_deployment_name_match_without_probe() -> None:
    enriched = enrich_cloud_catalog_metadata(
        "azure_openai", {"deployment_name": "gpt-5.4"}
    )

    assert enriched["base_model"] == "openai/gpt-5.4"
    assert enriched["max_input_tokens"] > 0
    assert enriched["input_cost_per_token"] > 0


def test_strip_derived_facts_clears_stale_limits_levels_and_tier_prices() -> None:
    matched: dict[str, Any] = enrich_cloud_catalog_metadata(
        "azure_openai", {"deployment_name": "gpt-5.4", "display_name": "Prod GPT"}
    )
    assert "max_input_tokens" in matched
    assert "input_cost_per_token_above_272k_tokens" in matched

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


@pytest.mark.anyio
async def test_save_time_bedrock_application_profile_arn_resolves_foundation_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_client = MagicMock()
    monkeypatch.setattr(
        cloud_resolution,
        "get_org_provider_credentials",
        AsyncMock(
            return_value={
                "AWS_ACCESS_KEY_ID": "AKIDSYNTHETIC",
                "AWS_SECRET_ACCESS_KEY": "synthetic-secret",
                "AWS_REGION": "us-east-1",
            }
        ),
    )
    monkeypatch.setattr(
        cloud_resolution,
        "create_bedrock_client",
        lambda _creds, **_kwargs: fake_client,
    )
    monkeypatch.setattr(
        cloud_resolution,
        "resolve_profile_foundation_model_id",
        lambda _client, _profile_id: "amazon.nova-2-lite-v1:0",
    )
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"agent:create"}),
    )

    resolved = await cloud_resolution.resolve_cloud_customer_model_id(
        AsyncMock(),
        role=role,
        model_provider="bedrock",
        metadata={
            "inference_profile_id": (
                "arn:aws:bedrock:us-east-1:000000000000:"
                "application-inference-profile/synthetic-nova"
            )
        },
        model_name="prod-nova",
    )

    assert resolved["foundation_model_id"] == "amazon.nova-2-lite-v1:0"
    enriched = enrich_cloud_catalog_metadata("bedrock", resolved)
    assert enriched["base_model"] == "amazon/nova-2-lite"
    assert enriched["input_cost_per_token"] > 0


@pytest.mark.anyio
async def test_save_time_azure_openai_deployment_probes_data_plane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cloud_resolution,
        "get_org_provider_credentials",
        AsyncMock(
            return_value={
                "AZURE_API_BASE": "https://synthetic.openai.azure.com",
                "AZURE_API_VERSION": "2024-06-01",
                "AZURE_API_KEY": "synthetic-key",
            }
        ),
    )

    class _FakeClient:
        async def __aenter__(self) -> "_FakeClient":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, url: str, **_: object) -> httpx.Response:
            return httpx.Response(
                200,
                json={"id": "my-custom-prod", "model": "gpt-5.4"},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(
        cloud_resolution,
        "create_outbound_http_client",
        lambda **_kwargs: _FakeClient(),
    )
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"agent:create"}),
    )

    resolved = await cloud_resolution.resolve_cloud_customer_model_id(
        AsyncMock(),
        role=role,
        model_provider="azure_openai",
        metadata={"deployment_name": "my-custom-prod"},
        model_name="prod-assistant",
    )

    assert resolved[AZURE_MODEL_ID_METADATA_KEY] == "gpt-5.4"
    enriched = enrich_cloud_catalog_metadata("azure_openai", resolved)
    assert enriched["base_model"] == "openai/gpt-5.4"
    assert enriched["input_cost_per_token"] > 0
    assert "input_cost_per_token_above_272k_tokens" in enriched


@pytest.mark.anyio
async def test_save_time_azure_openai_probes_even_when_deployment_name_matches_another_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cloud_resolution,
        "get_org_provider_credentials",
        AsyncMock(
            return_value={
                "AZURE_API_BASE": "https://synthetic.openai.azure.com",
                "AZURE_API_VERSION": "2024-06-01",
                "AZURE_API_KEY": "synthetic-key",
            }
        ),
    )

    class _FakeClient:
        async def __aenter__(self) -> "_FakeClient":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, url: str, **_: object) -> httpx.Response:
            return httpx.Response(
                200,
                json={"id": "gpt-4o", "model": "gpt-5.4"},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(
        cloud_resolution,
        "create_outbound_http_client",
        lambda **_kwargs: _FakeClient(),
    )
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"agent:create"}),
    )

    resolved = await cloud_resolution.resolve_cloud_customer_model_id(
        AsyncMock(),
        role=role,
        model_provider="azure_openai",
        metadata={"deployment_name": "gpt-4o"},
        model_name="gpt-4o",
    )

    assert resolved[AZURE_MODEL_ID_METADATA_KEY] == "gpt-5.4"
    enriched = enrich_cloud_catalog_metadata(
        "azure_openai", resolved, model_name="gpt-4o"
    )
    assert enriched["base_model"] == "openai/gpt-5.4"


@pytest.mark.anyio
async def test_save_time_azure_openai_skips_probe_when_deployment_unchanged_and_releases_tx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        cloud_resolution,
        "get_org_provider_credentials",
        AsyncMock(
            return_value={
                "AZURE_API_BASE": "https://synthetic.openai.azure.com",
                "AZURE_API_VERSION": "2024-06-01",
                "AZURE_API_KEY": "synthetic-key",
            }
        ),
    )

    class _FakeClient:
        async def __aenter__(self) -> "_FakeClient":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, url: str, **_: object) -> httpx.Response:
            events.append("probe")
            return httpx.Response(
                200,
                json={"id": "new-dep", "model": "gpt-5.4"},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(
        cloud_resolution,
        "create_outbound_http_client",
        lambda **_kwargs: _FakeClient(),
    )
    session = AsyncMock()
    session.rollback = AsyncMock(side_effect=lambda: events.append("rollback"))
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"agent:update"}),
    )

    # Unchanged deployment_name with existing azure_model_id skips probing completely.
    unchanged = await cloud_resolution.resolve_cloud_customer_model_id(
        session,
        role=role,
        model_provider="azure_openai",
        metadata={"deployment_name": "gpt-4o"},
        existing_metadata={"deployment_name": "gpt-4o", "azure_model_id": "gpt-5.4"},
    )
    assert unchanged == {"deployment_name": "gpt-4o"}
    assert events == []

    # Changed deployment_name releases the DB transaction before probing.
    changed = await cloud_resolution.resolve_cloud_customer_model_id(
        session,
        role=role,
        model_provider="azure_openai",
        metadata={"deployment_name": "new-dep"},
        existing_metadata={"deployment_name": "gpt-4o", "azure_model_id": "gpt-5.4"},
    )
    assert changed[AZURE_MODEL_ID_METADATA_KEY] == "gpt-5.4"
    assert events == ["rollback", "probe"]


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

    # Application inference profile ARN with stored base_model inherits reasoning levels.
    app_arn_facts = resolve_catalog_row_facts(
        {
            "inference_profile_id": (
                "arn:aws:bedrock:us-east-1:111111111111:application-inference-profile/abc123"
            ),
            "base_model": "anthropic/claude-sonnet-4-6",
        }
    )
    assert app_arn_facts.reasoning_levels is not None
    assert ReasoningLevel.HIGH in app_arn_facts.reasoning_levels


def test_enriched_cloud_row_preserves_provider_specific_limits_over_base_model() -> (
    None
):
    deepseek_meta = enrich_cloud_catalog_metadata(
        "bedrock", {"model_id": "deepseek.v3-v1:0"}
    )
    deepseek_facts = resolve_catalog_row_facts(deepseek_meta)
    assert deepseek_meta["base_model"] == "deepseek/deepseek-v3.1"
    assert deepseek_facts.max_input_tokens == 163_840
    assert deepseek_facts.max_output_tokens == 81_920
    assert deepseek_facts.reasoning_levels == (ReasoningLevel.OFF, ReasoningLevel.HIGH)

    qwen_meta = enrich_cloud_catalog_metadata(
        "bedrock", {"model_id": "qwen.qwen3-32b-v1:0"}
    )
    qwen_facts = resolve_catalog_row_facts(qwen_meta)
    assert qwen_meta["base_model"] == "alibaba/qwen3-32b"
    assert qwen_facts.max_input_tokens == 32_768
    assert qwen_facts.max_output_tokens == 16_384
    assert qwen_facts.reasoning_levels == (ReasoningLevel.OFF, ReasoningLevel.HIGH)
