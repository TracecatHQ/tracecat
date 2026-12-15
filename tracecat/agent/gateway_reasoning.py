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

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    apply_claude_reasoning_level,
    fit_thinking_budget_to_max_tokens,
    routes_to_claude,
)
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.llm_routing import strip_provider_model_prefix

_GPT_OSS_THINK_LEVELS = {
    ReasoningLevel.MINIMAL: ReasoningLevel.LOW,
    ReasoningLevel.XHIGH: ReasoningLevel.HIGH,
    ReasoningLevel.MAX: ReasoningLevel.HIGH,
}


def _extract_reasoning_level(data: dict) -> ReasoningLevel | None:
    """Pop explicit ``reasoning_effort`` if present; else decode Anthropic thinking fields."""
    raw_effort = data.pop("reasoning_effort", None)
    if isinstance(raw_effort, str) and raw_effort in ReasoningLevel:
        return ReasoningLevel(raw_effort)
    match data.get("thinking"), data.get("output_config"):
        case {"type": "adaptive" | "enabled"}, {"effort": str(effort)} if (
            effort in ReasoningLevel
        ):
            return ReasoningLevel(effort)
        case {"type": "disabled"}, _:
            return ReasoningLevel.OFF
        case _:
            return None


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
        return

    model_name = target_model or strip_provider_model_prefix(model, provider)
    levels = model_facts.reasoning_levels if model_facts is not None else None
    level = _extract_reasoning_level(data)

    # Off-only / non-reasoning models stay off with no thinking or effort parameter.
    # Bedrock also rejects thinking/effort on models with unknown levels (e.g. Claude 3 / 3.5 Haiku).
    if (levels is not None and set(levels) <= {ReasoningLevel.OFF}) or (
        provider == "bedrock" and levels is None
    ):
        data.pop("thinking", None)
        data.pop("output_config", None)
        return

    effective_model = f"{provider}/{target_model}" if target_model else model
    if routes_to_claude(effective_model):
        if level is not None:
            rewritten = apply_claude_reasoning_level(
                data, level, provider=provider, model_name=model_name
            )
            data.clear()
            data.update(rewritten)
        else:
            _keep_claude_reasoning_fields(data)
        return

    data.pop("thinking", None)
    data.pop("output_config", None)
    if level is None:
        return

    match provider:
        case "openrouter":
            # LiteLLM degrades bare xhigh/max to high on OpenRouter models.
            data["reasoning"] = {"effort": _openai_reasoning_effort(level)}
        case "ollama":
            data["think"] = _ollama_think(model_name, level)
        case "mistral":
            _send_mistral_reasoning_effort(data, model_name, level)
        case "bedrock":
            # LiteLLM rejects Nova 2 "none" and sends it raw to gpt-oss;
            # Nova runs without reasoning by default.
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
    """Keep the thinking fields Claude reads, dropping effort beside a budget."""
    match data.get("thinking"), data.get("output_config"):
        case {"type": "enabled"}, {"effort": _} as output_config:
            del output_config["effort"]
            if not output_config:
                data.pop("output_config")
        case _, {"effort": "minimal"} as output_config:
            output_config["effort"] = ReasoningLevel.LOW.value
        case _:
            pass
    # Model settings can lower max_tokens after the host proxy set the budget.
    fit_thinking_budget_to_max_tokens(data)


def _openai_reasoning_effort(level: ReasoningLevel) -> str:
    """Return the OpenAI-style effort for ``level``, where off is ``none``."""
    return "none" if level == ReasoningLevel.OFF else level.value


def _allow_reasoning_effort(data: dict) -> None:
    """Make LiteLLM forward ``reasoning_effort`` to a model its map does not list."""
    raw_allowed = data.get("allowed_openai_params")
    allowed_params = (
        [param for param in raw_allowed if isinstance(param, str)]
        if isinstance(raw_allowed, list)
        else []
    )
    if "reasoning_effort" not in allowed_params:
        allowed_params.append("reasoning_effort")
    data["allowed_openai_params"] = allowed_params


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
    """Return Ollama's ``think`` value: a level for gpt-oss, else on or off.

    LiteLLM 1.112.1 reads minimal/xhigh/max as off on Ollama gpt-oss (sending
    "none"), so minimal maps to low and xhigh/max map to high.
    """
    if level == ReasoningLevel.OFF:
        return False
    if model_name.startswith("gpt-oss"):
        return _GPT_OSS_THINK_LEVELS.get(level, level).value
    return True
