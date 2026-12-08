from __future__ import annotations

import copy
from types import MappingProxyType
from unittest.mock import patch

import pytest
from claude_agent_sdk.types import AssistantMessage, TextBlock, ThinkingBlock
from pydantic import ValidationError

from tracecat.agent.mcp.metadata import (
    PROXY_TOOL_CALL_ID_KEY,
    PROXY_TOOL_METADATA_KEY,
    sanitize_message_tool_inputs,
    strip_proxy_tool_metadata,
)
from tracecat.agent.types import ClaudeSDKMessageTA


def test_strip_proxy_tool_metadata_removes_internal_key() -> None:
    assert strip_proxy_tool_metadata(
        {
            "url": "https://example.com",
            PROXY_TOOL_METADATA_KEY: {
                PROXY_TOOL_CALL_ID_KEY: "toolu_123",
            },
        }
    ) == {"url": "https://example.com"}


def test_sanitize_message_tool_inputs_strips_claude_tool_use_metadata() -> None:
    message = {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_123",
                "name": "mcp__tracecat-registry__core__http_request",
                "input": {
                    "url": "https://example.com",
                    PROXY_TOOL_METADATA_KEY: {
                        PROXY_TOOL_CALL_ID_KEY: "toolu_123",
                    },
                },
            }
        ],
    }

    sanitized = sanitize_message_tool_inputs(message)

    assert sanitized["content"][0]["input"] == {"url": "https://example.com"}
    assert message["content"][0]["input"][PROXY_TOOL_METADATA_KEY] == {
        PROXY_TOOL_CALL_ID_KEY: "toolu_123"
    }


def test_sanitize_message_tool_inputs_strips_pydantic_tool_call_metadata() -> None:
    message = {
        "kind": "response",
        "parts": [
            {
                "part_kind": "tool-call",
                "tool_name": "core.http_request",
                "tool_call_id": "call_123",
                "args": {
                    "url": "https://example.com",
                    PROXY_TOOL_METADATA_KEY: {
                        PROXY_TOOL_CALL_ID_KEY: "call_123",
                    },
                },
            }
        ],
    }

    sanitized = sanitize_message_tool_inputs(message)

    assert sanitized["parts"][0]["args"] == {"url": "https://example.com"}
    assert message["parts"][0]["args"][PROXY_TOOL_METADATA_KEY] == {
        PROXY_TOOL_CALL_ID_KEY: "call_123"
    }


def test_sanitize_message_tool_inputs_coerces_null_thinking_signature() -> None:
    message = {
        "role": "assistant",
        "model": "custom-model",
        "content": [
            {"type": "thinking", "thinking": "reasoning", "signature": None},
            {"type": "text", "text": "done"},
        ],
    }

    sanitized = sanitize_message_tool_inputs(message)

    assert sanitized["content"][0]["signature"] == ""
    assert message["content"][0]["signature"] is None
    validated = ClaudeSDKMessageTA.validate_python(sanitized)
    assert isinstance(validated, AssistantMessage)
    assert isinstance(validated.content[0], ThinkingBlock)


def test_sanitize_message_tool_inputs_drops_redacted_thinking_blocks() -> None:
    message = {
        "id": "msg_123",
        "type": "message",
        "role": "assistant",
        "model": "custom-model",
        "content": [
            {
                "type": "redacted_thinking",
                "data": "litellm_encrypted_reasoning:opaque",
            },
            {"type": "thinking", "thinking": "reasoning", "signature": "sig"},
            {"type": "text", "text": "done"},
        ],
        "stop_reason": "end_turn",
        "stop_sequence": None,
    }

    with pytest.raises(ValidationError):
        ClaudeSDKMessageTA.validate_python(message)

    sanitized = sanitize_message_tool_inputs(message)

    assert [block["type"] for block in sanitized["content"]] == ["thinking", "text"]
    assert message["content"][0]["type"] == "redacted_thinking"
    validated = ClaudeSDKMessageTA.validate_python(sanitized)
    assert isinstance(validated, AssistantMessage)
    assert isinstance(validated.content[0], ThinkingBlock)
    assert isinstance(validated.content[1], TextBlock)


def test_sanitize_message_tool_inputs_keeps_message_with_only_redacted_thinking() -> (
    None
):
    message = {
        "role": "assistant",
        "model": "custom-model",
        "content": [{"type": "redacted_thinking", "data": "opaque"}],
    }

    validated = ClaudeSDKMessageTA.validate_python(
        sanitize_message_tool_inputs(message)
    )

    assert isinstance(validated, AssistantMessage)
    assert validated.content == []


def test_sanitize_message_tool_inputs_drops_and_logs_unknown_block_types() -> None:
    message = {
        "role": "assistant",
        "model": "custom-model",
        "content": [
            {"type": "future_block", "payload": "opaque"},
            {"type": "text", "text": "done"},
            {"type": "server_tool_use", "id": "srv_1", "name": "advisor", "input": {}},
            {
                "type": "advisor_tool_result",
                "tool_use_id": "srv_1",
                "content": {"type": "advisor_result"},
            },
        ],
    }

    with patch("tracecat.agent.mcp.metadata.logger") as mock_logger:
        sanitized = sanitize_message_tool_inputs(message)

    assert [block["type"] for block in sanitized["content"]] == [
        "text",
        "server_tool_use",
        "advisor_tool_result",
    ]
    mock_logger.warning.assert_called_once()
    assert mock_logger.warning.call_args.kwargs["block_types"] == ["future_block"]
    assert isinstance(ClaudeSDKMessageTA.validate_python(sanitized), AssistantMessage)


