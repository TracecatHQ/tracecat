"""Map a Messages request's resolved reasoning level into each provider's parameter.

Two permanent input shapes reach the gateway:
1. An explicit ``reasoning_effort`` field attached by the host proxy for
   single-level gateway-bound routes.
2. Anthropic ``thinking`` / ``output_config.effort`` fields sent directly when
   multiple agents share one route at different levels or from the Pi runtime.

Catalog ``reasoning_levels`` decide whether a model supports reasoning; provider
branches below hold only LiteLLM 1.112.1 translation workarounds.
"""

from __future__ import annotations

from tracecat.agent.catalog.cloud_matching import (
    AZURE_MODEL_ID_METADATA_KEY,
    is_cloud_catalog_provider,
    resolve_cloud_model_profile,
)
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    apply_claude_reasoning_level,
    fit_thinking_budget_to_max_tokens,
    routes_to_claude,
)
from tracecat.agent.catalog.snapshot import lookup_provider_profile
from tracecat.agent.catalog.types import (
    MODEL_REFERENCE_METADATA_KEYS,
    CatalogModelFacts,
)

# LiteLLM 1.112.1 reads minimal/xhigh/max as off on Ollama gpt-oss and sends "none".
_GPT_OSS_THINK_LEVELS = {
    ReasoningLevel.MINIMAL: ReasoningLevel.LOW,
    ReasoningLevel.XHIGH: ReasoningLevel.HIGH,
    ReasoningLevel.MAX: ReasoningLevel.HIGH,
}
_PROVIDER_SNAPSHOT_SLUGS = {
    "anthropic": "anthropic",
    "openai": "openai",
    "gemini": "google",
    "mistral": "mistral",
    "openrouter": "openrouter",
}
_CLOUD_TARGET_METADATA_KEY = {
    **{
        provider: keys[0]
        for provider, keys in MODEL_REFERENCE_METADATA_KEYS.items()
        if keys
    },
    "azure_openai": AZURE_MODEL_ID_METADATA_KEY,
}


def _bundled_reasoning_levels(
    provider: str,
    model_name: str,
    *,
    target_model: str | None,
) -> tuple[ReasoningLevel, ...] | None:
    """Resolve reasoning levels from the bundled snapshot when no catalog row was loaded."""
    if is_cloud_catalog_provider(provider):
        meta: dict[str, str] = {}
        target_key = _CLOUD_TARGET_METADATA_KEY.get(provider)
        if target_key and (target_model or model_name):
            meta[target_key] = target_model or model_name
        if provider == "bedrock":
            meta["model_id"] = model_name
        elif provider == "azure_openai":
            meta["deployment_name"] = model_name
        profile = resolve_cloud_model_profile(provider, meta, model_name=model_name)
        return profile.facts.reasoning_levels if profile is not None else None
    if slug := _PROVIDER_SNAPSHOT_SLUGS.get(provider):
        profile = lookup_provider_profile(slug, target_model or model_name)
        return profile.facts.reasoning_levels if profile is not None else None
    return None


def _extract_reasoning_level(data: dict) -> tuple[ReasoningLevel | None, bool]:
    """Pop explicit ``reasoning_effort`` if present; else decode Anthropic thinking fields.

    Returns ``(level, was_explicit)`` where ``was_explicit`` is True when the proxy
    sent ``reasoning_effort`` directly.
    """
    raw_effort = data.pop("reasoning_effort", None)
    if isinstance(raw_effort, str) and raw_effort in ReasoningLevel:
        return ReasoningLevel(raw_effort), True
    match data.get("thinking"), data.get("output_config"):
        case {"type": "adaptive" | "enabled"}, {"effort": str(effort)} if (
            effort in ReasoningLevel
        ):
            return ReasoningLevel(effort), False
        case {"type": "disabled"}, _:
            return ReasoningLevel.OFF, False
        case _:
            return None, False


