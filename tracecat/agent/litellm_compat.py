"""Monkeypatches for LiteLLM's Anthropic pass-through adapters.

Fixes incompatibilities when routing Anthropic-format requests to non-Anthropic
models:
- Truncates tool_call_id values to OpenAI's 40-character limit.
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

from fastapi import HTTPException
from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import (
    LiteLLMAnthropicMessagesAdapter,
)
from litellm.llms.anthropic.experimental_pass_through.responses_adapters.transformation import (
    LiteLLMAnthropicToResponsesAPIAdapter,
)
from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
from litellm.types.llms.anthropic import (
    AllAnthropicPassThroughMessageValues,
    AnthropicMessagesRequest,
)
from litellm.types.llms.openai import ChatCompletionRequest

logger = logging.getLogger(__name__)

OPENAI_MAX_TOOL_CALL_ID_LENGTH = 40
_TOOL_ID_HASH_LENGTH = 8
_TOOL_ID_PREFIX_LENGTH = OPENAI_MAX_TOOL_CALL_ID_LENGTH - _TOOL_ID_HASH_LENGTH - 1
_SAFE_TOOL_REFERENCE_NAME_RE = re.compile(r"\A[A-Za-z0-9_.:/-]{1,128}\Z")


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

    ProxyBaseLLMRequestProcessing.async_sse_data_generator = staticmethod(  # pyright: ignore[reportAttributeAccessIssue]
        patched_async_sse_data_generator
    )
    _sse_stream_errors_patched = True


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


def apply_patch() -> None:
    """Apply monkeypatches to LiteLLM's Anthropic adapters."""
    _patch_sse_stream_errors()
    original_translate = LiteLLMAnthropicMessagesAdapter.translate_anthropic_to_openai

    def patched_translate_anthropic_to_openai(
        self: LiteLLMAnthropicMessagesAdapter,
        anthropic_message_request: AnthropicMessagesRequest,
        *,
        custom_llm_provider: str | None = None,
    ) -> tuple[ChatCompletionRequest, dict[str, str]]:
        sanitized_request = _strip_defer_loading_from_tools(anthropic_message_request)
        openai_request, tool_name_mapping = original_translate(
            self,
            sanitized_request,
            custom_llm_provider=custom_llm_provider,
        )
        if messages := openai_request.get("messages"):
            _truncate_tool_call_ids_in_messages(messages)
        return openai_request, tool_name_mapping

    LiteLLMAnthropicMessagesAdapter.translate_anthropic_to_openai = (
        patched_translate_anthropic_to_openai
    )

    original_translate_responses_messages = (
        LiteLLMAnthropicToResponsesAPIAdapter.translate_messages_to_responses_input
    )

    def patched_translate_messages_to_responses_input(
        self: LiteLLMAnthropicToResponsesAPIAdapter,
        messages: list[AllAnthropicPassThroughMessageValues],
    ) -> list[dict[str, object]]:
        rewritten = _rewrite_tool_references_as_text(messages)
        return original_translate_responses_messages(self, rewritten)

    LiteLLMAnthropicToResponsesAPIAdapter.translate_messages_to_responses_input = (
        patched_translate_messages_to_responses_input
    )
    logger.info("Applied LiteLLM Anthropic adapter compatibility patches")
