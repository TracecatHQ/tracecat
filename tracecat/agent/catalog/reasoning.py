"""Reasoning effort a model runs with, from the level an agent asks for."""

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from pydantic import TypeAdapter, ValidationError

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.logger import logger

REASONING_LEVELS_METADATA_KEY = "reasoning_levels"

_REASONING_LEVELS_ADAPTER = TypeAdapter(tuple[ReasoningLevel, ...])
_LEVEL_ORDER = {level: rank for rank, level in enumerate(ReasoningLevel)}


def routes_to_claude(model: str) -> bool:
    """Whether a route model is Claude, the family that reads Anthropic thinking fields.

    Matches LiteLLM's Messages check, including Bedrock application inference
    profile ARNs, which name neither Anthropic nor Claude.
    """
    model = model.lower()
    return (
        "anthropic" in model
        or "claude" in model
        or ("arn:" in model and ":bedrock:" in model)
    )


def read_reasoning_levels(
    metadata: Mapping[str, Any] | None,
) -> tuple[ReasoningLevel, ...] | None:
    """Return the levels a catalog row's model accepts, or ``None`` if unknown."""
    if not metadata or (raw := metadata.get(REASONING_LEVELS_METADATA_KEY)) is None:
        return None
    try:
        levels = _REASONING_LEVELS_ADAPTER.validate_python(raw)
    except ValidationError as e:
        logger.warning("Ignoring malformed model reasoning levels", error=str(e))
        return None
    return levels or None


def resolve_reasoning_effort(
    requested: ReasoningLevel,
    supported: Sequence[ReasoningLevel] | None,
    *,
    model_name: str,
    runtime_supported: Collection[ReasoningLevel] | None = None,
) -> ReasoningLevel:
    """Return the level to send for ``requested`` on a model accepting ``supported``.

    Unsupported levels drop to the nearest lower supported level, else the
    lowest, with a warning; a level above off never drops to off on a reasoning
    model. ``None`` means the model's levels are unknown.
    """
    if supported is not None and set(supported) <= {ReasoningLevel.OFF}:
        return ReasoningLevel.OFF
    model_levels = supported if supported is not None else tuple(ReasoningLevel)
    candidates = [
        level
        for level in model_levels
        if runtime_supported is None or level in runtime_supported
    ] or list(model_levels)
    if requested in candidates:
        return requested
    if requested != ReasoningLevel.OFF:
        candidates = [
            level for level in candidates if level != ReasoningLevel.OFF
        ] or candidates
    rank = _LEVEL_ORDER.__getitem__
    lower = [level for level in candidates if rank(level) < rank(requested)]
    resolved = max(lower, key=rank) if lower else min(candidates, key=rank)
    logger.warning(
        f"Model {model_name} does not support reasoning effort {requested.value}, "
        f"running {resolved.value}",
        model_name=model_name,
        requested_reasoning_effort=requested.value,
        reasoning_effort=resolved.value,
    )
    return resolved