# ``data`` is LiteLLM's proxy request body, whose keys differ per provider and
# call type, so these helpers take it as LiteLLM's own untyped dict.
def send_reasoning_level_as_provider_parameter(
    data: dict,
    provider: str,
    *,
    target_model: str | None = None,
    model_facts: CatalogModelFacts | None = None,
) -> None:
    """Rewrite a Messages request's reasoning level into its provider's own parameter."""
    model = data.get("model")
    if not isinstance(model, str):
        data.pop("reasoning_effort", None)
        _keep_claude_reasoning_fields(data)
        return

    model_name = target_model or (model.partition("/")[2] if "/" in model else model)
    levels = (
        model_facts.reasoning_levels
        if model_facts is not None and model_facts.reasoning_levels is not None
        else _bundled_reasoning_levels(provider, model_name, target_model=target_model)
    )
    level, explicit = _extract_reasoning_level(data)

    # Bedrock rejects thinking/effort on models without extended thinking support.
    # When a Bedrock model's levels are unknown (e.g. Claude 3 / 3.5 Haiku) or off-only,
    # keep main's strip behavior rather than forwarding thinking fields.
    if provider == "bedrock" and (
        levels is None or set(levels) <= {ReasoningLevel.OFF}
    ):
        data.pop("thinking", None)
        data.pop("output_config", None)
        return

    effective_model = f"{provider}/{target_model}" if target_model else model
    if routes_to_claude(effective_model):
        if explicit and level is not None:
            rewritten = apply_claude_reasoning_level(data, level)
            data.clear()
            data.update(rewritten)
        else:
            _keep_claude_reasoning_fields(data)
        return

    data.pop("thinking", None)
    data.pop("output_config", None)
    if level is None:
        return
    if levels is not None and set(levels) <= {ReasoningLevel.OFF}:
        return

    match provider:
        case "openrouter":
            # LiteLLM 1.112.1 forwards ``reasoning_effort`` only to reasoning-mapped models.
            data["reasoning"] = {"effort": _openai_reasoning_effort(level)}
        case "ollama":
            data["think"] = _ollama_think(model_name, level)
        case "mistral":
            _send_mistral_reasoning_effort(data, model_name, level)
        case "bedrock":
            # LiteLLM 1.112.1 rejects Bedrock Nova "none" and sends it raw to gpt-oss.
            if level != ReasoningLevel.OFF:
                data["reasoning_effort"] = level.value
        case "azure_openai":
            data["reasoning_effort"] = _openai_reasoning_effort(level)
            if target_model is not None:
                # Custom deployment names are absent from LiteLLM's map, which otherwise drops reasoning_effort.
                _allow_reasoning_effort(data)
        case _:
            data["reasoning_effort"] = _openai_reasoning_effort(level)


def _keep_claude_reasoning_fields(data: dict) -> None:
    """Keep the thinking fields Claude reads: no effort beside a budget, none below low."""
    match data.get("thinking"), data.get("output_config"):
        case {"type": "enabled"}, {"effort": str()} as output_config:
            del output_config["effort"]
            if not output_config:
                data.pop("output_config")
        case _, {"effort": "minimal"} as output_config:
            output_config["effort"] = "low"
        case _:
            pass
    # Model settings can lower max_tokens after the host proxy set the budget.
    fit_thinking_budget_to_max_tokens(data)


def _openai_reasoning_effort(level: ReasoningLevel) -> str:
    """Return the OpenAI-style effort for ``level``, where off is ``none``."""
    return "none" if level == ReasoningLevel.OFF else level.value


def _allow_reasoning_effort(data: dict) -> None:
    """Make LiteLLM forward ``reasoning_effort`` to a model its map does not list."""
    allowed_params = data.get("allowed_openai_params") or []
    if "reasoning_effort" not in allowed_params:
        data["allowed_openai_params"] = [*allowed_params, "reasoning_effort"]


def _send_mistral_reasoning_effort(
    data: dict, model_name: str, level: ReasoningLevel
) -> None:
    """Send Mistral reasoning models the resolved effort; Magistral gets no effort at off."""
    if level == ReasoningLevel.OFF and "magistral" in model_name:
        # LiteLLM 1.112.1 prompts Magistral to reason on any effort, none included.
        return
    # LiteLLM 1.112.1 drops ``reasoning_effort`` for Mistral models unless it is allowed.
    data["reasoning_effort"] = _openai_reasoning_effort(level)
    _allow_reasoning_effort(data)


def _ollama_think(model_name: str, level: ReasoningLevel) -> bool | str:
    """Return Ollama's ``think`` value: a level for gpt-oss, else on or off."""
    if level == ReasoningLevel.OFF:
        return False
    if model_name.startswith("gpt-oss"):
        return _GPT_OSS_THINK_LEVELS.get(level, level).value
    return True
