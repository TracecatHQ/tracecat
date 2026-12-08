import pytest
from litellm.proxy._types import ProxyException

from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS, provider_display_rank
from tracecat.agent.gateway import _inject_provider_credentials
from tracecat.agent.gateway_providers import (
    OLLAMA_DEFAULT_BASE_URL,
    OPENROUTER_DEFAULT_BASE_URL,
    is_builtin_gateway_provider,
    is_gateway_provider,
    resolve_gateway_provider_config,
)
from tracecat.agent.llm_routing import get_litellm_route_model

pytestmark = pytest.mark.usefixtures("mock_org_id")


def test_provider_display_order_matches_requested_ordering() -> None:
    ordered = sorted(PROVIDER_CREDENTIAL_CONFIGS.keys(), key=provider_display_rank)
    assert ordered[:2] == ["openai", "anthropic"]
    assert ordered.index("bedrock") < ordered.index("azure_openai")
    assert ordered.index("gemini") < ordered.index("mistral")
    assert ordered[-5:] == [
        "ollama",
        "vllm",
        "litellm",
        "openrouter",
        "custom-model-provider",
    ]


def test_gateway_provider_classification() -> None:
    for provider in ("ollama", "vllm", "litellm", "openrouter"):
        assert is_builtin_gateway_provider(provider)
        assert is_gateway_provider(provider)
    assert is_gateway_provider("custom-model-provider")
    assert not is_builtin_gateway_provider("custom-model-provider")
    assert not is_gateway_provider("openai")


@pytest.mark.parametrize(
    (
        "provider",
        "credentials",
        "expected_base_url",
        "expected_passthrough",
        "expected_key",
    ),
    [
        ("ollama", {}, OLLAMA_DEFAULT_BASE_URL, False, None),
        (
            "openrouter",
            {"OPENROUTER_API_KEY": "sk-or"},
            OPENROUTER_DEFAULT_BASE_URL,
            False,
            "sk-or",
        ),
        (
            "openrouter",
            {
                "OPENROUTER_API_KEY": "sk-or",
                "OPENROUTER_BASE_URL": "https://router.example.com/api/v1",
            },
            "https://router.example.com/api/v1",
            False,
            "sk-or",
        ),
        (
            "litellm",
            {"LITELLM_BASE_URL": "http://litellm:4000"},
            "http://litellm:4000",
            True,
            None,
        ),
        (
            "litellm",
            {"LITELLM_BASE_URL": "http://litellm:4000", "LITELLM_PASSTHROUGH": "false"},
            "http://litellm:4000",
            False,
            None,
        ),
    ],
)
def test_resolve_gateway_provider_config(
    provider: str,
    credentials: dict[str, str],
    expected_base_url: str,
    expected_passthrough: bool,
    expected_key: str | None,
) -> None:
    runtime = resolve_gateway_provider_config(provider, credentials)
    assert runtime is not None
    assert runtime.base_url == expected_base_url
    assert runtime.passthrough is expected_passthrough
    assert runtime.api_key == expected_key
    assert resolve_gateway_provider_config("openai", {}) is None


@pytest.mark.parametrize(
    ("provider", "model", "passthrough", "expected"),
    [
        ("ollama", "llama3.1", False, "ollama_chat/llama3.1"),
        ("vllm", "meta-llama/Llama-3-8b", False, "hosted_vllm/meta-llama/Llama-3-8b"),
        ("litellm", "gpt-4o", False, "litellm_proxy/gpt-4o"),
        ("litellm", "gpt-4o", True, "gpt-4o"),
        (
            "openrouter",
            "anthropic/claude-sonnet-4",
            False,
            "openrouter/anthropic/claude-sonnet-4",
        ),
        ("openrouter", "openrouter/openai/gpt-4o", False, "openrouter/openai/gpt-4o"),
    ],
)
def test_managed_route_prefixes(
    provider: str, model: str, passthrough: bool, expected: str
) -> None:
    assert (
        get_litellm_route_model(
            model_provider=provider, model_name=model, passthrough=passthrough
        )
        == expected
    )


@pytest.mark.parametrize(
    ("provider", "model", "creds", "expected_base", "expected_key", "expected_model"),
    [
        (
            "ollama",
            "llama3.1",
            {},
            "http://localhost:11434",
            "sk-no-auth",
            "ollama_chat/llama3.1",
        ),
        (
            "openrouter",
            "anthropic/claude-sonnet-4",
            {"OPENROUTER_API_KEY": "sk-or"},
            OPENROUTER_DEFAULT_BASE_URL,
            "sk-or",
            "openrouter/anthropic/claude-sonnet-4",
        ),
    ],
)
def test_gateway_credential_injection(
    provider: str,
    model: str,
    creds: dict[str, str],
    expected_base: str,
    expected_key: str,
    expected_model: str,
) -> None:
    data = {"model": model}
    _inject_provider_credentials(data, provider, creds)
    assert data["api_base"] == expected_base
    assert data["api_key"] == expected_key
    assert data["model"] == expected_model


@pytest.mark.parametrize("provider", ["vllm", "openrouter"])
def test_gateway_injection_requires_credentials(provider: str) -> None:
    with pytest.raises(ProxyException):
        _inject_provider_credentials({"model": "x"}, provider, {})
