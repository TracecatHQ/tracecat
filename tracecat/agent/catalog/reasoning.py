"""Reasoning effort a model runs with, from the level an agent asks for."""

from collections.abc import Collection, Mapping, Sequence
from enum import StrEnum
from functools import lru_cache
from typing import Any

from pydantic import TypeAdapter, ValidationError

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.logger import logger

REASONING_LEVELS_METADATA_KEY = "reasoning_levels"
DEFAULT_REASONING_EFFORT = ReasoningLevel.MEDIUM

_REASONING_LEVELS_ADAPTER = TypeAdapter(tuple[ReasoningLevel, ...])
_LEVEL_ORDER = {level: rank for rank, level in enumerate(ReasoningLevel)}
# Bedrock ARNs whose resource names the model they run.
_BEDROCK_ARN_MODEL_RESOURCES = (":foundation-model/", ":inference-profile/")
# Anthropic rejects a thinking budget below this.
MIN_THINKING_BUDGET_TOKENS = 1024
# Default thinking budget per effort for Claude models that take a token budget.
THINKING_BUDGET_TOKENS = {
    ReasoningLevel.MINIMAL: 1024,
    ReasoningLevel.LOW: 1024,
    ReasoningLevel.MEDIUM: 2048,
    ReasoningLevel.HIGH: 4096,
    ReasoningLevel.XHIGH: 8192,
    ReasoningLevel.MAX: 16384,
}


def without_output_config_effort(output_config: object) -> dict[str, Any]:
    """Return a copy of ``output_config`` without its effort, empty if not an object."""
    if not isinstance(output_config, dict):
        return {}
    return {key: value for key, value in output_config.items() if key != "effort"}


def keep_only_output_config_effort(data: dict[str, Any]) -> None:
    """Trim ``output_config`` to its effort, the one key non-Anthropic routes read."""
    match data.get("output_config"):
        case {"effort": effort}:
            data["output_config"] = {"effort": effort}
        case _:
            data.pop("output_config", None)


def fit_thinking_budget_to_max_tokens(data: dict[str, Any]) -> None:
    """Lower a thinking budget below ``max_tokens``, or turn thinking off when none fits."""
    max_tokens = data.get("max_tokens")
    match data.get("thinking"):
        case {"type": "enabled", "budget_tokens": int(budget)} as thinking if (
            isinstance(max_tokens, int) and budget >= max_tokens
        ):
            data["thinking"] = (
                {"type": "disabled"}
                if max_tokens - 1 < MIN_THINKING_BUDGET_TOKENS
                else {**thinking, "budget_tokens": max_tokens - 1}
            )
        case _:
            pass


class ClaudeThinkingMode(StrEnum):
    """Thinking shape a Claude model accepts on the Anthropic Messages API."""

    ADAPTIVE = "adaptive"
    BUDGET = "budget"
    UNKNOWN = "unknown"


@lru_cache(maxsize=512)
def claude_thinking_mode(model_name: str, provider: str) -> ClaudeThinkingMode:
    """Return whether ``model_name`` on ``provider`` takes adaptive thinking, a budget, or unknown.

    Wraps LiteLLM's Anthropic capability map because catalog snapshots do not
    distinguish adaptive Claude 4.6+ models from budget-only 4.5 models.
    """
    if not model_name or not reads_anthropic_thinking(
        model_provider=provider, model_name=model_name
    ):
        return ClaudeThinkingMode.UNKNOWN
    # Import LiteLLM lazily so non-gateway services importing catalog types do not load it.
    from litellm.llms.anthropic.chat.transformation import AnthropicConfig
    from litellm.llms.anthropic.common_utils import AnthropicModelInfo

    if AnthropicConfig.is_adaptive_thinking_model(model_name, provider):
        return ClaudeThinkingMode.ADAPTIVE
    if AnthropicModelInfo.supports_model_capability(
        model_name, "supports_reasoning", provider
    ):
        return ClaudeThinkingMode.BUDGET
    return ClaudeThinkingMode.UNKNOWN


def apply_claude_reasoning_level(
    data: dict[str, Any],
    level: ReasoningLevel,
    *,
    provider: str,
    model_name: str,
) -> dict[str, Any]:
    """Return a copy of ``data`` with ``level`` written as Claude's Anthropic thinking fields."""
    mode = claude_thinking_mode(model_name, provider)
    rewritten = dict(data)
    rewritten.pop("reasoning_effort", None)
    sent_thinking = data.get("thinking")
    thinking = dict(sent_thinking) if isinstance(sent_thinking, dict) else {}
    output_config = without_output_config_effort(data.get("output_config"))
    max_tokens = data.get("max_tokens")
    budget_ceiling = (
        max_tokens - 1
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool)
        else None
    )
    use_budget = mode is ClaudeThinkingMode.BUDGET or (
        mode is ClaudeThinkingMode.UNKNOWN and thinking.get("type") == "enabled"
    )
    if level == ReasoningLevel.OFF or (
        use_budget
        and budget_ceiling is not None
        and budget_ceiling < MIN_THINKING_BUDGET_TOKENS
    ):
        rewritten["thinking"] = {"type": "disabled"}
    elif use_budget:
        budget = THINKING_BUDGET_TOKENS[level]
        if budget_ceiling is not None:
            budget = min(budget, budget_ceiling)
        rewritten["thinking"] = {**thinking, "type": "enabled", "budget_tokens": budget}
    else:
        thinking.pop("budget_tokens", None)
        rewritten["thinking"] = {**thinking, "type": "adaptive"}
        # Anthropic adaptive effort starts at low.
        output_config["effort"] = (
            ReasoningLevel.LOW.value if level == ReasoningLevel.MINIMAL else level.value
        )
    if output_config:
        rewritten["output_config"] = output_config
    else:
        rewritten.pop("output_config", None)
    fit_thinking_budget_to_max_tokens(rewritten)
    return rewritten


