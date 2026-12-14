"""Monkeypatches for LiteLLM's Anthropic pass-through adapters.

Fixes incompatibilities when routing Anthropic-format requests to non-Anthropic
models:
- Truncates tool_call_id values to OpenAI's 40-character limit.
- Enforces the 128-tool per-request cap on translated OpenAI/Azure/Gemini/Mistral
  requests when multi-turn ``ToolSearch`` discovery accumulates tools past 128.
- Strips ``defer_loading`` from tool schemas on the Chat Completions path so
  LiteLLM does not copy it into ``function.parameters``.
- Rewrites ``tool_reference`` parts in ``tool_result`` blocks into readable
  text on the OpenAI Responses API path instead of dropping them to ``""``.
- Emits typed gateway errors raised after an SSE response has started as
  Anthropic ``error`` events instead of aborting the connection.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from typing import Any, cast

import litellm
from fastapi import HTTPException
from litellm.litellm_core_utils import model_cost_table
from litellm.llms.anthropic.messages.adapters.handler import (
    LiteLLMMessagesToCompletionTransformationHandler,
)
from litellm.llms.anthropic.messages.adapters.transformation import (
    LiteLLMAnthropicMessagesAdapter,
)
from litellm.llms.anthropic.messages.responses_adapters.transformation import (
    LiteLLMAnthropicToResponsesAPIAdapter,
)
from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
from litellm.types.llms.anthropic import (
    AllAnthropicPassThroughMessageValues,
    AnthropicMessagesRequest,
)
from litellm.types.llms.openai import ChatCompletionRequest

from tracecat.agent.tool_search import is_claude_model_family

logger = logging.getLogger(__name__)

OPENAI_MAX_TOOL_CALL_ID_LENGTH = 40
PROVIDER_MAX_TOOLS_PER_REQUEST = 128
_TOOL_ID_HASH_LENGTH = 8
_TOOL_ID_PREFIX_LENGTH = OPENAI_MAX_TOOL_CALL_ID_LENGTH - _TOOL_ID_HASH_LENGTH - 1
_SAFE_TOOL_REFERENCE_NAME_RE = re.compile(r"\A[A-Za-z0-9_.:/-]{1,128}\Z")
# Fail-safe 128-tool cap: cap translated requests unless the target is a
# known-uncapped provider or Claude-family model. Over-capping an uncapped
# route only trims a few deferred tools on rare >128 turns, whereas
# under-capping an OpenAI/Azure/Gemini/Mistral-backed route (including through
# litellm_proxy or an unknown/empty provider) fails the entire turn with HTTP 400.
_UNCAPPED_TOOL_PROVIDERS = frozenset(
    {
        "anthropic",
        "bedrock",
        "bedrock_converse",
        "hosted_vllm",
        "ollama_chat",
    }
)
# LiteLLM omits ``supports_minimal_reasoning_effort`` on the flash-lite alias
# and has no Vertex entry for it, though the model accepts ``thinkingLevel: "minimal"``.
_GEMINI_MINIMAL_EFFORT_ALIASES = (
    "gemini-flash-lite-latest",
    "gemini/gemini-flash-lite-latest",
)
_VERTEX_GEMINI_MINIMAL_EFFORT_ALIASES = {
    "vertex_ai/gemini-flash-lite-latest": "gemini/gemini-flash-lite-latest",
}
_patched_chat_translate: Any = None
_patched_responses_request: Any = None
_patched_responses_messages: Any = None
_patched_normalize_reasoning_effort: Any = None


def truncate_tool_call_id(tool_id: str) -> str:
    """Truncate a tool_call_id to fit OpenAI's 40-character limit."""
    if len(tool_id) <= OPENAI_MAX_TOOL_CALL_ID_LENGTH:
        return tool_id
    id_hash = hashlib.sha256(tool_id.encode()).hexdigest()[:_TOOL_ID_HASH_LENGTH]
    return f"{tool_id[:_TOOL_ID_PREFIX_LENGTH]}_{id_hash}"


