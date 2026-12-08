"""Deferred tool loading (ToolSearch) policy for the Claude Code runtime.

Claude models reliably call ``ToolSearch`` to load deferred MCP tool schemas.
Non-Claude models can skip ``ToolSearch`` on small tool sets and end the turn
without calling tools, yet OpenAI, Azure OpenAI, Gemini, and Mistral enforce a
hard 128-tool cap per request.

This module centralizes the single policy shared by the Claude Code runtime,
durable workflow token minting, and the trusted MCP server:

- ``bedrock`` stays off unconditionally (#3257): Bedrock APIs and opaque
  inference profiles do not consistently support ``tool_reference`` blocks,
  and Bedrock Converse has no 128-tool cap.
- Claude models on ``anthropic`` or gateway/cloud providers (``vertex_ai``,
  ``openrouter``, ``litellm``, ``custom-model-provider``, etc.) keep tool
  search enabled.
- Other providers disable tool search at or below
  ``NON_ANTHROPIC_TOOL_SEARCH_MCP_TOOL_THRESHOLD`` (100 MCP tools, leaving
  headroom for 12-14 built-in + StructuredOutput tools under the 128 cap).
- Above that threshold, tool search stays enabled to avoid HTTP 400s, and up
  to ``ALWAYS_LOAD_MAX_TOOLS`` (80) explicitly selected preset tools are marked
  with ``anthropic/alwaysLoad`` so core tools load eagerly on turn 1 while
  keeping total initial tools safely below 128.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from typing import cast

from tracecat.agent.common.types import MCPServerConfig, MCPStdioServerConfig
from tracecat.agent.mcp.utils import canonical_mcp_tool_name

# Measured with bundled Claude Code CLI 2.1.283 + Tracecat's disallowed tools:
# 12 built-in + StructuredOutput tools without internet access, 14 with
# WebSearch/WebFetch. Capping eager MCP tools at 100 keeps total tools <= 114,
# safely below the 128-tool hard cap enforced by OpenAI, Azure OpenAI, Gemini,
# and Mistral.
NON_ANTHROPIC_TOOL_SEARCH_MCP_TOOL_THRESHOLD = 100

# When tool search stays on above the threshold for non-Claude models, eagerly
# load at most 80 explicitly selected preset tools (80 + 14 built-ins +
# ToolSearch = 95), leaving ~33 slots for dynamically searched tools before
# LiteLLM's 128-tool request capper in ``tracecat.agent.litellm_compat`` begins
# evicting older/trailing definitions on subsequent turns.
ALWAYS_LOAD_MAX_TOOLS = 80

ANTHROPIC_ALWAYS_LOAD_META_KEY = "anthropic/alwaysLoad"

_CLAUDE_MODEL_NAME_RE = re.compile(r"(?:^|[/.:])claude-", re.IGNORECASE)

# Providers that either never serve Claude models or explicitly disable tool
# search regardless of model name (Bedrock per #3257).
_NON_CLAUDE_TOOL_SEARCH_PROVIDERS = frozenset(
    {"bedrock", "openai", "azure_openai", "gemini", "mistral"}
)


def is_claude_model_family(model_provider: str, model_name: str) -> bool:
    """Return whether ``(model_provider, model_name)`` targets a Claude model.

    Rules:
    - ``bedrock`` always returns ``False`` (disabled per #3257 regardless of
      the underlying model or inference profile).
    - ``openai``, ``azure_openai``, ``gemini``, and ``mistral`` return ``False``
      (never serve Claude models).
    - ``anthropic`` always returns ``True``.
    - Multi-model cloud/gateway providers (``vertex_ai``, ``azure_ai``,
      ``openrouter``, ``litellm``, ``custom-model-provider``, etc.) return
      ``True`` when ``model_name`` identifies a Claude model (e.g.
      ``claude-sonnet-4-5``, ``anthropic/claude-opus-4-6``,
      ``claude-sonnet-4-5@20250929``).
    """
    if model_provider in _NON_CLAUDE_TOOL_SEARCH_PROVIDERS:
        return False
    if model_provider == "anthropic":
        return True
    return bool(_CLAUDE_MODEL_NAME_RE.search(model_name))


def count_stdio_mcp_tools(mcp_servers: Sequence[MCPServerConfig] | None) -> int | None:
    """Count stdio MCP tools the CLI will receive from configured servers.

    Counts every tool present in the server's saved probe (excluding tools
    marked ``status == "missing"``), **including** tools with ``enabled=False``,
    because the CLI connects directly to the stdio server and receives its full
    ``tools/list`` catalog when tool search is disabled.

    Returns ``None`` when any configured stdio MCP server omits saved ``tools``
    summaries (unprobed server with unknown live tool count) so callers fail
    safe and keep deferred tool loading enabled rather than risking a 128-tool
    API rejection.
    """
    if not mcp_servers:
        return 0
    total = 0
    for config in mcp_servers:
        if config.get("type", "http") != "stdio":
            continue
        stdio_config = cast(MCPStdioServerConfig, config)
        discovered_count = stdio_config.get("discovered_tool_count")
        tools = stdio_config.get("tools")
        if discovered_count is None and tools is None:
            return None
        tool_list_count = (
            sum(
                1
                for tool in tools
                if tool.get("name") and tool.get("status", "available") != "missing"
            )
            if tools is not None
            else 0
        )
        total += max(discovered_count or 0, tool_list_count)
    return total


def should_enable_tool_search(
    *,
    model_provider: str,
    model_name: str,
    mcp_tool_count: int | None,
) -> bool:
    """Return whether deferred tool loading should be enabled for an agent scope.

    When ``mcp_tool_count`` is ``None`` (e.g. an unprobed stdio MCP server whose
    live tool count is unknown), non-Bedrock providers keep tool search enabled
    as a fail-safe against provider 128-tool request caps.
    """
    if model_provider == "bedrock":
        return False
    if is_claude_model_family(model_provider, model_name):
        return True
    if mcp_tool_count is None:
        return True
    return mcp_tool_count > NON_ANTHROPIC_TOOL_SEARCH_MCP_TOOL_THRESHOLD


def select_always_load_actions(
    *,
    model_provider: str,
    model_name: str,
    mcp_tool_count: int | None,
    explicit_actions: Sequence[str] | None,
    available_tools: Collection[str],
    max_tools: int = ALWAYS_LOAD_MAX_TOOLS,
) -> list[str]:
    """Select explicitly configured preset tools to mark ``anthropic/alwaysLoad``.

    Only active when tool search is turned on for a non-Claude, non-Bedrock
    model because the scope's MCP tool count exceeds the eager-loading budget.
    Preserves explicit selection order, deduplicates, filters to tools actually
    present in ``available_tools``, and caps at ``max_tools``.
    """
    if (
        max_tools <= 0
        or not explicit_actions
        or not available_tools
        or model_provider == "bedrock"
        or is_claude_model_family(model_provider, model_name)
        or not should_enable_tool_search(
            model_provider=model_provider,
            model_name=model_name,
            mcp_tool_count=mcp_tool_count,
        )
    ):
        return []

    available_canonical = {canonical_mcp_tool_name(name) for name in available_tools}
    selected: list[str] = []
    seen: set[str] = set()
    for name in explicit_actions:
        try:
            canonical = canonical_mcp_tool_name(name)
        except ValueError:
            continue
        if canonical in seen or canonical not in available_canonical:
            continue
        seen.add(canonical)
        selected.append(canonical)
        if len(selected) >= max_tools:
            break
    return selected