def routes_to_claude(model: str) -> bool:
    """Whether a route model is Claude, the family that reads Anthropic thinking fields.

    Matches LiteLLM's Messages check, which counts every Bedrock ARN as Claude,
    except that an ARN naming another model, such as Nova, is not Claude.
    """
    model = model.lower()
    if "anthropic" in model or "claude" in model:
        return True
    is_bedrock_arn = "arn:" in model and ":bedrock:" in model
    # An application inference profile ARN names no model; LiteLLM reads it as Claude.
    return is_bedrock_arn and not any(
        resource in model for resource in _BEDROCK_ARN_MODEL_RESOURCES
    )


def reads_anthropic_thinking(*, model_provider: str, model_name: str) -> bool:
    """Whether a model reads Anthropic thinking fields, as Claude does.

    ``model_name`` names the model requests reach, which on a cloud row is its
    target, not its display name.
    """
    return routes_to_claude(f"{model_provider}/{model_name}")


def read_reasoning_levels(
    metadata: Mapping[str, Any] | None,
) -> tuple[ReasoningLevel, ...] | None:
    """Return the levels a catalog row's model accepts, or ``None`` if unknown."""
    levels = _read_metadata(
        metadata, REASONING_LEVELS_METADATA_KEY, _REASONING_LEVELS_ADAPTER
    )
    return levels or None


def _read_metadata[T](
    metadata: Mapping[str, Any] | None, key: str, adapter: TypeAdapter[T]
) -> T | None:
    """Return ``metadata[key]`` validated by ``adapter``, or ``None`` if absent or malformed."""
    if not metadata or (raw := metadata.get(key)) is None:
        return None
    try:
        return adapter.validate_python(raw)
    except ValidationError as e:
        logger.warning(
            "Ignoring malformed model metadata",
            key=key,
            error_type=type(e).__name__,
        )
        return None


def _nearest_supported_level(
    requested: ReasoningLevel,
    supported: Sequence[ReasoningLevel] | None,
    *,
    runtime_supported: Collection[ReasoningLevel] | None = None,
) -> tuple[ReasoningLevel, bool]:
    """Return ``(resolved_level, was_rounded)`` for ``requested`` against ``supported``.

    Off-only models stay ``off`` without rounding warnings. Unsupported levels
    above ``off`` drop to the nearest lower non-off supported level, else the
    lowest non-off supported level.
    """
    if supported is not None and set(supported) <= {ReasoningLevel.OFF}:
        return ReasoningLevel.OFF, False
    model_levels = supported if supported is not None else tuple(ReasoningLevel)
    candidates = [
        level
        for level in model_levels
        if runtime_supported is None or level in runtime_supported
    ] or list(model_levels)
    if requested in candidates:
        return requested, False
    if requested != ReasoningLevel.OFF:
        candidates = [
            level for level in candidates if level != ReasoningLevel.OFF
        ] or candidates
    rank = _LEVEL_ORDER.__getitem__
    lower = [level for level in candidates if rank(level) < rank(requested)]
    resolved = max(lower, key=rank) if lower else min(candidates, key=rank)
    return resolved, True


def effective_default_reasoning_level(
    supported: Sequence[ReasoningLevel] | None,
) -> ReasoningLevel:
    """Return the level a model runs at when no reasoning effort is configured.

    Defaults to ``medium``, rounded to the nearest supported level (or ``off``
    for non-reasoning models), matching ``resolve_reasoning_effort``.
    """
    resolved, _ = _nearest_supported_level(DEFAULT_REASONING_EFFORT, supported)
    return resolved


def resolve_reasoning_effort(
    requested: ReasoningLevel,
    supported: Sequence[ReasoningLevel] | None,
    *,
    runtime_supported: Collection[ReasoningLevel] | None = None,
) -> ReasoningLevel:
    """Return the level to send for ``requested`` on a model accepting ``supported``.

    Unsupported levels drop to the nearest lower supported level, else the
    lowest, with a warning; a level above off never drops to off on a reasoning
    model. ``None`` means the model's levels are unknown.
    """
    resolved, rounded = _nearest_supported_level(
        requested, supported, runtime_supported=runtime_supported
    )
    if rounded:
        logger.warning(
            f"Model does not support reasoning effort {requested.value}, "
            f"running {resolved.value}",
            requested_reasoning_effort=requested.value,
            reasoning_effort=resolved.value,
        )
    return resolved