def _truncate_tool_call_ids_in_messages(messages: Sequence[Any]) -> None:
    """Truncate tool_call IDs in-place across OpenAI-format messages."""
    id_mapping: dict[str, str] = {}
    for msg in messages:
        if msg.get("role") == "assistant" and (tool_calls := msg.get("tool_calls")):
            for tool_call in tool_calls:
                original_id = tool_call.get("id", "")
                if len(original_id) > OPENAI_MAX_TOOL_CALL_ID_LENGTH:
                    id_mapping[original_id] = truncate_tool_call_id(original_id)

    if not id_mapping:
        return

    for msg in messages:
        if msg.get("role") == "assistant" and (tool_calls := msg.get("tool_calls")):
            for tool_call in tool_calls:
                original_id = tool_call.get("id", "")
                if original_id in id_mapping:
                    tool_call["id"] = id_mapping[original_id]
        elif msg.get("role") == "tool":
            original_id = msg.get("tool_call_id", "")
            if original_id in id_mapping:
                msg["tool_call_id"] = id_mapping[original_id]

    logger.info(
        "Truncated %d tool_call_id(s) for OpenAI compatibility", len(id_mapping)
    )


def _sse_error_event(exc: HTTPException) -> str:
    error_type = getattr(exc, "type", None)
    payload = {
        "type": "error",
        "error": {
            "type": error_type if isinstance(error_type, str) else "api_error",
            "message": str(exc.detail),
        },
    }
    return f"event: error\ndata: {json.dumps(payload)}\n\n"


async def _http_errors_as_sse_events(
    stream: AsyncGenerator[str, None],
) -> AsyncGenerator[str, None]:
    """Emit an ``HTTPException`` raised mid-stream as an SSE ``error`` event.

    LiteLLM re-raises the exception returned by ``async_post_call_failure_hook``
    even after the response headers were sent, so Starlette can only drop the
    connection and downstream clients lose the error type.
    """
    async with aclosing(stream):
        try:
            async for chunk in stream:
                yield chunk
        except HTTPException as exc:
            yield _sse_error_event(exc)


_sse_stream_errors_patched = False


def _patch_sse_stream_errors() -> None:
    global _sse_stream_errors_patched
    if _sse_stream_errors_patched:
        return
    original = ProxyBaseLLMRequestProcessing.async_sse_data_generator

    def patched_async_sse_data_generator(
        *args: Any, **kwargs: Any
    ) -> AsyncGenerator[str, None]:
        return _http_errors_as_sse_events(original(*args, **kwargs))

    ProxyBaseLLMRequestProcessing.async_sse_data_generator = staticmethod(  # ty: ignore[invalid-assignment]
        patched_async_sse_data_generator
    )
    _sse_stream_errors_patched = True


def _iter_recent_message_tool_names(messages: Sequence[Any]) -> list[str]:
    """Return tool names referenced in ``messages`` from newest turn to oldest.

    Walks ``messages`` in reverse chronological order so the latest
    ``ToolSearch`` ``tool_reference`` matches and recently called ``tool_use``
    tools take precedence over older search results. Within a single
    ``tool_result``, ``tool_reference`` entries keep their search-rank order.
    """
    ordered: list[str] = []
    seen: set[str] = set()

    def _record(name: Any) -> None:
        if isinstance(name, str) and name and name not in seen:
            seen.add(name)
            ordered.append(name)

    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        if role == "user":
            for block in reversed(content):
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                inner = block.get("content")
                if not isinstance(inner, list):
                    continue
                for part in inner:
                    if isinstance(part, dict) and part.get("type") == "tool_reference":
                        _record(part.get("tool_name"))
        elif role == "assistant":
            for block in reversed(content):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    _record(block.get("name"))
    return ordered


def _provider_enforces_tool_cap(
    *,
    model: str,
    custom_llm_provider: str | None,
) -> bool:
    """Return whether the target provider should be capped at 128 tools.

    Fails safe: caps by default (including ``litellm_proxy`` and unknown/empty
    providers), exempting only known-uncapped providers and Claude-family models.
    """
    provider = (
        custom_llm_provider or (model.split("/", 1)[0] if "/" in model else "")
    ).lower()
    if provider in _UNCAPPED_TOOL_PROVIDERS:
        return False
    return not is_claude_model_family(provider, model)


