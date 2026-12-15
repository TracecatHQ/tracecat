"""LLM route alias helpers for Claude Code through the managed gateway."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tracecat.agent.gateway_providers import GATEWAY_PROVIDER_SPECS

if TYPE_CHECKING:
    from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
    from tracecat.agent.types import AgentConfig

_LITELLM_ROUTE_PREFIXES: dict[str, str] = {
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "gemini",
    "mistral": "mistral",
    "vertex_ai": "vertex_ai",
    "bedrock": "bedrock",
    "azure_openai": "azure",
    "azure_ai": "azure_ai",
} | {
    spec.slug: spec.litellm_prefix
    for spec in GATEWAY_PROVIDER_SPECS.values()
    if spec.litellm_prefix is not None
}

KNOWN_MODEL_PROVIDERS: frozenset[str] = frozenset(_LITELLM_ROUTE_PREFIXES)
"""Provider slugs with a managed LiteLLM route."""


def get_litellm_route_model(
    *,
    model_provider: str,
    model_name: str,
    passthrough: bool = False,
) -> str:
    """Prefix model names so LiteLLM enters the intended provider route.

    Claude Code speaks to LiteLLM through the Anthropic-compatible
    ``/v1/messages`` surface. LiteLLM chooses the provider route from the
    incoming ``model`` string before Tracecat's credential hook rewrites the
    final provider-specific model ID, so unqualified model names can fall
    through to the OpenAI catch-all route.
    """
    if passthrough:
        # Direct upstream passthrough should preserve the configured model ID.
        return model_name

    prefix = _LITELLM_ROUTE_PREFIXES.get(model_provider)
    if prefix is None:
        return model_name

    # Only the provider's own prefix counts as "already routed". Aggregators
    # such as OpenRouter use vendor-qualified IDs (``anthropic/claude-...``)
    # that must still be wrapped so LiteLLM does not route to the vendor.
    if model_name.startswith(f"{prefix}/"):
        return model_name

    return f"{prefix}/{model_name}"


def strip_provider_model_prefix(model: str, provider: str) -> str:
    """Strip a leading LiteLLM route or provider slug prefix from ``model``."""
    route_prefix = _LITELLM_ROUTE_PREFIXES.get(provider)
    for prefix in (route_prefix, provider):
        if prefix and model.startswith(f"{prefix}/"):
            return model.removeprefix(f"{prefix}/")
    return model


def get_agent_request_model(config: SandboxAgentConfig | AgentConfig) -> str:
    """Return the model string an agent's requests send."""
    return get_litellm_route_model(
        model_provider=config.model_provider,
        model_name=config.model_name,
        passthrough=config.passthrough,
    )


def get_agent_target_model_name(config: SandboxAgentConfig) -> str:
    """Return the model an agent's requests reach: its cloud row's target, else its name."""
    return config.target_model_name or config.model_name


def get_subagent_request_model(subagent: SandboxSubagentConfig) -> str:
    """Return the model string a subagent's requests send."""
    return subagent.model_route or get_agent_request_model(subagent.config)
