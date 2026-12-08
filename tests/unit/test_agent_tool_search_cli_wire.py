"""Wire-level verification against the bundled Claude Code CLI.

Spins up a local FastMCP HTTP server and a fake Anthropic ``/v1/messages``
endpoint, then runs the real bundled Claude Code CLI to assert:
- <=100 eager path (``ENABLE_TOOL_SEARCH=false``): ``ToolSearch`` is omitted
  and all MCP tools are sent directly in ``tools[]``.
- >100 always-load path (``ENABLE_TOOL_SEARCH=true`` with >100 MCP tools where
  preset-selected tools carry ``_meta["anthropic/alwaysLoad"] = True``):
  ``ToolSearch`` is included, ONLY the ``alwaysLoad`` MCP tools appear in
  turn-1 ``tools[]`` (staying well under OpenAI/Azure/Gemini/Mistral's 128 cap),
  and the remaining MCP tools are deferred into ``messages[]``.

If a future ``claude-agent-sdk`` upgrade drops ``anthropic/alwaysLoad`` support,
this test fails CI immediately.
"""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
import uvicorn
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from fastmcp import FastMCP
from fastmcp.tools.base import Tool, ToolResult
from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import (
    LiteLLMAnthropicMessagesAdapter,
)
from litellm.llms.anthropic.experimental_pass_through.responses_adapters.transformation import (
    LiteLLMAnthropicToResponsesAPIAdapter,
)
from litellm.types.llms.anthropic import AnthropicMessagesRequest

from tracecat.agent.litellm_compat import (
    PROVIDER_MAX_TOOLS_PER_REQUEST,
    apply_patch,
)
from tracecat.agent.runtime.claude_code.runtime import (
    AGENT_TOOL_NAMES,
    DISALLOWED_TOOLS,
    INTERNET_TOOLS,
)
from tracecat.agent.tool_search import (
    ALWAYS_LOAD_MAX_TOOLS,
    ANTHROPIC_ALWAYS_LOAD_META_KEY,
    NON_ANTHROPIC_TOOL_SEARCH_MCP_TOOL_THRESHOLD,
)


