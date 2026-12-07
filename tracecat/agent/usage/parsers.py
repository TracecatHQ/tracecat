"""Normalize provider usage objects into ``LLMUsage``.

Each inference API reports usage in its own shape. These parsers make the
counts disjoint: input tokens never include cache reads or writes.
"""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from tracecat.agent.usage.types import LLMUsage


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return max(int(value), 0)


def _details(usage: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    details = usage.get(key)
    return details if isinstance(details, Mapping) else {}


def _usd(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return Decimal(str(value))


def _reported_cost(usage: Mapping[str, Any]) -> Decimal | None:
    if (cost := _usd(usage.get("cost"))) is None:
        return None
    if usage.get("is_byok") is not True:
        return cost
    # With BYOK, OpenRouter reports its fee as ``cost`` and the upstream apart.
    upstream = _usd(_details(usage, "cost_details").get("upstream_inference_cost"))
    return cost + (upstream or 0)


def usage_from_messages(usage: Mapping[str, Any]) -> LLMUsage:
    """Anthropic Messages usage; ``input_tokens`` already excludes cache tokens."""
    return LLMUsage(
        input_tokens=_count(usage.get("input_tokens")),
        output_tokens=_count(usage.get("output_tokens")),
        cache_read_tokens=_count(usage.get("cache_read_input_tokens")),
        cache_write_tokens=_count(usage.get("cache_creation_input_tokens")),
        reported_cost_usd=_reported_cost(usage),
    )


def usage_from_responses(usage: Mapping[str, Any]) -> LLMUsage:
    """OpenAI Responses usage; ``input_tokens`` includes cached tokens."""
    cache_read = _count(_details(usage, "input_tokens_details").get("cached_tokens"))
    return LLMUsage(
        input_tokens=max(_count(usage.get("input_tokens")) - cache_read, 0),
        output_tokens=_count(usage.get("output_tokens")),
        cache_read_tokens=cache_read,
        reported_cost_usd=_reported_cost(usage),
    )


def usage_from_chat_completions(usage: Mapping[str, Any]) -> LLMUsage:
    """Chat Completions usage; ``prompt_tokens`` includes cache reads and writes."""
    details = _details(usage, "prompt_tokens_details")
    cache_read = _count(details.get("cached_tokens")) or _count(
        usage.get("cache_read_input_tokens")
    )
    # LiteLLM says cache_creation_tokens; OpenRouter says cache_write_tokens.
    cache_write = (
        _count(usage.get("cache_creation_input_tokens"))
        or _count(details.get("cache_creation_tokens"))
        or _count(details.get("cache_write_tokens"))
    )
    prompt = _count(usage.get("prompt_tokens"))
    return LLMUsage(
        input_tokens=max(prompt - cache_read - cache_write, 0),
        output_tokens=_count(usage.get("completion_tokens")),
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        reported_cost_usd=_reported_cost(usage),
    )


def merge_messages_usage(usage: dict[str, Any], event: Mapping[str, Any]) -> bool:
    """Fold one Messages stream event's usage into ``usage``; True if it had any.

    ``message_delta`` counts are cumulative; null fields keep the start values.
    """
    match event:
        case {"type": "message_start", "message": {"usage": dict() as start}}:
            usage.update(start)
        case {"type": "message_delta", "usage": dict() as delta}:
            usage.update(
                {key: value for key, value in delta.items() if value is not None}
            )
        case _:
            return False
    return True
