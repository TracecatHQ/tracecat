"""Normalize provider usage objects into ``LLMUsage``.

Each inference API reports usage in its own shape. These parsers make the
counts disjoint: input tokens never include cache reads or writes.
"""

import math
from collections.abc import Mapping
from typing import Any

from tracecat.agent.usage.types import LLMUsage


def finite_number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if math.isfinite(value) else None


def _count(value: object) -> int:
    number = finite_number(value)
    return 0 if number is None else max(int(number), 0)


def _details(usage: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    details = usage.get(key)
    return details if isinstance(details, Mapping) else {}


def usage_from_messages(usage: Mapping[str, Any]) -> LLMUsage:
    """Anthropic Messages usage; ``input_tokens`` already excludes cache tokens."""
    return LLMUsage(
        input_tokens=_count(usage.get("input_tokens")),
        output_tokens=_count(usage.get("output_tokens")),
        cache_read_tokens=_count(usage.get("cache_read_input_tokens")),
        cache_write_tokens=_count(usage.get("cache_creation_input_tokens")),
    )


def usage_from_responses(usage: Mapping[str, Any]) -> LLMUsage:
    """OpenAI Responses usage; ``input_tokens`` includes cached tokens."""
    cache_read = _count(_details(usage, "input_tokens_details").get("cached_tokens"))
    return LLMUsage(
        input_tokens=max(_count(usage.get("input_tokens")) - cache_read, 0),
        output_tokens=_count(usage.get("output_tokens")),
        cache_read_tokens=cache_read,
        reasoning_tokens=_count(
            _details(usage, "output_tokens_details").get("reasoning_tokens")
        ),
    )


def usage_from_chat_completions(
    usage: Mapping[str, Any], *, count_total_gap: bool = False
) -> LLMUsage:
    """Chat Completions usage; ``prompt_tokens`` includes cache reads and writes.

    LiteLLM also normalizes Gemini/Vertex ``thoughtsTokenCount`` into
    ``completion_tokens_details.reasoning_tokens``.

    Args:
        usage: The response's ``usage`` object.
        count_total_gap: Count ``total_tokens`` beyond prompt plus completion
            as reasoning output, unless the reported cache tokens account for
            it. Set for direct routes, where Gemini's OpenAI-compatible API
            leaves thinking out of ``completion_tokens``.
    """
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
    completion = _count(usage.get("completion_tokens"))
    reasoning = _count(
        _details(usage, "completion_tokens_details").get("reasoning_tokens")
    )
    gap = _count(usage.get("total_tokens")) - prompt - completion
    # A gap equal to the reported cache tokens is cache left out of prompt_tokens.
    if count_total_gap and gap > 0 and gap != cache_read + cache_write:
        completion += gap
        reasoning = max(reasoning, gap)
    return LLMUsage(
        input_tokens=max(prompt - cache_read - cache_write, 0),
        output_tokens=completion,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        reasoning_tokens=reasoning,
    )