class _NoopMCPTool(Tool):
    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        del arguments
        return ToolResult(content="ok")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_fake_anthropic_server(
    *,
    first_turn_tool_search_query: dict[str, Any] | None = None,
) -> tuple[ThreadingHTTPServer, int, list[dict[str, Any]]]:
    recorded: list[dict[str, Any]] = []
    message_turn = [0]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            body = json.loads(raw.decode()) if raw else {}
            recorded.append({"path": self.path, "body": body})

            if "count_tokens" in self.path:
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    b'{"error":{"type":"not_found_error","message":"unsupported"}}'
                )
                return

            message_turn[0] += 1
            emit_tool_search = (
                first_turn_tool_search_query is not None and message_turn[0] == 1
            )

            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if emit_tool_search:
                    events = [
                        (
                            "message_start",
                            {
                                "type": "message_start",
                                "message": {
                                    "id": "msg_wire_1",
                                    "type": "message",
                                    "role": "assistant",
                                    "model": body.get("model", "openai/gpt-6-luna"),
                                    "content": [],
                                    "stop_reason": None,
                                    "stop_sequence": None,
                                    "usage": {"input_tokens": 10, "output_tokens": 10},
                                },
                            },
                        ),
                        (
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": 0,
                                "content_block": {
                                    "type": "tool_use",
                                    "id": "toolu_wire_search_1",
                                    "name": "ToolSearch",
                                    "input": {},
                                },
                            },
                        ),
                        (
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": 0,
                                "delta": {
                                    "type": "input_json_delta",
                                    "partial_json": json.dumps(
                                        first_turn_tool_search_query
                                    ),
                                },
                            },
                        ),
                        (
                            "content_block_stop",
                            {"type": "content_block_stop", "index": 0},
                        ),
                        (
                            "message_delta",
                            {
                                "type": "message_delta",
                                "delta": {
                                    "stop_reason": "tool_use",
                                    "stop_sequence": None,
                                },
                                "usage": {"output_tokens": 10},
                            },
                        ),
                        ("message_stop", {"type": "message_stop"}),
                    ]
                else:
                    events = [
                        (
                            "message_start",
                            {
                                "type": "message_start",
                                "message": {
                                    "id": f"msg_wire_{message_turn[0]}",
                                    "type": "message",
                                    "role": "assistant",
                                    "model": body.get("model", "openai/gpt-6-luna"),
                                    "content": [],
                                    "stop_reason": None,
                                    "stop_sequence": None,
                                    "usage": {"input_tokens": 10, "output_tokens": 2},
                                },
                            },
                        ),
                        (
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": 0,
                                "content_block": {"type": "text", "text": ""},
                            },
                        ),
                        (
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": 0,
                                "delta": {"type": "text_delta", "text": "ok"},
                            },
                        ),
                        (
                            "content_block_stop",
                            {"type": "content_block_stop", "index": 0},
                        ),
                        (
                            "message_delta",
                            {
                                "type": "message_delta",
                                "delta": {
                                    "stop_reason": "end_turn",
                                    "stop_sequence": None,
                                },
                                "usage": {"output_tokens": 2},
                            },
                        ),
                        ("message_stop", {"type": "message_stop"}),
                    ]
                for event_name, payload in events:
                    self.wfile.write(
                        f"event: {event_name}\ndata: {json.dumps(payload)}\n\n".encode()
                    )
                self.wfile.flush()
                return

            resp = {
                "id": f"msg_wire_{message_turn[0]}",
                "type": "message",
                "role": "assistant",
                "model": body.get("model", "openai/gpt-6-luna"),
                "content": (
                    [
                        {
                            "type": "tool_use",
                            "id": "toolu_wire_search_1",
                            "name": "ToolSearch",
                            "input": first_turn_tool_search_query,
                        }
                    ]
                    if emit_tool_search
                    else [{"type": "text", "text": "ok"}]
                ),
                "stop_reason": "tool_use" if emit_tool_search else "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
            encoded = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    port = _free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port, recorded


def _start_mcp_server(
    tool_count: int, always_load_indices: set[int]
) -> tuple[uvicorn.Server, int]:
    mcp = FastMCP("wire-test")
    for idx in range(tool_count):
        meta = (
            {ANTHROPIC_ALWAYS_LOAD_META_KEY: True}
            if idx in always_load_indices
            else None
        )
        mcp.add_tool(
            _NoopMCPTool(
                name=f"core__cases__tool_{idx}",
                description=f"Synthetic tool {idx}.",
                parameters={
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                },
                meta=meta,
            )
        )
    app = mcp.http_app(path="/mcp")
    port = _free_port()
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", loop="asyncio"
    )
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()
    return server, port


