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

from litellm.llms.anthropic.chat.transformation import AnthropicConfig
from litellm.llms.anthropic.common_utils import AnthropicModelInfo
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import (
    THINKING_BUDGET_TOKENS,
    apply_claude_reasoning_level,
    fit_thinking_budget_to_max_tokens,
    routes_to_claude,
)
from tracecat.agent.catalog.types import CatalogModelFacts

# LiteLLM 1.112.1 degrades gpt-oss xhigh to high and sends "none".
_GPT_OSS_THINK_LEVELS = {
    ReasoningLevel.MINIMAL: ReasoningLevel.LOW,
    ReasoningLevel.XHIGH: ReasoningLevel.HIGH,
    ReasoningLevel.MAX: ReasoningLevel.HIGH,
}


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
        _keep_claude_reasoning_fields(data, provider=provider)
        return

    model_name = target_model or (model.partition("/")[2] if "/" in model else model)
    levels = model_facts.reasoning_levels if model_facts is not None else None
    level, explicit = _extract_reasoning_level(data)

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
        if explicit and level is not None:
            rewritten = apply_claude_reasoning_level(data, level)
            data.clear()
            data.update(rewritten)
        _keep_claude_reasoning_fields(
            data,
            effective_model=effective_model,
            provider=provider,
            level=level if explicit else None,
        )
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


def _keep_claude_reasoning_fields(
    data: dict,
    *,
    effective_model: str | None = None,
    provider: str = "anthropic",
    level: ReasoningLevel | None = None,
) -> None:
    """Keep the thinking fields Claude reads: match each model's adaptive vs budget contract."""
    model_name = (
        (effective_model.partition("/")[2] or effective_model)
        if effective_model
        else ""
    )
    is_adaptive = bool(model_name) and AnthropicConfig.is_adaptive_thinking_model(
        model_name, provider
    )
    supports_legacy = bool(model_name) and AnthropicModelInfo.supports_model_capability(
        model_name, "supports_legacy_thinking", provider
    )
    # Opus 4.5 accepts output_config.effort natively without adaptive thinking, so
    # LiteLLM drops adaptive thinking instead of converting it to a budget.
    needs_budget_for_adaptive = (
        bool(model_name)
        and not is_adaptive
        and AnthropicConfig.model_supports_effort_param(model_name, provider)
    )
    match data.get("thinking"), data.get("output_config"):
        case {"type": "enabled"} as thinking, output_config:
            effort = (
                level.value
                if level is not None and level != ReasoningLevel.OFF
                else (
                    output_config.get("effort")
                    if isinstance(output_config, dict)
                    and isinstance(output_config.get("effort"), str)
                    else None
                )
            )
            if is_adaptive and not supports_legacy and effort is not None:
                adaptive_thinking: dict[str, object] = {"type": "adaptive"}
                if "display" in thinking:
                    adaptive_thinking["display"] = thinking["display"]
                data["thinking"] = adaptive_thinking
                clamped = (
                    ReasoningLevel.LOW.value
                    if effort == ReasoningLevel.MINIMAL.value
                    else effort
                )
                if isinstance(output_config, dict):
                    output_config["effort"] = clamped
                else:
                    data["output_config"] = {"effort": clamped}
            elif isinstance(output_config, dict) and isinstance(
                output_config.get("effort"), str
            ):
                del output_config["effort"]
                if not output_config:
                    data.pop("output_config")
        case (
            {"type": "adaptive"} as thinking,
            {"effort": str(effort)} as output_config,
        ) if needs_budget_for_adaptive and effort in ReasoningLevel:
            budget_thinking: dict[str, object] = {
                "type": "enabled",
                "budget_tokens": THINKING_BUDGET_TOKENS[ReasoningLevel(effort)],
            }
            if "display" in thinking:
                budget_thinking["display"] = thinking["display"]
            data["thinking"] = budget_thinking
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
    allowed_params = data.get("allowed_openai_params") or []
    if "reasoning_effort" not in allowed_params:
        data["allowed_openai_params"] = [*allowed_params, "reasoning_effort"]


def _ollama_think(model_name: str, level: ReasoningLevel) -> bool | str:
    """Return Ollama's ``think`` value: a level for gpt-oss, else on or off.

    LiteLLM degrades gpt-oss xhigh to high and sends gpt-oss "none".
    """
    if level == ReasoningLevel.OFF:
        return False
    if model_name.startswith("gpt-oss"):
        return _GPT_OSS_THINK_LEVELS.get(level, level).value
    return True