def _cap_tools_for_provider(
    request: AnthropicMessagesRequest,
    *,
    max_tools: int = PROVIDER_MAX_TOOLS_PER_REQUEST,
    custom_llm_provider: str | None = None,
) -> AnthropicMessagesRequest:
    """Enforce the provider's per-request tool cap after ToolSearch expansion.

    The bundled Claude Code CLI accumulates discovered deferred tools across
    turns without evicting earlier matches. OpenAI, Azure OpenAI, Gemini, and
    Mistral reject requests with more than 128 tools, whereas self-hosted
    providers (such as ``hosted_vllm`` and ``ollama_chat``) and Bedrock have no
    128-tool cap.

    When a capped provider's translated request exceeds ``max_tools``, keep:
    1. Any tool pinned by ``tool_choice``.
    2. Built-in / non-MCP tools (including ``ToolSearch`` and ``StructuredOutput``).
    3. Eager (non-deferred / ``alwaysLoad``) tools. Bundled CLI ``2.1.283``
       excludes eager tools from its deferred search pool, so evicting them
       would make them unreachable by keyword ``ToolSearch``; keeping them
       ahead of deferred tools also stabilizes the prompt-cache prefix.
    4. Deferred tools most recently discovered (``tool_reference``) or called
       (``tool_use``), which remain re-discoverable via ``ToolSearch`` if
       evicted later.
    5. Any remaining tools in original order.

    Surviving tools are emitted in their original relative order to preserve
    prompt-cache prefix stability.
    """
    model = str(request.get("model") or "")
    if not _provider_enforces_tool_cap(
        model=model,
        custom_llm_provider=custom_llm_provider,
    ):
        return request
    tools = request.get("tools")
    if not isinstance(tools, list) or len(tools) <= max_tools:
        return request

    name_to_indices: dict[str, list[int]] = {}
    for idx, tool in enumerate(tools):
        if isinstance(tool, dict):
            name = tool.get("name")
            if isinstance(name, str) and name:
                name_to_indices.setdefault(name, []).append(idx)

    kept_indices: set[int] = set()

    def _keep_index(idx: int) -> None:
        if len(kept_indices) < max_tools:
            kept_indices.add(idx)

    def _keep_name(name: str, *, only_eager: bool = False) -> None:
        for idx in name_to_indices.get(name, ()):
            if only_eager and (
                isinstance(tools[idx], dict) and tools[idx].get("defer_loading") is True
            ):
                continue
            _keep_index(idx)

    # 1. Explicit tool_choice target must never be evicted.
    tool_choice = request.get("tool_choice")
    if (
        isinstance(tool_choice, dict)
        and tool_choice.get("type") == "tool"
        and isinstance(forced_name := tool_choice.get("name"), str)
    ):
        _keep_name(forced_name)

    # 2. Built-in / non-MCP tools (ToolSearch, StructuredOutput, Bash, etc.).
    for idx, tool in enumerate(tools):
        name = tool.get("name") if isinstance(tool, dict) else None
        if not (isinstance(name, str) and name.startswith("mcp__")):
            _keep_index(idx)

    messages = request.get("messages")
    recent_names = (
        _iter_recent_message_tool_names(messages) if isinstance(messages, list) else []
    )

    # 3. Eager (non-deferred / alwaysLoad) tools — prioritized before deferred
    # tools because the CLI excludes eager tools from keyword ToolSearch.
    if len(kept_indices) < max_tools:
        for name in recent_names:
            _keep_name(name, only_eager=True)
            if len(kept_indices) >= max_tools:
                break
    if len(kept_indices) < max_tools:
        for idx, tool in enumerate(tools):
            if not (isinstance(tool, dict) and tool.get("defer_loading") is True):
                _keep_index(idx)
                if len(kept_indices) >= max_tools:
                    break

    # 4. Recently discovered (tool_reference) and called (tool_use) deferred tools.
    if len(kept_indices) < max_tools:
        for name in recent_names:
            _keep_name(name)
            if len(kept_indices) >= max_tools:
                break

    # 5. Any remaining tools in original order.
    if len(kept_indices) < max_tools:
        for idx in range(len(tools)):
            _keep_index(idx)
            if len(kept_indices) >= max_tools:
                break

    capped_tools = [tool for idx, tool in enumerate(tools) if idx in kept_indices]
    logger.warning(
        "Capped outgoing tool definitions from %d to %d (dropped %d) to stay within provider limit",
        len(tools),
        len(capped_tools),
        len(tools) - len(capped_tools),
    )
    return cast(AnthropicMessagesRequest, {**request, "tools": capped_tools})