async def _wait_for_port(port: int, timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            await writer.wait_closed()
            return
        except OSError:
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(0.05)


async def _capture_message_requests(
    *,
    api_port: int,
    mcp_port: int,
    recorded: list[dict[str, Any]],
    tool_count: int,
    enable_tool_search: str,
    max_turns: int = 1,
) -> list[dict[str, Any]]:
    recorded.clear()
    disallowed = [
        *[t for t in DISALLOWED_TOOLS if t not in AGENT_TOOL_NAMES],
        *INTERNET_TOOLS,
    ]
    # Keep cwd short so macOS TMPDIR does not exceed Claude CLI project path limits.
    with tempfile.TemporaryDirectory(prefix="tc-ts-", dir="/tmp") as tmp:
        cfg_dir = Path(tmp) / "cfg"
        cfg_dir.mkdir()
        options = ClaudeAgentOptions(
            model="openai/gpt-6-luna",
            cwd=Path(tmp),
            permission_mode="bypassPermissions",
            setting_sources=["user"],
            disallowed_tools=disallowed,
            mcp_servers={
                "tracecat": {
                    "type": "http",
                    "url": f"http://127.0.0.1:{mcp_port}/mcp",
                }
            },
            allowed_tools=[
                f"mcp__tracecat__core__cases__tool_{idx}" for idx in range(tool_count)
            ],
            env={
                "CLAUDE_CONFIG_DIR": str(cfg_dir),
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api_port}",
                "ANTHROPIC_AUTH_TOKEN": "synthetic-token",
                "ENABLE_TOOL_SEARCH": enable_tool_search,
                "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
                "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            },
            max_turns=max_turns,
        )
        async with ClaudeSDKClient(options=options) as client:
            await client.query("Say ok.")
            async for _ in client.receive_response():
                pass

    message_reqs = [
        req["body"]
        for req in recorded
        if req["path"].startswith("/v1/messages") and "count_tokens" not in req["path"]
    ]
    assert message_reqs, "expected at least one /v1/messages request from bundled CLI"
    return message_reqs


async def _capture_turn_one_request(
    *,
    api_port: int,
    mcp_port: int,
    recorded: list[dict[str, Any]],
    tool_count: int,
    enable_tool_search: str,
) -> dict[str, Any]:
    return (
        await _capture_message_requests(
            api_port=api_port,
            mcp_port=mcp_port,
            recorded=recorded,
            tool_count=tool_count,
            enable_tool_search=enable_tool_search,
            max_turns=1,
        )
    )[0]


@pytest.mark.anyio
async def test_bundled_cli_eager_below_threshold_and_always_load_above_threshold() -> (
    None
):
    api_server, api_port, recorded = _start_fake_anthropic_server()
    small_mcp_count = 5
    large_mcp_count = NON_ANTHROPIC_TOOL_SEARCH_MCP_TOOL_THRESHOLD + 5  # 105 > 100
    always_load_indices = {0, 1, 2}

    small_mcp, small_mcp_port = _start_mcp_server(small_mcp_count, set())
    large_mcp, large_mcp_port = _start_mcp_server(large_mcp_count, always_load_indices)
    try:
        await asyncio.gather(
            _wait_for_port(small_mcp_port),
            _wait_for_port(large_mcp_port),
        )

        # 1. <=100 eager path: ENABLE_TOOL_SEARCH=false sends all MCP tools directly.
        eager_req = await _capture_turn_one_request(
            api_port=api_port,
            mcp_port=small_mcp_port,
            recorded=recorded,
            tool_count=small_mcp_count,
            enable_tool_search="false",
        )
        eager_tools = [tool.get("name") for tool in eager_req.get("tools", [])]
        assert "ToolSearch" not in eager_tools
        assert {
            name for name in eager_tools if name and name.startswith("mcp__tracecat__")
        } == {
            f"mcp__tracecat__core__cases__tool_{idx}" for idx in range(small_mcp_count)
        }

        # 2. >100 always-load path: ENABLE_TOOL_SEARCH=true keeps total tools
        # well under 128, sends ONLY alwaysLoad MCP tools in tools[], and
        # defers the rest behind ToolSearch.
        deferred_req = await _capture_turn_one_request(
            api_port=api_port,
            mcp_port=large_mcp_port,
            recorded=recorded,
            tool_count=large_mcp_count,
            enable_tool_search="true",
        )
        deferred_tools_raw = deferred_req.get("tools", [])
        deferred_tool_names = [tool.get("name") for tool in deferred_tools_raw]
        assert "ToolSearch" in deferred_tool_names
        assert len(deferred_tools_raw) < 128

        eager_mcp_in_deferred_req = {
            name
            for name in deferred_tool_names
            if name and name.startswith("mcp__tracecat__")
        }
        expected_always_load = {
            f"mcp__tracecat__core__cases__tool_{idx}" for idx in always_load_indices
        }
        assert eager_mcp_in_deferred_req == expected_always_load

        # Always-loaded tools must not carry defer_loading=true on the wire.
        for tool in deferred_tools_raw:
            if tool.get("name") in expected_always_load:
                assert tool.get("defer_loading") is not True

        # Remaining tools appear as deferred announcements in messages[].
        messages_blob = json.dumps(deferred_req.get("messages", []))
        assert "mcp__tracecat__core__cases__tool_3" in messages_blob
        assert f"mcp__tracecat__core__cases__tool_{large_mcp_count - 1}" in (
            messages_blob
        )
    finally:
        api_server.shutdown()
        small_mcp.should_exit = True
        large_mcp.should_exit = True


@pytest.mark.anyio
async def test_bundled_cli_tool_search_followup_stays_within_provider_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turn-2 ToolSearch expansion past 128 tools is capped by litellm_compat."""
    monkeypatch.setattr(
        LiteLLMAnthropicMessagesAdapter,
        "translate_anthropic_to_openai",
        LiteLLMAnthropicMessagesAdapter.translate_anthropic_to_openai,
    )
    monkeypatch.setattr(
        LiteLLMAnthropicToResponsesAPIAdapter,
        "translate_request",
        LiteLLMAnthropicToResponsesAPIAdapter.translate_request,
    )
    monkeypatch.setattr(
        LiteLLMAnthropicToResponsesAPIAdapter,
        "translate_messages_to_responses_input",
        LiteLLMAnthropicToResponsesAPIAdapter.translate_messages_to_responses_input,
    )
    apply_patch()

    total_mcp_tools = 125
    always_load_indices = set(range(ALWAYS_LOAD_MAX_TOOLS))  # 80 eager, 45 deferred
    expected_always_load = {
        f"mcp__tracecat__core__cases__tool_{idx}" for idx in always_load_indices
    }
    expected_discovered = {
        f"mcp__tracecat__core__cases__tool_{idx}"
        for idx in range(ALWAYS_LOAD_MAX_TOOLS, total_mcp_tools)
    }

    api_server, api_port, recorded = _start_fake_anthropic_server(
        first_turn_tool_search_query={"query": "tool_", "max_results": 50}
    )
    mcp_server, mcp_port = _start_mcp_server(total_mcp_tools, always_load_indices)
    try:
        await _wait_for_port(mcp_port)
        requests = await _capture_message_requests(
            api_port=api_port,
            mcp_port=mcp_port,
            recorded=recorded,
            tool_count=total_mcp_tools,
            enable_tool_search="true",
            max_turns=3,
        )
        assert len(requests) >= 2, "expected turn-1 ToolSearch and turn-2 follow-up"
        turn_one, turn_two = requests[0], requests[1]
        turn_one_count = len(turn_one.get("tools", []))
        assert turn_one_count <= PROVIDER_MAX_TOOLS_PER_REQUEST
        # Real CLI expands the 45 discovered tools on top of 80 alwaysLoad + built-ins (>128).
        raw_turn_two_count = len(turn_two.get("tools", []))
        assert raw_turn_two_count > PROVIDER_MAX_TOOLS_PER_REQUEST
        expected_discovered_slots = PROVIDER_MAX_TOOLS_PER_REQUEST - turn_one_count

        turn_two_req = cast(AnthropicMessagesRequest, turn_two)

        # Responses API path (OpenAI): capped at 128, preserves ALL 80 eager
        # alwaysLoad tools (never lost from keyword ToolSearch), fills remaining
        # slots with newly discovered tools, keeps ToolSearch, and rewrites
        # tool_reference blocks to readable text.
        responses_translated = (
            LiteLLMAnthropicToResponsesAPIAdapter().translate_request(turn_two_req)
        )
        responses_tools = responses_translated["tools"]
        assert len(responses_tools) == PROVIDER_MAX_TOOLS_PER_REQUEST
        responses_names = {tool["name"] for tool in responses_tools}
        assert "ToolSearch" in responses_names
        assert expected_always_load <= responses_names
        assert len(responses_names & expected_discovered) == expected_discovered_slots
        outputs = [
            item["output"]
            for item in responses_translated["input"]
            if item.get("type") == "function_call_output"
        ]
        assert any(
            "Loaded tool: mcp__tracecat__core__cases__tool_80" in str(out)
            for out in outputs
        )

        # Chat Completions path (Azure/Gemini/Mistral): capped at 128 with same
        # invariants, and strips defer_loading.
        chat_translated, _ = (
            LiteLLMAnthropicMessagesAdapter().translate_anthropic_to_openai(
                turn_two_req, custom_llm_provider="azure_openai"
            )
        )
        chat_tools = chat_translated.get("tools") or []
        assert len(chat_tools) == PROVIDER_MAX_TOOLS_PER_REQUEST
        chat_names = {tool["function"]["name"] for tool in chat_tools}
        assert "ToolSearch" in chat_names
        assert expected_always_load <= chat_names
        assert len(chat_names & expected_discovered) == expected_discovered_slots
        for tool in chat_tools:
            assert "defer_loading" not in tool["function"].get("parameters", {})

        # Uncapped Chat Completions provider (managed vLLM): preserves all tools.
        vllm_translated, _ = (
            LiteLLMAnthropicMessagesAdapter().translate_anthropic_to_openai(
                turn_two_req, custom_llm_provider="hosted_vllm"
            )
        )
        assert len(vllm_translated.get("tools") or []) == raw_turn_two_count
    finally:
        api_server.shutdown()
        mcp_server.should_exit = True
