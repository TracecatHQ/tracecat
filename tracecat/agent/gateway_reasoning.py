"""Send an Anthropic Messages request's thinking level as each model's own parameter.

LiteLLM forwards ``thinking`` and ``output_config.effort`` untranslated to
Claude. For other models it maps thinking to a default effort and reads only a
bare ``reasoning_effort``, which each provider's adapter turns into that
provider's own parameter. Providers it translates wrongly get theirs here.
"""

from __future__ import annotations

import functools

import litellm

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import routes_to_claude
from tracecat.agent.sandbox.llm_reasoning import fit_thinking_budget_to_max_tokens

# Ollama's gpt-oss takes only low, medium and high.
_GPT_OSS_THINK_LEVELS = {
    ReasoningLevel.MINIMAL: ReasoningLevel.LOW,
    ReasoningLevel.XHIGH: ReasoningLevel.HIGH,
    ReasoningLevel.MAX: ReasoningLevel.HIGH,
}
# LiteLLM 1.101.3 turns other Bedrock models' effort into an Anthropic ``thinking`` block.
_BEDROCK_MODELS_READING_REASONING_EFFORT = ("gpt-oss", "openai.gpt-5", "nova-2")


# ``data`` is LiteLLM's proxy request body, whose keys differ per provider and
# call type, so these helpers take it as LiteLLM's own untyped dict.
def send_reasoning_level_as_provider_parameter(
    data: dict, provider: str, *, target_model: str | None = None
) -> None:
    """Rewrite a Messages request's thinking fields into its model's own parameter."""
    model = data.get("model")
    effective_model = f"{provider}/{target_model}" if target_model else model
    if not isinstance(model, str) or (
        isinstance(effective_model, str) and routes_to_claude(effective_model)
    ):
        _keep_claude_reasoning_fields(data)
        return
    match data.get("thinking"), data.get("output_config"):
        case {"type": "adaptive" | "enabled"}, {"effort": str(effort)} if (
            effort in ReasoningLevel
        ):
            level = ReasoningLevel(effort)
        case {"type": "disabled"}, _:
            level = ReasoningLevel.OFF
        case _:
            # Only Claude reads a bare Anthropic effort.
            data.pop("output_config", None)
            if provider == "bedrock":
                # Without a level, LiteLLM sends other Bedrock models an Anthropic thinking block.
                data.pop("thinking", None)
                data.pop("reasoning_effort", None)
            return
    data.pop("thinking")
    data.pop("output_config", None)
    data.pop("reasoning_effort", None)
    model_name = target_model or model.partition("/")[2]
    match provider:
        case "openrouter":
            # LiteLLM 1.101.3 forwards ``reasoning_effort`` only to reasoning-mapped models.
            data["reasoning"] = {"effort": _openai_reasoning_effort(level)}
        case "ollama":
            data["think"] = _ollama_think(model_name, level)
        case "mistral":
            _send_mistral_reasoning_effort(data, model_name, level)
        case "bedrock":
            # LiteLLM rejects Nova 2 "none" and sends it raw to gpt-oss;
            # Nova runs without reasoning by default.
            if level != ReasoningLevel.OFF and any(
                family in model_name
                for family in _BEDROCK_MODELS_READING_REASONING_EFFORT
            ):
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


@functools.cache
def _mistral_supports_reasoning(model_name: str) -> bool:
    # LiteLLM's model map is fixed per version, and this lookup is uncached.
    return litellm.supports_reasoning(model_name, "mistral")


def _send_mistral_reasoning_effort(
    data: dict, model_name: str, level: ReasoningLevel
) -> None:
    """Send Mistral reasoning models the resolved effort; Magistral gets no effort at off."""
    if not _mistral_supports_reasoning(model_name):
        return
    if level == ReasoningLevel.OFF and "magistral" in model_name:
        # LiteLLM 1.101.3 prompts Magistral to reason on any effort, none included.
        return
    # LiteLLM 1.101.3 drops ``reasoning_effort`` for Mistral models unless it is allowed.
    data["reasoning_effort"] = _openai_reasoning_effort(level)
    _allow_reasoning_effort(data)


def _ollama_think(model_name: str, level: ReasoningLevel) -> bool | str:
    """Return Ollama's ``think`` value: a level for gpt-oss, else on or off.

    LiteLLM 1.101.3 reads minimal, xhigh and max as off, and sends gpt-oss "none".
    """
    if level == ReasoningLevel.OFF:
        return False
    if model_name.startswith("gpt-oss"):
        return _GPT_OSS_THINK_LEVELS.get(level, level).value
    return True