def _strip_defer_loading_from_tools(
    request: AnthropicMessagesRequest,
) -> AnthropicMessagesRequest:
    """Remove Anthropic-only ``defer_loading`` keys before OpenAI Chat translation.

    LiteLLM's Chat Completions adapter merges unrecognized tool keys into
    ``function.parameters``, polluting the JSON schema sent to OpenAI, Azure,
    Gemini, and Mistral.
    """
    tools = request.get("tools")
    if not tools or not any(
        isinstance(tool, dict) and "defer_loading" in tool for tool in tools
    ):
        return request
    sanitized_tools = [
        {k: v for k, v in tool.items() if k != "defer_loading"}
        if isinstance(tool, dict) and "defer_loading" in tool
        else tool
        for tool in tools
    ]
    return cast(AnthropicMessagesRequest, {**request, "tools": sanitized_tools})


def _rewrite_tool_references_as_text(
    messages: list[AllAnthropicPassThroughMessageValues],
) -> list[AllAnthropicPassThroughMessageValues]:
    """Convert ``tool_reference`` parts in ``tool_result`` blocks into text.

    LiteLLM's Anthropic-to-Responses adapter drops non-text/image/document parts
    inside ``tool_result`` content lists, turning ``ToolSearch`` outputs into an
    empty string on the OpenAI Responses API path.
    """
    rewritten_messages: list[Any] | None = None
    for msg_idx, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue

        rewritten_blocks: list[Any] | None = None
        for block_idx, block in enumerate(content):
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            inner = block.get("content")
            if not isinstance(inner, list) or not any(
                isinstance(part, dict) and part.get("type") == "tool_reference"
                for part in inner
            ):
                continue

            new_inner = [
                {
                    "type": "text",
                    "text": (
                        f"Loaded tool: {tool_name}"
                        if _SAFE_TOOL_REFERENCE_NAME_RE.fullmatch(
                            tool_name := str(part.get("tool_name") or "").strip()
                        )
                        else "Loaded tool"
                    ),
                }
                if isinstance(part, dict) and part.get("type") == "tool_reference"
                else part
                for part in inner
            ]
            if rewritten_blocks is None:
                rewritten_blocks = list(content)
            rewritten_blocks[block_idx] = {**block, "content": new_inner}

        if rewritten_blocks is not None:
            if rewritten_messages is None:
                rewritten_messages = list(messages)
            rewritten_messages[msg_idx] = {**msg, "content": rewritten_blocks}

    return rewritten_messages if rewritten_messages is not None else messages


def _patch_model_cost_reasoning_capabilities() -> None:
    updated = False
    for key in _GEMINI_MINIMAL_EFFORT_ALIASES:
        entry = litellm.model_cost.get(key)
        if isinstance(entry, dict) and not entry.get(
            "supports_minimal_reasoning_effort"
        ):
            entry["supports_minimal_reasoning_effort"] = True
            updated = True
    for vertex_key, source_key in _VERTEX_GEMINI_MINIMAL_EFFORT_ALIASES.items():
        existing = litellm.model_cost.get(vertex_key)
        if isinstance(existing, dict):
            if not existing.get("supports_minimal_reasoning_effort"):
                existing["supports_minimal_reasoning_effort"] = True
                updated = True
        elif isinstance(source := litellm.model_cost.get(source_key), dict):
            litellm.model_cost[vertex_key] = {
                **source,
                "litellm_provider": "vertex_ai",
                "supports_minimal_reasoning_effort": True,
            }
            updated = True
    if updated:
        model_cost_table.changed_in_place()