def test_sanitize_message_tool_inputs_keeps_supported_user_blocks() -> None:
    message = {
        "role": "user",
        "content": [
            {"type": "text", "text": "hi"},
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"},
        ],
    }

    with patch("tracecat.agent.mcp.metadata.logger") as mock_logger:
        sanitized = sanitize_message_tool_inputs(message)

    assert sanitized == message
    mock_logger.warning.assert_not_called()


def test_sanitize_message_tool_inputs_copy_on_write_preserves_inputs() -> None:
    tool_result_payload = {"records": [{"id": 1, "raw": "x" * 1024}]}
    tool_result_block = {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "content": tool_result_payload,
    }
    text_block = {"type": "text", "text": "summary"}
    thinking_block = {"type": "thinking", "thinking": "plan", "signature": None}
    tool_use_block = {
        "type": "tool_use",
        "id": "toolu_2",
        "name": "mcp__tracecat-registry__core__http_request",
        "input": {
            "url": "https://example.com",
            "nested": {"keep": True},
            PROXY_TOOL_METADATA_KEY: {PROXY_TOOL_CALL_ID_KEY: "toolu_2"},
        },
    }
    part_args = {
        "url": "https://example.com",
        PROXY_TOOL_METADATA_KEY: {PROXY_TOOL_CALL_ID_KEY: "call_1"},
    }
    unchanged_part = {"part_kind": "text", "content": "unchanged"}
    message = {
        "role": "assistant",
        "content": [
            tool_result_block,
            text_block,
            thinking_block,
            {"type": "redacted_thinking", "data": "opaque"},
            tool_use_block,
        ],
        "parts": [
            unchanged_part,
            {
                "part_kind": "tool-call",
                "tool_name": "core.http_request",
                "tool_call_id": "call_1",
                "args": part_args,
            },
        ],
    }
    snapshot = copy.deepcopy(message)

    sanitized = sanitize_message_tool_inputs(message)

    # Input dict and every nested container remain untouched.
    assert message == snapshot
    assert sanitized is not message
    assert sanitized["content"] is not message["content"]
    assert sanitized["parts"] is not message["parts"]

    # Unchanged blocks are reused without deep copying.
    assert sanitized["content"][0] is tool_result_block
    assert sanitized["content"][0]["content"] is tool_result_payload
    assert sanitized["content"][1] is text_block
    assert sanitized["parts"][0] is unchanged_part

    # Modified blocks are shallow-copied and normalized.
    assert sanitized["content"][2] is not thinking_block
    assert sanitized["content"][2]["signature"] == ""
    assert thinking_block["signature"] is None
    assert sanitized["content"][3] is not tool_use_block
    assert sanitized["content"][3]["input"] == {
        "url": "https://example.com",
        "nested": {"keep": True},
    }
    assert PROXY_TOOL_METADATA_KEY in tool_use_block["input"]
    assert sanitized["parts"][1]["args"] == {"url": "https://example.com"}
    assert PROXY_TOOL_METADATA_KEY in part_args


def test_sanitize_message_tool_inputs_unchanged_message_skips_list_copies() -> None:
    tool_result_block = {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "content": [{"large": "payload"}],
    }
    clean_tool_use = {
        "type": "tool_use",
        "id": "toolu_2",
        "name": "mcp__tracecat-registry__core__http_request",
        "input": {"url": "https://example.com"},
    }
    message = {
        "role": "assistant",
        "content": [tool_result_block, clean_tool_use],
        "parts": [
            {
                "part_kind": "tool-call",
                "tool_name": "core.http_request",
                "args": {"url": "https://example.com"},
            }
        ],
    }

    sanitized = sanitize_message_tool_inputs(message)

    assert sanitized == message
    assert sanitized is not message
    assert sanitized["content"] is message["content"]
    assert sanitized["parts"] is message["parts"]


def test_sanitize_message_tool_inputs_coerces_readonly_mapping_inputs() -> None:
    readonly_input = MappingProxyType({"url": "https://example.com"})
    message = {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "mcp__tracecat-registry__core__http_request",
                "input": readonly_input,
            }
        ],
        "parts": [
            {
                "part_kind": "builtin-tool-call",
                "tool_name": "core.http_request",
                "args": readonly_input,
            }
        ],
    }

    sanitized = sanitize_message_tool_inputs(message)

    assert type(sanitized["content"][0]["input"]) is dict
    assert sanitized["content"][0]["input"] == {"url": "https://example.com"}
    assert type(sanitized["parts"][0]["args"]) is dict
    assert sanitized["parts"][0]["args"] == {"url": "https://example.com"}