def apply_patch() -> None:
    """Apply monkeypatches to LiteLLM's Anthropic adapters."""
    global \
        _patched_chat_translate, \
        _patched_responses_request, \
        _patched_responses_messages, \
        _patched_normalize_reasoning_effort
    _patch_sse_stream_errors()
    _patch_model_cost_reasoning_capabilities()

    if (
        LiteLLMAnthropicMessagesAdapter.translate_anthropic_to_openai
        is not _patched_chat_translate
    ):
        original_translate = (
            LiteLLMAnthropicMessagesAdapter.translate_anthropic_to_openai
        )

        def patched_translate_anthropic_to_openai(
            self: LiteLLMAnthropicMessagesAdapter,
            anthropic_message_request: AnthropicMessagesRequest,
            **kwargs: Any,
        ) -> tuple[ChatCompletionRequest, dict[str, str]]:
            capped_request = _cap_tools_for_provider(
                anthropic_message_request,
                custom_llm_provider=kwargs.get("custom_llm_provider"),
            )
            sanitized_request = _strip_defer_loading_from_tools(capped_request)
            openai_request, tool_name_mapping = original_translate(
                self, sanitized_request, **kwargs
            )
            if messages := openai_request.get("messages"):
                _truncate_tool_call_ids_in_messages(messages)
            return openai_request, tool_name_mapping

        _patched_chat_translate = patched_translate_anthropic_to_openai
        LiteLLMAnthropicMessagesAdapter.translate_anthropic_to_openai = (
            patched_translate_anthropic_to_openai
        )

    if (
        LiteLLMAnthropicToResponsesAPIAdapter.translate_request
        is not _patched_responses_request
    ):
        original_translate_responses_request = (
            LiteLLMAnthropicToResponsesAPIAdapter.translate_request
        )

        def patched_translate_responses_request(
            self: LiteLLMAnthropicToResponsesAPIAdapter,
            anthropic_request: AnthropicMessagesRequest,
            *args: Any,
            **kwargs: Any,
        ) -> dict[str, Any]:
            # Responses API adapter only handles OpenAI / Azure OpenAI routes,
            # both of which enforce the 128-tool cap.
            capped_request = _cap_tools_for_provider(
                anthropic_request,
                custom_llm_provider="openai",
            )
            return original_translate_responses_request(
                self, capped_request, *args, **kwargs
            )

        _patched_responses_request = patched_translate_responses_request
        LiteLLMAnthropicToResponsesAPIAdapter.translate_request = (
            patched_translate_responses_request
        )

    if (
        LiteLLMAnthropicToResponsesAPIAdapter.translate_messages_to_responses_input
        is not _patched_responses_messages
    ):
        original_translate_responses_messages = (
            LiteLLMAnthropicToResponsesAPIAdapter.translate_messages_to_responses_input
        )

        def patched_translate_messages_to_responses_input(
            self: LiteLLMAnthropicToResponsesAPIAdapter,
            messages: list[AllAnthropicPassThroughMessageValues],
        ) -> list[dict[str, object]]:
            rewritten = _rewrite_tool_references_as_text(messages)
            return original_translate_responses_messages(self, rewritten)

        _patched_responses_messages = patched_translate_messages_to_responses_input
        LiteLLMAnthropicToResponsesAPIAdapter.translate_messages_to_responses_input = (
            patched_translate_messages_to_responses_input
        )

    if (
        LiteLLMMessagesToCompletionTransformationHandler._normalize_reasoning_effort
        is not _patched_normalize_reasoning_effort
    ):
        original_normalize_reasoning_effort = (
            LiteLLMMessagesToCompletionTransformationHandler._normalize_reasoning_effort
        )

        def patched_normalize_reasoning_effort(
            completion_kwargs: Any,
        ) -> None:
            # Wildcard Azure deployments carry empty model_info on the Router;
            # resolve effort support from ``base_model`` when provided.
            base_model = completion_kwargs.get("base_model")
            if isinstance(base_model, str) and base_model:
                original_model = completion_kwargs.get("model")
                completion_kwargs["model"] = base_model
                try:
                    original_normalize_reasoning_effort(completion_kwargs)
                finally:
                    if original_model is not None:
                        completion_kwargs["model"] = original_model
                return
            original_normalize_reasoning_effort(completion_kwargs)

        _patched_normalize_reasoning_effort = patched_normalize_reasoning_effort
        LiteLLMMessagesToCompletionTransformationHandler._normalize_reasoning_effort = (  # ty: ignore[invalid-assignment] -- staticmethod monkeypatch
            staticmethod(patched_normalize_reasoning_effort)
        )

    logger.info("Applied LiteLLM Anthropic adapter compatibility patches")
