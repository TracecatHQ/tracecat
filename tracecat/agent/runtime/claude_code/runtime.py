"""Claude Agent Runtime for sandboxed execution.

This module provides ClaudeAgentRuntime, a stateless runtime designed to run
inside an NSJail sandbox without database access. All I/O happens via Unix sockets.

Key design principles:
- No database imports (no SQLAlchemy, no DB services)
- Minimal runtime imports
- Minimal import footprint for fast cold start
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any, Literal, Protocol, cast

import orjson
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    HookMatcher,
    SandboxSettings,
    Transport,
)
from claude_agent_sdk.types import (
    AgentDefinition,
    AssistantMessage,
    HookContext,
    HookEvent,
    HookInput,
    McpHttpServerConfig,
    McpServerConfig,
    McpStdioServerConfig,
    PreToolUseHookSpecificOutput,
    ResultMessage,
    StreamEvent,
    SyncHookJSONOutput,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from tracecat.agent.common.config import (
    AGENT_RUNTIME_PROTECTED_ENV_VARS,
    TRACECAT__AGENT_MCP_BRIDGE_PORT,
    TRACECAT__AGENT_MCP_SOCKET_PATH,
    TRACECAT__EXECUTOR_BACKEND,
    is_agent_runtime_protected_env_var,
)
from tracecat.agent.common.exceptions import (
    AgentPreparationError,
    AgentSandboxProcessExitError,
)
from tracecat.agent.common.output_format import build_sdk_output_format
from tracecat.agent.common.protocol import RuntimeInitPayload
from tracecat.agent.common.socket_io import MAX_PAYLOAD_SIZE
from tracecat.agent.common.stream_types import (
    StreamEventType,
    ToolCallContent,
    UnifiedStreamEvent,
)
from tracecat.agent.common.tool_inputs import (
    AGENT_TOOL_NAMES,
    sanitize_agent_tool_input,
)
from tracecat.agent.common.types import (
    MCPServerConfig,
    MCPServerToolSummary,
    MCPStdioServerConfig,
    MCPToolDefinition,
    SandboxAgentConfig,
    SessionLine,
    requires_sandbox_internet_access,
)
from tracecat.agent.error_policy import (
    AGENT_SANDBOX_RESOURCE_LIMIT_EXIT_CODES,
    agent_runtime_failure,
)
from tracecat.agent.gateway_providers import is_gateway_provider
from tracecat.agent.llm_routing import (
    get_agent_request_model,
    get_agent_target_model_name,
    get_subagent_request_model,
)
from tracecat.agent.mcp.metadata import (
    PROXY_TOOL_CALL_ID_KEY,
    PROXY_TOOL_METADATA_KEY,
)
from tracecat.agent.mcp.utils import (
    LEGACY_REGISTRY_MCP_SERVER_NAME,
    MCP_TOOL_NAME_RE,
    REGISTRY_MCP_SERVER_NAME,
    action_name_to_mcp_tool_name,
    normalize_mcp_tool_name,
    sanitize_tool_description,
)
from tracecat.agent.runtime.claude_code.adapter import ClaudeSDKAdapter
from tracecat.agent.runtime.claude_code.builtin_recorder import (
    BuiltinToolCall,
    BuiltinToolRecorder,
    McpBuiltinToolRecorder,
)
from tracecat.agent.runtime.claude_code.reasoning import (
    claude_code_effort,
    claude_code_reasoning_options,
    claude_code_thinking_level,
)
from tracecat.agent.runtime.claude_code.session_lines import (
    APPROVAL_CONTINUATION_PROMPT,
    is_approval_continuation_prompt_line,
    is_meta_session_line,
    is_model_context_session_line,
    is_synthetic_session_line,
)
from tracecat.agent.runtime.claude_code.transport import SandboxedCLITransport
from tracecat.agent.tool_search import (
    ALWAYS_LOAD_MAX_TOOLS,
    count_stdio_mcp_tools,
    is_claude_model_family,
    should_enable_tool_search,
)
from tracecat.integrations.mcp_validation import sanitize_mcp_command_args
from tracecat.logger import logger
from tracecat.process_env import is_loader_env_var
from tracecat.runtime.errors import RuntimeErrorClassification
from tracecat.sandbox.exceptions import SandboxFileSafetyError
from tracecat.sandbox.file_io import (
    atomic_write_file_beneath,
    read_complete_lines_beneath,
    regular_file_size_beneath,
)

CLAUDE_PROJECT_DIR_MAX_LENGTH = 200
# Headroom reserved for session-envelope metadata when checking whether a
# serialized session line still fits inside a MAX_PAYLOAD_SIZE socket frame.
_SESSION_FRAME_MARGIN = 4096
# Send a batch once it reaches either bound, so a large session file isn't
# held in memory (and persisted) as one batch of decoded lines.
_SESSION_BATCH_MAX_BYTES = 4 * 1024 * 1024
_SESSION_BATCH_MAX_LINES = 500
MODEL_REQUEST_FAILED_MESSAGE = (
    "The model request failed after retries. Please retry the agent execution."
)
CLAUDE_PROJECT_DIR_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9]")
LOG_PREVIEW_CHARS = 8000
ROOT_MESSAGE_DONE_TIMEOUT_SECONDS = 120.0
# The approval hook may wait ROOT_MESSAGE_DONE_TIMEOUT_SECONDS for the root
# message to finish, then interrupt (an SDK control request with its own 60 s
# timeout), before it denies the call. The hook must outlive both: the CLI's
# default hook timeout (60 s) would otherwise give up before the deny.
PRE_TOOL_USE_HOOK_TIMEOUT_SECONDS = ROOT_MESSAGE_DONE_TIMEOUT_SECONDS + 90.0
BUILTIN_RECORD_HOOK_TIMEOUT_SECONDS = 30.0
# The final structured reply arrives as a tool call: it is the answer, so it
# is neither recorded nor refused.
UNRECORDED_BUILTIN_TOOLS = frozenset({"StructuredOutput"})


def _claude_project_dir_name(cwd: Path) -> str:
    """Return the project directory name Claude uses for a runtime cwd.

    This mirrors claude-agent-sdk's private ``_sanitize_path`` helper for short
    paths. Long paths are rejected because Claude CLI and SDK hash suffixes can
    diverge, which would make session persistence non-deterministic.
    """
    sanitized = CLAUDE_PROJECT_DIR_SANITIZE_RE.sub("-", str(cwd))
    if len(sanitized) > CLAUDE_PROJECT_DIR_MAX_LENGTH:
        raise AgentPreparationError(
            "Claude runtime cwd is too long for deterministic session persistence: "
            f"sanitized path length {len(sanitized)} exceeds "
            f"{CLAUDE_PROJECT_DIR_MAX_LENGTH}. Shorten TMPDIR or the runtime cwd."
        )
    return sanitized


def _ensure_supported_claude_project_dir_name(cwd: Path) -> None:
    """Ensure Claude can persist sessions under the runtime cwd."""
    _claude_project_dir_name(cwd)


def _preview_text(text: str, *, limit: int = LOG_PREVIEW_CHARS) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... [truncated]"


class RuntimeEventWriter(Protocol):
    """Protocol for runtime event delivery."""

    async def send_stream_event(self, event: UnifiedStreamEvent) -> None:
        """Send a unified stream event."""

    async def send_session_lines(
        self, sdk_session_id: str, lines: Sequence[SessionLine]
    ) -> None:
        """Persist raw Claude session lines, in order, all or none."""

    async def send_result(
        self,
        usage: dict[str, Any] | None = None,
        num_turns: int | None = None,
        duration_ms: int | None = None,
        output: Any = None,
    ) -> None:
        """Send the final Claude result."""

    async def send_error(
        self,
        error: str,
        *,
        classification: RuntimeErrorClassification | None = None,
        cause: BaseException | None = None,
    ) -> None:
        """Send a terminal runtime error with optional trusted attribution."""

    async def send_done(self) -> None:
        """Signal that the runtime turn is complete."""

    async def send_log(self, level: str, message: str, **extra: object) -> None:
        """Send a structured runtime log event."""


def _sandbox_process_exit_error(
    transport: Transport | None,
) -> AgentSandboxProcessExitError | None:
    """Rebuild the typed process failure the SDK erased from its exception.

    Only a resource-limit exit code counts. Rebuilding for any other code would
    replace the propagating exception's type without changing its
    classification, so a genuinely typed failure raised late in the turn --
    ``AgentSandboxValidationError``, say -- would reach the activity as a
    process exit and lose its own attribution.
    """
    if not TRACECAT__EXECUTOR_BACKEND.uses_nsjail:
        # Without a jail no rlimit was installed, so the exit code carries no
        # resource-limit meaning. A direct process that aborts or that the host
        # OOM-kills is a platform failure, and attributing it to the caller
        # would name a cap this deployment never enforced.
        return None
    if not isinstance(transport, SandboxedCLITransport):
        return None
    exit_code = transport.exit_code
    if exit_code is None or exit_code not in AGENT_SANDBOX_RESOURCE_LIMIT_EXIT_CODES:
        return None
    return AgentSandboxProcessExitError(exit_code)


@dataclass(frozen=True, slots=True)
class _PreparedResumeAndMCP:
    resume_session_id: str | None
    fork_session: bool
    mcp_servers: dict[str, McpServerConfig]


@dataclass(frozen=True, slots=True)
class _StdioMCPServerSpec:
    servers: dict[str, McpStdioServerConfig]
    tools_by_server: dict[str, list[MCPServerToolSummary]]
    # Full runtime tool names (mcp__{server}__{tool}) that still carry a
    # requires_approval policy. Approvals are unsupported for stdio MCP tools
    # (the subprocess is gone by approval time), so these are hard-denied at
    # PreToolUse rather than routed into the approval request flow.
    blocked_approval_tools: set[str]


def _configure_claude_sdk_process_env() -> None:
    """Prime process-level SDK env before ClaudeSDKClient.connect().

    The SDK checks this flag from ``os.environ`` during connect, before it merges
    ``ClaudeAgentOptions.env`` into the child process environment.
    """
    if "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK" not in os.environ:
        os.environ["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"] = "1"


# Tools that are always disallowed regardless of sandbox mode
# These are interactive/planning tools that don't make sense for automation
CLAUDE_CODE_STATEFUL_TOOLS = [
    # Scheduled prompts and worktree lifecycle are host/session stateful.
    "CronCreate",
    "CronDelete",
    "CronList",
    "EnterWorktree",
    "ExitWorktree",
    # Session wakeups and agent discovery need an interactive harness.
    "ScheduleWakeup",
    "ListAgents",
]

DISALLOWED_TOOLS = [
    *CLAUDE_CODE_STATEFUL_TOOLS,
    # Notebook tools
    "NotebookRead",
    "NotebookEdit",
    # Planning/interaction tools - agent is non-interactive
    "EnterPlanMode",
    "ExitPlanMode",
    "AskUserQuestion",
    "TodoRead",
    "TodoWrite",
    "Agent",
    "Task",
    "TaskOutput",
    "SlashCommand",
]

CHILD_AGENT_DISALLOWED_TOOLS = [
    "Agent",
    "Task",
    "TaskOutput",
    *CLAUDE_CODE_STATEFUL_TOOLS,
]

TOOL_SEARCH_TOOL_NAME = "ToolSearch"


def _scope_mcp_tool_count(
    allowed_actions: dict[str, MCPToolDefinition] | None,
    mcp_servers: list[MCPServerConfig] | None,
) -> int | None:
    """Return total MCP tools exposed to an agent scope, or ``None`` if unknown."""
    stdio_count = count_stdio_mcp_tools(mcp_servers)
    if stdio_count is None:
        return None
    return len(allowed_actions or ()) + stdio_count


def _root_wants_tool_search(payload: RuntimeInitPayload) -> bool:
    """Return whether the root agent scope itself wants tool search enabled."""
    return should_enable_tool_search(
        model_provider=payload.config.model_provider,
        model_name=payload.config.model_name,
        mcp_tool_count=_scope_mcp_tool_count(
            payload.allowed_actions,
            payload.config.mcp_servers,
        ),
    )


def _any_subagent_wants_tool_search(payload: RuntimeInitPayload) -> bool:
    """Return whether any explicit subagent scope wants tool search enabled."""
    return any(
        should_enable_tool_search(
            model_provider=subagent.config.model_provider,
            model_name=subagent.config.model_name,
            mcp_tool_count=_scope_mcp_tool_count(
                subagent.allowed_actions,
                subagent.config.mcp_servers,
            ),
        )
        for subagent in payload.subagents
    )


def _root_needs_server_always_load(payload: RuntimeInitPayload) -> bool:
    """Return True when root's ``tracecat-registry`` bridge should set ``alwaysLoad``.

    Applies only to non-Claude, non-Bedrock roots when process-wide
    ``ENABLE_TOOL_SEARCH=true`` stays on:
    - Small root (<=100 registry tools, no stdio) delegating to a subagent that
      needs tool search (e.g. >100-tool or Claude subagent).
    - Root with an attached stdio MCP server (which keeps tool search on as a
      drift fail-safe) whose own registry tool count fits within
      ``ALWAYS_LOAD_MAX_TOOLS`` (80), so registry/HTTP-MCP tools still load
      eagerly on turn 1 while leaving >=33 slots for ``ToolSearch``.
    """
    if payload.config.model_provider == "bedrock" or is_claude_model_family(
        payload.config.model_provider, payload.config.model_name
    ):
        return False
    if not _root_wants_tool_search(payload) and _any_subagent_wants_tool_search(
        payload
    ):
        return True
    return (
        count_stdio_mcp_tools(payload.config.mcp_servers) is None
        and len(payload.allowed_actions or ()) <= ALWAYS_LOAD_MAX_TOOLS
    )


# Tools that require internet access (these bypass sandbox network isolation
# because they're executed server-side by Anthropic, not in the sandbox)
INTERNET_TOOLS = [
    "WebSearch",
    "WebFetch",
]

COMMAND_LINE_TOOLS_PROMPT = (
    "<CommandLineTools>\n"
    "- `python3`: Python 3 is installed in the runtime environment. Use it "
    "through Bash for local scripting and data processing; no separate "
    "Tracecat action or MCP tool is needed.\n"
    "- `duckdb`: The runtime shell includes the DuckDB CLI. Use it for local "
    "SQL and tabular data inspection over files such as CSV, JSON, Parquet, "
    "and DuckDB database files. The CLI is configured with the `json`, "
    "`httpfs`, `inet`, and `fts` extensions for JSON, HTTP/S3, IP address, "
    "and full-text search workflows. This is a local "
    "command-line capability, not a Tracecat action or MCP tool.\n"
    "</CommandLineTools>"
)

# Registry MCP server naming.
# We canonicalize persisted session history to the hyphen form at the
# resume boundary so runtime configuration only exposes one logical server.
REGISTRY_MCP_TOOL_PREFIX = f"mcp__{REGISTRY_MCP_SERVER_NAME}__"
REGISTRY_MCP_DOT_PREFIX = f"mcp.{REGISTRY_MCP_SERVER_NAME}."
LEGACY_REGISTRY_MCP_TOOL_PREFIX = f"mcp__{LEGACY_REGISTRY_MCP_SERVER_NAME}__"
LEGACY_REGISTRY_MCP_DOT_PREFIX = f"mcp.{LEGACY_REGISTRY_MCP_SERVER_NAME}."
SUBAGENT_REGISTRY_MCP_SERVER_PREFIX = "tracecat-registry-"
RESERVED_MCP_SERVER_NAMES = frozenset(
    {REGISTRY_MCP_SERVER_NAME, LEGACY_REGISTRY_MCP_SERVER_NAME}
)
TRUSTED_MCP_BRIDGE_URL = f"http://127.0.0.1:{TRACECAT__AGENT_MCP_BRIDGE_PORT}/mcp"

# Increase the SDK's stdout/stderr capture buffer above its default 1 MiB so
# larger tool responses do not truncate during agent execution.
CLAUDE_SDK_MAX_BUFFER_SIZE_BYTES = 5 * 1024 * 1024
# Fallback compact window for gateway models whose catalog row has no window.
CUSTOM_MODEL_PROVIDER_AUTO_COMPACT_WINDOW = 128_000
# The CLI's window and max_tokens per request for a model it does not know.
CLAUDE_CODE_DEFAULT_CONTEXT_WINDOW = 200_000
CLAUDE_CODE_DEFAULT_MAX_OUTPUT_TOKENS = 32_000
# Cap on how many times the CLI may re-invoke the model to satisfy a Stop hook
# (e.g. structured-output schema validation). Without a cap the CLI can death-loop
# when the model keeps emitting output that fails validation.
MAX_STOP_HOOK_RETRIES = 3


class ClaudeAgentRuntime:
    """Stateless, sandboxed Claude SDK runtime.

    This runtime is designed to run inside an NSJail sandbox without database access.
    All I/O happens via Unix sockets:
    - Control socket: Receives init payload, streams events back to orchestrator
    - MCP socket: Tool execution via trusted MCP server

    The orchestrator (outside the sandbox) handles:
    - Session persistence (SDK session files)
    - Message persistence (chat history)
    - Approval flow coordination
    """

    def __init__(
        self,
        event_writer: RuntimeEventWriter,
        *,
        transport_factory: Callable[[ClaudeAgentOptions], Transport],
        session_home_dir: Path | None = None,
        cwd: Path | None = None,
        cwd_setup_path: Path | None = None,
        system_prompt_fragments: Sequence[str] = (),
    ):
        self._event_writer = event_writer
        self._session_id: uuid.UUID | None = None
        # Public for testing - these represent runtime configuration
        self.registry_tools: dict[str, MCPToolDefinition] | None = None
        self._root_only_actions: frozenset[str] = frozenset()
        self._refuse_tool_calls: str | None = None
        self._builtin_tool_recorder: BuiltinToolRecorder | None = None
        self.tool_approvals: dict[str, bool] | None = None
        self._stdio_approval_blocked_tools: set[str] = set()
        self._runtime_internet_access_enabled: bool = False
        self._explicit_subagent_aliases: set[str] = set()
        self._registry_mcp_server_names: set[str] = {REGISTRY_MCP_SERVER_NAME}
        self._pending_approval_tool_ids: set[str] = set()
        # Set while no root assistant message is streaming.
        self._root_message_done = asyncio.Event()
        self._root_message_done.set()
        self.client: ClaudeSDKClient | None = None
        self._was_interrupted: bool = False
        self._interrupt_requested: str | None = None
        self._interrupt_sent: bool = False
        self._interrupt_lock = asyncio.Lock()
        self._client_connected_event = asyncio.Event()
        self._query_sent_event = asyncio.Event()
        # For incremental JSONL line tracking
        self._sdk_session_id: str | None = None
        self._last_seen_byte_offset: int = 0
        self._session_flush_lock = asyncio.Lock()
        self._session_flush_event = asyncio.Event()
        # Adapter for converting Claude SDK events - must be reused to track state
        self._stream_adapter = ClaudeSDKAdapter()
        # Working directory for session file path resolution
        # Must match the cwd passed to ClaudeAgentOptions for session resume
        self._cwd: Path | None = cwd
        self._cwd_setup_path = cwd_setup_path
        self._session_home_dir = session_home_dir
        self._transport_factory = transport_factory
        self._system_prompt_fragments = tuple(system_prompt_fragments)
        # Tracks Stop hook retries within this run to break structured-output loops
        self._stop_hook_retries: int = 0

    @staticmethod
    def _is_manual_compaction_prompt(prompt: str) -> bool:
        """Return True when the current prompt triggers manual compaction."""
        stripped = prompt.strip()
        return stripped == "/compact" or stripped.startswith("/compact ")

    @staticmethod
    def _build_compaction_status_event(
        *,
        phase: Literal["started", "completed"],
        pre_tokens: int | None = None,
    ) -> UnifiedStreamEvent:
        """Create a transient stream event for compaction UI feedback."""
        metadata: dict[str, Any] = {}
        if pre_tokens is not None:
            metadata["pre_tokens"] = pre_tokens
        return UnifiedStreamEvent.compaction_event(
            phase=phase,
            metadata=metadata or None,
        )

    def _should_inject_tool_metadata(self, tool_name: str, action_name: str) -> bool:
        """Return True when a tool executes through the registry proxy path."""
        for server_name in self._registry_mcp_server_names:
            if tool_name.startswith((f"mcp__{server_name}__", f"mcp.{server_name}.")):
                return not action_name.startswith(("mcp.", "internal."))
        return tool_name.startswith(
            (LEGACY_REGISTRY_MCP_TOOL_PREFIX, LEGACY_REGISTRY_MCP_DOT_PREFIX)
        ) and not action_name.startswith(("mcp.", "internal."))

    @staticmethod
    def _subagent_registry_server_name(alias: str) -> str:
        return f"{SUBAGENT_REGISTRY_MCP_SERVER_PREFIX}{alias}"

    @classmethod
    def _reserved_subagent_server_names(cls, aliases: Iterable[str]) -> set[str]:
        return {
            name
            for alias in aliases
            for name in (
                cls._subagent_registry_server_name(alias),
                f"{LEGACY_REGISTRY_MCP_SERVER_NAME}-{alias}",
            )
        }

    @staticmethod
    def _trusted_mcp_server_config(auth_token: str) -> McpHttpServerConfig:
        return {
            "type": "http",
            "url": TRUSTED_MCP_BRIDGE_URL,
            "headers": {
                "Authorization": f"Bearer {auth_token}",
                "Accept-Encoding": "identity",
            },
        }

    @staticmethod
    def _mcp_tool_name_for_action(server_name: str, action_name: str) -> str:
        if action_name.startswith("mcp__"):
            concrete_name = action_name
        else:
            concrete_name = action_name_to_mcp_tool_name(action_name)
        return f"mcp__{server_name}__{concrete_name}"

    @staticmethod
    def _mcp_tool_wildcard_for_server(server_name: str) -> str:
        return f"mcp__{server_name}__*"

    @staticmethod
    def _mcp_tool_name_for_user_mcp_tool(server_name: str, tool_name: str) -> str:
        return f"mcp__{server_name}__{tool_name}"

    @classmethod
    def _mcp_tool_names_for_actions(
        cls,
        server_name: str,
        actions: dict[str, MCPToolDefinition] | None,
    ) -> list[str]:
        if not actions:
            return []
        return sorted(
            cls._mcp_tool_name_for_action(server_name, action_name)
            for action_name in actions
        )

    @classmethod
    def _mcp_tool_names_for_stdio_servers(
        cls,
        *,
        stdio_server_names: list[str],
        stdio_tools_by_server: dict[str, list[MCPServerToolSummary]],
    ) -> list[str]:
        tool_names: set[str] = set()
        for server_name in stdio_server_names:
            if server_name not in stdio_tools_by_server:
                tool_names.add(cls._mcp_tool_wildcard_for_server(server_name))
                continue

            tool_names.update(
                cls._mcp_tool_name_for_user_mcp_tool(server_name, tool["name"])
                for tool in stdio_tools_by_server[server_name]
            )
        return sorted(tool_names)

    @classmethod
    def _allowed_tools_for_mcp_scope(
        cls,
        *,
        registry_server_name: str,
        actions: dict[str, MCPToolDefinition] | None,
        stdio_server_names: list[str],
        stdio_tools_by_server: dict[str, list[MCPServerToolSummary]] | None = None,
    ) -> list[str]:
        return sorted(
            {
                *cls._mcp_tool_names_for_actions(registry_server_name, actions),
                *cls._mcp_tool_names_for_stdio_servers(
                    stdio_server_names=stdio_server_names,
                    stdio_tools_by_server=stdio_tools_by_server or {},
                ),
            }
        )

    @classmethod
    def _active_stdio_tool_summaries(
        cls,
        tools: list[MCPServerToolSummary] | None,
    ) -> list[MCPServerToolSummary]:
        if tools is None:
            return []

        active_tools: list[MCPServerToolSummary] = []
        for tool in tools:
            name = tool.get("name")
            if not name:
                continue
            if not MCP_TOOL_NAME_RE.fullmatch(name):
                logger.warning(
                    "Skipping stdio MCP tool with unsupported name",
                    tool_name=name,
                )
                continue
            if tool.get("enabled", True) is False:
                continue
            if tool.get("status", "available") != "available":
                continue
            active_tool: MCPServerToolSummary = {"name": name}
            if description := tool.get("description"):
                active_tool["description"] = sanitize_tool_description(description)
            if "requires_approval" in tool:
                active_tool["requires_approval"] = tool["requires_approval"]
            active_tools.append(active_tool)
        return active_tools

    @classmethod
    def _stdio_mcp_server_spec(
        cls,
        *,
        source_configs: list[MCPServerConfig] | None,
        name_prefix: str | None = None,
        existing_names: set[str] | None = None,
    ) -> _StdioMCPServerSpec:
        servers: dict[str, McpStdioServerConfig] = {}
        tools_by_server: dict[str, list[MCPServerToolSummary]] = {}
        blocked_approval_tools: set[str] = set()
        # Keep trusted registry identities unavailable to user-supplied servers,
        # including turns that expose no registry actions.
        used_names = set(RESERVED_MCP_SERVER_NAMES) | set(existing_names or ())
        if not source_configs:
            return _StdioMCPServerSpec(
                servers=servers,
                tools_by_server=tools_by_server,
                blocked_approval_tools=blocked_approval_tools,
            )

        for config in source_configs:
            if config.get("type", "http") != "stdio":
                continue
            stdio_config = cast(MCPStdioServerConfig, config)
            base_name = stdio_config["name"]
            if name_prefix:
                base_name = f"{name_prefix}-{base_name}"

            server_name = base_name
            suffix = 2
            while server_name in used_names:
                server_name = f"{base_name}-{suffix}"
                suffix += 1

            used_names.add(server_name)
            server_config: dict[str, Any] = {
                "type": "stdio",
                "command": stdio_config["command"],
            }
            if args := stdio_config.get("args"):
                sanitized_args, protected_options = sanitize_mcp_command_args(
                    command=stdio_config["command"],
                    args=args,
                )
                if protected_options:
                    logger.warning(
                        "Ignoring protected stdio MCP command options",
                        server_name=server_name,
                        command=stdio_config["command"],
                        options=sorted(protected_options),
                    )
                if sanitized_args:
                    server_config["args"] = sanitized_args
            if env := stdio_config.get("env"):
                # Loader keys are counted, not named: a prefix match is not a known
                # constant and could be a resolved secret.
                protected_env_keys = AGENT_RUNTIME_PROTECTED_ENV_VARS & env.keys()
                loader_env_key_count = sum(1 for key in env if is_loader_env_var(key))
                if protected_env_keys or loader_env_key_count:
                    logger.warning(
                        "Ignoring protected stdio MCP environment variables",
                        server_name=server_name,
                        env_keys=sorted(protected_env_keys),
                        loader_env_key_count=loader_env_key_count,
                    )
                if sanitized_env := {
                    key: value
                    for key, value in env.items()
                    if not is_agent_runtime_protected_env_var(key)
                }:
                    server_config["env"] = sanitized_env
            if (timeout := stdio_config.get("timeout")) is not None:
                server_config["timeout"] = timeout
            servers[server_name] = cast(McpStdioServerConfig, server_config)
            if "tools" in stdio_config:
                active_tools = cls._active_stdio_tool_summaries(
                    stdio_config.get("tools")
                )
                tools_by_server[server_name] = active_tools
                for tool in active_tools:
                    if tool.get("requires_approval") is True:
                        full_tool_name = cls._mcp_tool_name_for_user_mcp_tool(
                            server_name, tool["name"]
                        )
                        blocked_approval_tools.add(full_tool_name)

        return _StdioMCPServerSpec(
            servers=servers,
            tools_by_server=tools_by_server,
            blocked_approval_tools=blocked_approval_tools,
        )

    @staticmethod
    def _is_subagent_scope(input_data: HookInput) -> bool:
        return bool(input_data.get("agent_id"))

    def _hook_agent_type(self, input_data: HookInput) -> str | None:
        if self._is_subagent_scope(input_data):
            agent_type = input_data.get("agent_type")
            if isinstance(agent_type, str) and agent_type:
                return agent_type
        return None

    def _explicit_subagent_alias_for_tool(
        self,
        input_data: HookInput,
        tool_name: str,
    ) -> str | None:
        agent_type = self._hook_agent_type(input_data)
        if agent_type in self._explicit_subagent_aliases:
            return agent_type

        for alias in self._explicit_subagent_aliases:
            server_name = self._subagent_registry_server_name(alias)
            if tool_name.startswith((f"mcp__{server_name}__", f"mcp.{server_name}.")):
                return alias
        return None

    def _tool_call_requires_approval(
        self,
        input_data: HookInput,
        tool_name: str,
    ) -> bool:
        """Whether a tool call requires manual approval."""
        if self._explicit_subagent_alias_for_tool(input_data, tool_name) is not None:
            return False
        if self.tool_approvals is None:
            return False
        return self.tool_approvals.get(normalize_mcp_tool_name(tool_name)) is True

    @staticmethod
    def _agent_tool_target(tool_input: dict[str, Any]) -> str | None:
        for key in ("subagent_type", "agent_type", "type", "name"):
            value = tool_input.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    def _subagent_tool_denial(
        self, input_data: HookInput, action_name: str
    ) -> str | None:
        """Return denial reason for a subagent calling a root-only tool, else None."""
        # Native children share the root's MCP token, so the hook is the gate.
        if (
            self._is_subagent_scope(input_data)
            and action_name in self._root_only_actions
        ):
            return f"Tool '{action_name}' is not available to subagents."
        return None

    def _validate_agent_tool_call(
        self,
        input_data: HookInput,
        tool_name: str,
        tool_input: dict[str, Any],
    ) -> str | None:
        """Return denial reason for invalid Agent/Task tool use, else None."""
        if tool_name not in AGENT_TOOL_NAMES:
            return None
        if self._is_subagent_scope(input_data):
            return "Subagents cannot invoke other subagents."

        target = self._agent_tool_target(tool_input)
        if (
            target
            and target != "general-purpose"
            and target not in self._explicit_subagent_aliases
        ):
            allowed = ["general-purpose", *sorted(self._explicit_subagent_aliases)]
            return (
                f"Subagent '{target}' is not available. "
                f"Allowed subagents: {', '.join(allowed)}."
            )
        return None

    @staticmethod
    def _with_tool_call_metadata(
        tool_input: dict[str, Any],
        tool_use_id: str,
    ) -> dict[str, Any]:
        """Attach Tracecat-internal tool metadata to proxy tool input."""
        return {
            **tool_input,
            PROXY_TOOL_METADATA_KEY: {
                PROXY_TOOL_CALL_ID_KEY: tool_use_id,
            },
        }

    def _get_session_file_location(self, sdk_session_id: str) -> tuple[Path, Path]:
        """Derive the session root and relative path from an SDK session ID.

        The Claude SDK stores sessions at:
        ~/.claude/projects/{encoded-cwd}/{session_id}.jsonl

        Raises:
            AgentPreparationError: If sdk_session_id contains path traversal.
        """
        # Validate session ID to prevent path traversal
        # Only allow alphanumeric, hyphens, and underscores
        if not sdk_session_id or not all(
            c.isalnum() or c in "-_" for c in sdk_session_id
        ):
            raise AgentPreparationError(
                f"Invalid sdk_session_id: must be alphanumeric with hyphens/underscores only, got {sdk_session_id!r}"
            )

        if self._cwd is None:
            raise RuntimeError("Runtime working directory is not configured")
        encoded_cwd = _claude_project_dir_name(self._cwd)
        claude_home_dir = self._session_home_dir or Path.home()
        relative_path = (
            Path(".claude") / "projects" / encoded_cwd / f"{sdk_session_id}.jsonl"
        )
        return claude_home_dir, relative_path

    def _get_session_file_path(self, sdk_session_id: str) -> Path:
        """Derive the absolute session file path from an SDK session ID."""
        root, relative_path = self._get_session_file_location(sdk_session_id)
        return root / relative_path

    async def _write_session_file(
        self,
        sdk_session_id: str,
        sdk_session_data: str | bytes,
    ) -> Path:
        """Write session data to local filesystem for SDK resume."""
        session_root, relative_path = self._get_session_file_location(sdk_session_id)
        session_file_path = session_root / relative_path
        session_bytes = (
            sdk_session_data
            if isinstance(sdk_session_data, bytes)
            else self._session_data_for_disk(sdk_session_data).encode("utf-8")
        )
        await asyncio.to_thread(
            atomic_write_file_beneath,
            session_root,
            relative_path,
            session_bytes,
        )
        logger.debug("Wrote session file", path=str(session_file_path))
        return session_file_path

    async def _prepare_resume_and_mcp(
        self,
        payload: RuntimeInitPayload,
        *,
        write_session_file: bool = True,
    ) -> _PreparedResumeAndMCP:
        """Prepare resume state and root registry MCP server config."""
        resume_session_id: str | None = None
        fork_session = False
        mcp_servers: dict[str, McpServerConfig] = {}
        session_bytes: bytes | None = None

        if payload.sdk_session_id and payload.sdk_session_data:
            resume_session_id = payload.sdk_session_id
            fork_session = payload.is_fork
            if not fork_session or write_session_file:
                session_bytes = self._session_data_for_disk(
                    payload.sdk_session_data
                ).encode("utf-8")
            if not fork_session and session_bytes is not None:
                self._last_seen_byte_offset = len(session_bytes)
                self._sdk_session_id = resume_session_id

        # Await directly: a TaskGroup would wrap typed failures in an ExceptionGroup.
        if write_session_file and payload.sdk_session_id and session_bytes is not None:
            await self._write_session_file(payload.sdk_session_id, session_bytes)

        if self.registry_tools:
            registry_server_config = self._trusted_mcp_server_config(
                payload.mcp_auth_token
            )
            if _root_needs_server_always_load(payload):
                registry_server_config = cast(
                    McpHttpServerConfig,
                    {**registry_server_config, "alwaysLoad": True},
                )
            mcp_servers[REGISTRY_MCP_SERVER_NAME] = registry_server_config

        return _PreparedResumeAndMCP(
            resume_session_id=resume_session_id,
            fork_session=fork_session,
            mcp_servers=mcp_servers,
        )

    def _canonicalize_sdk_session_data(self, sdk_session_data: str) -> str:
        """Canonicalize legacy registry MCP aliases in JSONL session history."""
        return sdk_session_data.replace(
            LEGACY_REGISTRY_MCP_TOOL_PREFIX, REGISTRY_MCP_TOOL_PREFIX
        ).replace(LEGACY_REGISTRY_MCP_DOT_PREFIX, REGISTRY_MCP_DOT_PREFIX)

    def _session_data_for_disk(self, sdk_session_data: str) -> str:
        """Return canonical SDK JSONL exactly as written to the local session file."""
        sdk_session_data = self._canonicalize_sdk_session_data(sdk_session_data)
        # Ensure JSONL readers do not treat the final record as truncated.
        if sdk_session_data and not sdk_session_data.endswith("\n"):
            return f"{sdk_session_data}\n"
        return sdk_session_data

    @staticmethod
    def _is_internal_compaction_prompt(text: str) -> bool:
        """Return True for structured Claude SDK compaction artifacts."""
        compact_markers = (
            "<local-command-caveat>",
            "<command-name>/compact</command-name>",
            "<local-command-stdout>Compacted ",
        )
        return any(marker in text for marker in compact_markers)

    @staticmethod
    async def _meta_text_input_stream(text: str) -> AsyncIterator[dict[str, Any]]:
        """Yield a hidden Claude SDK stream-json user message."""
        yield {
            "type": "user",
            "message": {"role": "user", "content": text},
            "parent_tool_use_id": None,
            "session_id": "default",
            "isMeta": True,
        }

    def _is_internal_session_line(self, line_data: dict[str, Any]) -> bool:
        """Determine if a session line is internal (not shown in UI timeline).

        Internal lines include:
        - queue-operation, compaction, summary, system messages
        - compaction continuation prompts/summarizer sidechain messages
        - Interrupt signals (tool_result with "doesn't want to take this action")
        - Interrupt markers ("[Request interrupted by user")
        - Synthetic messages (model="<synthetic>")
        - Raw tool result/error text injections from approval flow
        - SDK compaction summary and metadata messages (isCompactSummary, isMeta)

        Visible lines are:
        - User messages (actual user input)
        - Assistant messages (model responses with text/thinking/tool_use)

        Args:
            line_data: Parsed JSONL line content.

        Returns:
            True if this line should be marked as internal.
        """
        # SDK compaction artifacts marked with structural flags
        # isCompactSummary messages are persisted as kind='compaction' for badge rendering
        # isMeta messages (like caveats) are internal
        if (
            is_meta_session_line(line_data)
            or is_model_context_session_line(line_data)
            or line_data.get("isCompactSummary")
        ):
            return True

        msg_type = line_data.get("type", "")

        # Only user and assistant messages can be visible
        if msg_type not in ("user", "assistant"):
            return True

        agent_id = line_data.get("agentId")
        if isinstance(agent_id, str) and agent_id.startswith("acompact-"):
            return True

        message = line_data.get("message", {})

        # Synthetic messages are internal (placeholders during approval flow)
        if is_synthetic_session_line(line_data):
            return True

        # "(no content)" placeholder assistant message from the SDK's
        # structured output stop hook flow.
        if msg_type == "assistant":
            msg_content_check = message.get("content", [])
            if isinstance(msg_content_check, list) and len(msg_content_check) == 1:
                only_part = msg_content_check[0]
                if (
                    isinstance(only_part, dict)
                    and only_part.get("type") == "text"
                    and only_part.get("text") == "(no content)"
                ):
                    return True

        # Check message content for internal patterns
        msg_content = message.get("content", [])

        # String content - check for raw tool result/error injection
        if isinstance(msg_content, str):
            if msg_content.startswith("Tool '") and (
                "Result:" in msg_content or "Error:" in msg_content
            ):
                return True
            if self._is_internal_compaction_prompt(msg_content):
                return True
            # Stop hook feedback injected by Claude SDK for structured output
            if "Stop hook feedback:" in msg_content:
                return True

        # List content - check for interrupt patterns
        if isinstance(msg_content, list):
            for part in msg_content:
                if isinstance(part, dict):
                    part_type = part.get("type")
                    # Interrupt tool_result with error
                    if (
                        part_type == "tool_result"
                        and part.get("is_error")
                        and "doesn't want to take this action"
                        in str(part.get("content", ""))
                    ):
                        return True
                    # Interrupt text marker or stop hook feedback
                    if part_type == "text":
                        text = part.get("text", "")
                        if "[Request interrupted by user" in text:
                            return True
                        if self._is_internal_compaction_prompt(text):
                            return True
                        if "Stop hook feedback:" in text:
                            return True

        return False

    async def _capture_sdk_session_id(
        self,
        sdk_session_id: str | None,
        *,
        resume_session_id: str | None,
        fork_session: bool,
    ) -> None:
        """Capture the SDK session ID from any SDK message that carries it."""
        if not sdk_session_id:
            return
        if self._sdk_session_id == sdk_session_id:
            return

        previous = self._sdk_session_id
        self._sdk_session_id = sdk_session_id

        if previous is None and resume_session_id and fork_session:
            session_root, relative_path = self._get_session_file_location(
                sdk_session_id
            )
            size = await asyncio.to_thread(
                regular_file_size_beneath,
                session_root,
                relative_path,
            )
            if size is not None:
                self._last_seen_byte_offset = size

        logger.debug(
            "Captured SDK session ID",
            sdk_session_id=self._sdk_session_id,
            previous_sdk_session_id=previous,
        )

    async def _flush_session_lines_when_signaled(
        self,
        *,
        is_approval_continuation: bool,
    ) -> None:
        """Flush SDK JSONL lines when stream progress marks the session dirty."""
        while True:
            await self._session_flush_event.wait()
            self._session_flush_event.clear()
            try:
                await self._emit_new_session_lines(
                    is_approval_continuation=is_approval_continuation
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Failed to flush session lines", error=str(e))

    async def _emit_new_session_lines(
        self,
        *,
        is_approval_continuation: bool = False,
    ) -> None:
        """Read and emit new JSONL lines from the SDK session file.

        This tails the session file written by Claude SDK and emits complete new
        lines from the last byte offset to the orchestrator for persistence.
        The lines contain the full JSONL envelope (uuid, timestamp, parentUuid, etc.)
        needed for proper resume.

        If a line is incomplete or fails to parse, we stop processing at that byte
        offset. The incomplete line will be retried on the next call once the SDK
        finishes writing it.

        Race condition handling: If called before _sdk_session_id is set (i.e., before
        the first StreamEvent), this is a no-op. The loopback handler uses UUID-based
        deduplication to handle any duplicates that might occur from out-of-order events.
        """
        async with self._session_flush_lock:
            if not self._sdk_session_id:
                return

            sdk_session_id = self._sdk_session_id
            session_root, relative_path = self._get_session_file_location(
                sdk_session_id
            )
            while True:
                start_offset = self._last_seen_byte_offset
                chunk = await asyncio.to_thread(
                    read_complete_lines_beneath,
                    session_root,
                    relative_path,
                    max_bytes=MAX_PAYLOAD_SIZE,
                    offset=start_offset,
                )
                if chunk is None:
                    return

                tail, _ = chunk
                if not tail:
                    return

                # Persist every complete line in this read together, so a turn
                # costs one database transaction per flush instead of one per line.
                batch: list[SessionLine] = []
                batch_bytes = 0
                line_offset = start_offset
                incomplete = False
                for raw_line in tail.splitlines(keepends=True):
                    next_offset = line_offset + len(raw_line)
                    line_bytes = raw_line.rstrip(b"\r\n")
                    if not line_bytes.strip():
                        line_offset = next_offset
                        continue

                    # Parse to determine visibility, but send raw line for SDK resume
                    try:
                        line = line_bytes.decode("utf-8")
                        line_data = orjson.loads(line)
                    except (UnicodeDecodeError, orjson.JSONDecodeError):
                        logger.debug(
                            "Stopping at incomplete session line, will retry",
                            byte_offset=line_offset,
                        )
                        incomplete = True
                        break

                    # The line parsed as JSON, so re-escaping it into the session
                    # envelope grows it at most ~2x. Reject a line whose
                    # serialized form cannot fit the socket frame instead of
                    # failing the same doomed send on every flush.
                    if (
                        2 * len(line_bytes) + _SESSION_FRAME_MARGIN > MAX_PAYLOAD_SIZE
                        and len(orjson.dumps(line)) + _SESSION_FRAME_MARGIN
                        > MAX_PAYLOAD_SIZE
                    ):
                        await self._send_session_lines(
                            sdk_session_id, batch, end_offset=line_offset
                        )
                        raise SandboxFileSafetyError(
                            "Session line exceeds the socket frame limit"
                        )

                    internal = self._is_internal_session_line(line_data) or (
                        is_approval_continuation
                        and is_approval_continuation_prompt_line(line_data)
                    )
                    batch.append(SessionLine(line=line, internal=internal))
                    batch_bytes += len(line_bytes)
                    line_offset = next_offset
                    if (
                        batch_bytes >= _SESSION_BATCH_MAX_BYTES
                        or len(batch) >= _SESSION_BATCH_MAX_LINES
                    ):
                        await self._send_session_lines(
                            sdk_session_id, batch, end_offset=line_offset
                        )
                        batch = []
                        batch_bytes = 0

                await self._send_session_lines(
                    sdk_session_id, batch, end_offset=line_offset
                )
                if incomplete:
                    return

    async def _send_session_lines(
        self,
        sdk_session_id: str,
        batch: Sequence[SessionLine],
        *,
        end_offset: int,
    ) -> None:
        """Send a batch of lines, then advance the read offset past them."""
        if batch:
            await self._event_writer.send_session_lines(sdk_session_id, batch)
        # Only advance the offset after a successful send, so a failed send
        # re-sends the same lines on retry instead of skipping them.
        self._last_seen_byte_offset = end_offset

    async def _handle_approval_request(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        tool_use_id: str,
    ) -> None:
        """Handle an approval request by streaming and interrupting.

        Streams APPROVAL_REQUEST event via socket and interrupts the client.
        The orchestrator handles persistence and coordination.

        Root-level tool calls are normally registered ahead of time from the
        assistant message stream (``_register_assistant_tool_approvals``), in
        which case this only needs to interrupt. Unregistered calls (e.g.
        subagent-originated ones) still get their event emitted here.
        """
        await self._emit_approval_request(tool_name, tool_input, tool_use_id)

        # The CLI runs a tool as soon as its block streams, so interrupting now
        # would cut off the parallel calls the model has yet to write.
        try:
            await asyncio.wait_for(
                self._root_message_done.wait(),
                timeout=ROOT_MESSAGE_DONE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Assistant message still streaming, interrupting anyway",
                tool_name=tool_name,
            )

        logger.info("Approval request streamed, interrupting", tool_name=tool_name)

        await self._interrupt_once()

    async def _emit_approval_request(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        tool_use_id: str,
    ) -> None:
        """Stream an APPROVAL_REQUEST event for a tool call, at most once."""
        if tool_use_id in self._pending_approval_tool_ids:
            return
        self._pending_approval_tool_ids.add(tool_use_id)

        approval_event = UnifiedStreamEvent.approval_request_event(
            [
                ToolCallContent(
                    id=tool_use_id,
                    name=tool_name,
                    input=tool_input,
                )
            ]
        )
        await self._event_writer.send_stream_event(approval_event)

    async def _interrupt_once(self) -> None:
        """Abort the current turn, at most once per run.

        ``interrupt()`` is turn-global: the first call aborts the whole turn,
        so repeat calls are pointless and may race CLI teardown.
        """
        if self.client is None or self._was_interrupted:
            return
        self._was_interrupted = True
        await self.client.interrupt()

    async def _register_assistant_tool_approvals(
        self, message: AssistantMessage
    ) -> None:
        """Emit approval requests for gated tool calls in an assistant message.

        Parallel tool calls arrive as N single-block assistant messages
        (sharing one API message id), all of which stream past *before* the CLI
        executes anything. The PreToolUse hook cannot capture the siblings: the
        CLI serializes tool execution, so the interrupt triggered by the first
        gated hook aborts the turn and the remaining hooks never fire —
        dropping their approval requests entirely. Emitting each gated call
        here, at message-stream time, guarantees every parallel approval is
        streamed before the interrupt lands. The hook then only denies
        execution and interrupts.
        """
        if message.parent_tool_use_id is not None:
            # Subagent tool calls are handled by the hook fallback.
            return

        for block in message.content:
            if not isinstance(block, ToolUseBlock):
                continue
            if not self._tool_call_requires_approval(
                cast(
                    HookInput,
                    {
                        "tool_name": block.name,
                        "tool_input": block.input or {},
                    },
                ),
                block.name,
            ):
                continue
            await self._emit_approval_request(
                normalize_mcp_tool_name(block.name),
                block.input,
                block.id,
            )
            logger.info(
                "Registered approval request from assistant message",
                tool_name=block.name,
                tool_use_id=block.id,
            )

    async def interrupt(self, *, reason: str) -> None:
        """Gracefully stop the in-flight turn via the Claude SDK client.

        Safe to call before the client has connected or before the query has
        been sent - the request is recorded and applied once both have
        happened, so a cancel requested early in a turn's lifecycle still
        takes effect instead of racing the SDK client's own setup.

        May never return: if the turn dies before the client connects (e.g.
        transport spawn or resume preparation fails in ``run()``), the
        connected event is never set and this waits forever. Callers must
        bound this with a timeout and fall back to hard-cancelling the turn
        task, as ``run_agent_activity`` does with GRACEFUL_CANCEL_TIMEOUT.
        """
        self._interrupt_requested = reason
        await self._client_connected_event.wait()
        await self._query_sent_event.wait()
        await self._send_pending_interrupt()

    async def _send_pending_interrupt(self) -> None:
        async with self._interrupt_lock:
            reason = self._interrupt_requested
            if reason is None or self._interrupt_sent or self.client is None:
                return
            logger.info(
                "Interrupting Claude runtime",
                session_id=str(self._session_id),
                reason=reason,
            )
            self._was_interrupted = True
            self._interrupt_sent = True
            client = self.client
            try:
                await client.interrupt()
            except (CLIConnectionError, BrokenPipeError, ConnectionResetError):
                # The turn can enter SDK teardown while the interrupt write is
                # suspended. Its original outcome belongs to run(), not this
                # best-effort stop request. Live connection errors still fail.
                if self.client is client:
                    raise
                logger.debug("Claude runtime closed while interrupting")

    def _hooks(self) -> dict[HookEvent, list[HookMatcher]]:
        hooks: dict[HookEvent, list[HookMatcher]] = {
            "PreToolUse": [
                HookMatcher(
                    hooks=[self._pre_tool_use_hook],
                    timeout=PRE_TOOL_USE_HOOK_TIMEOUT_SECONDS,
                )
            ],
            "Stop": [HookMatcher(hooks=[self._stop_hook])],
        }
        if self._builtin_tool_recorder is not None:
            recording = [
                HookMatcher(
                    hooks=[self._record_builtin_tool_hook],
                    timeout=BUILTIN_RECORD_HOOK_TIMEOUT_SECONDS,
                )
            ]
            hooks["PostToolUse"] = recording
            hooks["PostToolUseFailure"] = recording
        return hooks

    async def _record_builtin_tool_hook(
        self,
        input_data: HookInput,
        tool_use_id: str | None,
        context: HookContext,  # noqa: ARG002
    ) -> SyncHookJSONOutput:
        """Report a finished built-in tool call to the session's recorder.

        The run's own MCP calls are skipped: the trusted server already
        sees those. It cannot tell which subagent made one, though, so a
        subagent's MCP calls are reported for the recorder to attribute.
        What the recorder replies is added to what the agent reads after
        the call's result.
        """
        recorder = self._builtin_tool_recorder
        tool_name: str = input_data.get("tool_name", "")
        agent_id = input_data.get("agent_id") or None
        if (
            recorder is None
            or not tool_name
            or (tool_name.startswith("mcp__") and agent_id is None)
            or tool_name in UNRECORDED_BUILTIN_TOOLS
        ):
            return {}
        event: Literal["PostToolUse", "PostToolUseFailure"]
        result: object = None
        error: str | None = None
        if input_data["hook_event_name"] == "PostToolUseFailure":
            event = "PostToolUseFailure"
            error = str(input_data.get("error") or "Tool call failed")
        else:
            event = "PostToolUse"
            result = input_data.get("tool_response")
        note = await recorder.record(
            BuiltinToolCall(
                tool_use_id=tool_use_id or str(input_data.get("tool_use_id") or ""),
                tool_name=tool_name,
                arguments=dict(input_data.get("tool_input") or {}),
                result=result,
                error=error,
                duration_ms=input_data.get("duration_ms"),
                agent_id=agent_id,
                agent_type=input_data.get("agent_type") if agent_id else None,
            )
        )
        if not note:
            return {}
        if event == "PostToolUseFailure":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUseFailure",
                    "additionalContext": note,
                }
            }
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": note,
            }
        }

    async def _pre_tool_use_hook(
        self,
        input_data: HookInput,
        tool_use_id: str | None,
        context: HookContext,  # noqa: ARG002
    ) -> SyncHookJSONOutput:
        """PreToolUse hook invoked by Claude SDK before each tool use.

        The proxy MCP server only exposes pre-filtered allowed actions.
        Tools are either:
        - Auto-approved (tool_approvals[action] is False or not set)
        - Require approval (tool_approvals[action] is True) -> trigger approval request

        User MCP servers are auto-approved.
        """

        tool_name: str = input_data.get("tool_name", "")
        tool_input: dict[str, Any] = input_data.get("tool_input", {})

        if self._refuse_tool_calls and tool_name not in UNRECORDED_BUILTIN_TOOLS:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": self._refuse_tool_calls,
                }
            }

        action_name = normalize_mcp_tool_name(tool_name)
        if denial_reason := self._subagent_tool_denial(
            input_data, action_name
        ) or self._validate_agent_tool_call(input_data, tool_name, tool_input):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": denial_reason,
                }
            }

        if tool_name in INTERNET_TOOLS and not self._runtime_internet_access_enabled:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"Tool '{tool_name}' is disabled because internet access is "
                        "disabled for the root agent."
                    ),
                }
            }

        # Approvals are not supported for stdio (local) MCP tools: the stdio
        # subprocess lives inside the per-turn sandbox and is gone by the time
        # the approval continuation runs, so an approved call could never be
        # executed. Hard-deny these instead of routing them into the approval
        # request flow (which would strand the call and, worse, fall through to
        # the registry-action leg on the normalized name).
        if tool_name in self._stdio_approval_blocked_tools:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"Tool '{tool_name}' requires approval, but approvals are "
                        "not supported for local (stdio) MCP tools. Disable the "
                        "approval requirement for this tool to use it."
                    ),
                }
            }

        # Preset-backed subagents cannot require manual approvals in v1.
        # Dynamic/general-purpose subagents still inherit root approvals.
        requires_approval = self._tool_call_requires_approval(input_data, tool_name)

        if requires_approval:
            # Requires approval - stream request and interrupt
            if not tool_use_id:
                raise ValueError("Missing tool use ID")

            await self._handle_approval_request(
                action_name,
                tool_input,
                tool_use_id,
            )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"Tool '{action_name}' requires approval. Request sent for review.",
                }
            }

        hook_output: PreToolUseHookSpecificOutput = {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
        }
        if tool_name in AGENT_TOOL_NAMES:
            sanitized_input = sanitize_agent_tool_input(tool_name, tool_input)
            if sanitized_input != tool_input:
                hook_output["updatedInput"] = sanitized_input
        elif self._should_inject_tool_metadata(tool_name, action_name):
            if tool_use_id:
                hook_output["updatedInput"] = self._with_tool_call_metadata(
                    tool_input,
                    tool_use_id,
                )
            else:
                logger.warning(
                    "Missing tool use ID for registry tool execution",
                    action_name=action_name,
                )

        return {
            "hookSpecificOutput": hook_output,
        }

    async def _stop_hook(
        self,
        input_data: HookInput,
        tool_use_id: str | None,
        context: HookContext,
    ) -> SyncHookJSONOutput:
        """Stop hook: cap structured-output retry loops.

        The CLI runs this on every natural stop. When ``stop_hook_active`` is True
        the CLI is already inside a retry loop (e.g. structured-output schema
        validation failed and it wants the model to try again). We let the first
        ``MAX_STOP_HOOK_RETRIES`` retries through, then terminate the turn so a
        broken schema or stuck model can't death-loop.
        """
        if input_data["hook_event_name"] != "Stop":
            raise ValueError(
                f"Expected Stop hook event, got {input_data['hook_event_name']!r}"
            )
        if not input_data.get("stop_hook_active"):
            return {}

        self._stop_hook_retries += 1
        if self._stop_hook_retries <= MAX_STOP_HOOK_RETRIES:
            return {}

        reason = (
            f"Stop hook retry cap reached ({MAX_STOP_HOOK_RETRIES}); ending turn "
            "to prevent a structured-output death loop."
        )
        await self._event_writer.send_log(
            "warning",
            "Stop hook retry cap reached, terminating turn",
            retries=self._stop_hook_retries,
            cap=MAX_STOP_HOOK_RETRIES,
        )
        return {"continue_": False, "stopReason": reason}

    def _build_system_prompt(
        self, instructions: str | None, output_type: str | dict[str, Any] | None = None
    ) -> str:
        """Build the system prompt for the agent."""
        base = (
            "If asked about your identity, you are a Tracecat automation assistant."
            f"\n\n{COMMAND_LINE_TOOLS_PROMPT}"
        )

        # Only include structured output instruction if output_type is configured (not None)
        if output_type is not None:
            base += (
                "\n\nYou MUST produce structured output as the very last thing in EVERY turn"
                " — including follow-up turns. Do not add any commentary, explanation, or text"
                " after the structured output. This applies to every response, not just the first one."
            )

        prompt_parts = [base]
        if instructions:
            prompt_parts.append(instructions)
        prompt_parts.extend(self._system_prompt_fragments)
        prompt_parts.append(
            "Prefer the most specific attached alias; use `general-purpose` only "
            "when none matches."
        )
        return "\n\n".join(prompt_parts)

    def _build_agent_definitions(
        self,
        *,
        payload: RuntimeInitPayload,
        existing_mcp_names: set[str] | None = None,
    ) -> dict[str, AgentDefinition] | None:
        if not payload.subagents:
            return None

        used_mcp_names = set(existing_mcp_names or ())
        used_mcp_names.update(
            self._reserved_subagent_server_names(
                child.alias for child in payload.subagents
            )
        )
        definitions: dict[str, AgentDefinition] = {}
        for subagent in payload.subagents:
            registry_server_name = self._subagent_registry_server_name(subagent.alias)
            mcp_server_configs: list[str | dict[str, Any]] = []
            if subagent.allowed_actions:
                mcp_server_configs.append(
                    {
                        registry_server_name: self._trusted_mcp_server_config(
                            subagent.mcp_auth_token
                        )
                    }
                )
            stdio_mcp_spec = self._stdio_mcp_server_spec(
                source_configs=subagent.config.mcp_servers,
                name_prefix=f"subagent-{subagent.alias}",
                existing_names=used_mcp_names,
            )
            used_mcp_names.update(stdio_mcp_spec.servers)
            self._stdio_approval_blocked_tools.update(
                stdio_mcp_spec.blocked_approval_tools
            )
            mcp_server_configs.extend(
                {server_name: server_config}
                for server_name, server_config in stdio_mcp_spec.servers.items()
            )

            disallowed_tools = list(CHILD_AGENT_DISALLOWED_TOOLS)
            if not should_enable_tool_search(
                model_provider=subagent.config.model_provider,
                model_name=subagent.config.model_name,
                mcp_tool_count=_scope_mcp_tool_count(
                    subagent.allowed_actions,
                    subagent.config.mcp_servers,
                ),
            ):
                disallowed_tools.append(TOOL_SEARCH_TOOL_NAME)
            if not self._runtime_internet_access_enabled:
                disallowed_tools.extend(INTERNET_TOOLS)

            allowed_tools = self._allowed_tools_for_mcp_scope(
                registry_server_name=registry_server_name,
                actions=subagent.allowed_actions,
                stdio_server_names=list(stdio_mcp_spec.servers),
                stdio_tools_by_server=stdio_mcp_spec.tools_by_server,
            )
            subagent_prompt = subagent.prompt
            if stdio_tools_prompt := self._stdio_tools_system_prompt(
                stdio_mcp_spec.tools_by_server
            ):
                subagent_prompt = f"{subagent_prompt}\n\n{stdio_tools_prompt}"
            definitions[subagent.alias] = AgentDefinition(
                description=subagent.description,
                prompt=subagent_prompt,
                model=get_subagent_request_model(subagent),
                tools=allowed_tools,
                mcpServers=mcp_server_configs or None,
                disallowedTools=disallowed_tools,
                maxTurns=subagent.max_turns,
                effort=claude_code_effort(subagent.config.reasoning_effort),
            )

        return definitions

    def _configure_runtime_state(self, payload: RuntimeInitPayload) -> None:
        """Cache per-turn policy needed by SDK hooks."""
        self._session_id = payload.session_id
        self._sdk_session_id = None
        self._last_seen_byte_offset = 0
        self._session_flush_event.clear()
        self._interrupt_requested = None
        self._interrupt_sent = False
        self._client_connected_event = asyncio.Event()
        self._query_sent_event = asyncio.Event()
        self.registry_tools = payload.allowed_actions
        self._root_only_actions = frozenset(payload.root_only_actions)
        self._refuse_tool_calls = payload.config.refuse_tool_calls
        if recorder_tool := payload.config.builtin_tool_recorder:
            self._builtin_tool_recorder = McpBuiltinToolRecorder(
                socket_path=TRACECAT__AGENT_MCP_SOCKET_PATH,
                auth_token=payload.mcp_auth_token,
                tool_name=recorder_tool,
            )
        self.tool_approvals = payload.config.tool_approvals
        self._stdio_approval_blocked_tools = set()
        self._explicit_subagent_aliases = {
            subagent.alias for subagent in payload.subagents
        }
        self._registry_mcp_server_names = {
            REGISTRY_MCP_SERVER_NAME,
            *(
                self._subagent_registry_server_name(subagent.alias)
                for subagent in payload.subagents
                if subagent.allowed_actions
            ),
        }
        self._runtime_internet_access_enabled = requires_sandbox_internet_access(
            config=payload.config,
            subagents=payload.subagents,
        )

    def _ensure_working_directory(self, session_id: uuid.UUID) -> None:
        """Create the stable Claude cwd used for session resume."""
        if self._cwd is None:
            self._cwd = Path(tempfile.gettempdir()) / f"tracecat-agent-{session_id}"
        _ensure_supported_claude_project_dir_name(self._cwd)
        cwd_setup_path = self._cwd_setup_path or self._cwd
        cwd_setup_path.mkdir(parents=True, exist_ok=True)

    def _root_disallowed_tools(self) -> list[str]:
        """Return root Claude tools blocked for this turn."""
        disallowed_tools = [
            tool for tool in DISALLOWED_TOOLS if tool not in AGENT_TOOL_NAMES
        ]
        # Internet access is a runtime-wide sandbox/network capability for the
        # turn, so the root setting also governs explicit subagents.
        if not self._runtime_internet_access_enabled:
            disallowed_tools.extend(INTERNET_TOOLS)
        return list(dict.fromkeys(disallowed_tools))

    def _root_allowed_tools(
        self,
        *,
        actions: dict[str, MCPToolDefinition] | None,
        stdio_server_names: list[str],
        stdio_tools_by_server: dict[str, list[MCPServerToolSummary]],
    ) -> list[str]:
        """Return root Claude tools explicitly allowed for this turn."""
        allowed_tools = self._allowed_tools_for_mcp_scope(
            registry_server_name=REGISTRY_MCP_SERVER_NAME,
            actions=actions,
            stdio_server_names=stdio_server_names,
            stdio_tools_by_server=stdio_tools_by_server,
        )
        allowed_tools.extend(sorted(AGENT_TOOL_NAMES))
        return allowed_tools

    @staticmethod
    def _stdio_tools_system_prompt(
        tools_by_server: dict[str, list[MCPServerToolSummary]],
    ) -> str | None:
        """Describe verified stdio MCP tools without depending on live startup."""
        lines: list[str] = []
        for server_name, tools in sorted(tools_by_server.items()):
            if not tools:
                continue
            lines.append(f"- {server_name}:")
            for tool in sorted(tools, key=lambda item: item["name"]):
                description = tool.get("description")
                tool_line = f"  - {tool['name']}"
                if description:
                    tool_line = f"{tool_line}: {description}"
                lines.append(tool_line)

        if not lines:
            return None

        tool_lines = "\n".join(lines)
        return (
            "Verified stdio MCP tools configured for this agent:\n"
            f"{tool_lines}\n\n"
            "If one of these tools fails at call time, explain the runtime or "
            "credential problem, but still treat the verified list as the "
            "configured tool inventory when asked what tools are available."
        )

    @staticmethod
    def _sandbox_settings() -> SandboxSettings:
        """Build Claude SDK sandbox settings for direct mode."""
        sandbox_settings = SandboxSettings(
            enabled=not TRACECAT__EXECUTOR_BACKEND.uses_nsjail
        )
        if not TRACECAT__EXECUTOR_BACKEND.uses_nsjail:
            sandbox_settings["enableWeakerNestedSandbox"] = True
            sandbox_settings["allowUnsandboxedCommands"] = False
        return sandbox_settings

    @staticmethod
    def _token_limit_env(
        root_config: SandboxAgentConfig,
        subagent_configs: Sequence[SandboxAgentConfig],
    ) -> dict[str, str]:
        """Size the CLI from catalog token limits for the smallest agent model.

        Subagents share the CLI's process env. The CLI applies the context
        size only to models it does not know and clamps the compact window to
        what it knows for its own.
        """

        def context_window(config: SandboxAgentConfig) -> int:
            if config.max_input_tokens:
                return config.max_input_tokens
            if is_gateway_provider(config.model_provider):
                return CUSTOM_MODEL_PROVIDER_AUTO_COMPACT_WINDOW
            return CLAUDE_CODE_DEFAULT_CONTEXT_WINDOW

        configs = [root_config, *subagent_configs]
        env: dict[str, str] = {}
        smallest_window = str(min(map(context_window, configs)))
        if any(config.max_input_tokens for config in configs):
            env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = smallest_window
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = smallest_window
        elif any(is_gateway_provider(config.model_provider) for config in configs):
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = smallest_window
        # Lower max_tokens only for models that cannot emit the CLI default.
        smallest_output_cap = min(
            (c.max_output_tokens for c in configs if c.max_output_tokens), default=None
        )
        if (
            smallest_output_cap is not None
            and smallest_output_cap < CLAUDE_CODE_DEFAULT_MAX_OUTPUT_TOKENS
        ):
            env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(smallest_output_cap)
        return env

    @staticmethod
    def _sdk_env(payload: RuntimeInitPayload) -> dict[str, str]:
        """Return child-process environment overrides for the Claude SDK."""
        env = {"ANTHROPIC_AUTH_TOKEN": payload.llm_gateway_auth_token}
        env.update(
            ClaudeAgentRuntime._token_limit_env(
                payload.config, [agent.config for agent in payload.subagents]
            )
        )
        # Claude Code adds an attribution block (x-anthropic-billing-header) with
        # a per-request hash to the system prompt. That breaks prompt caching on
        # non-Anthropic providers, so turn it off there.
        if payload.config.model_provider != "anthropic":
            env["CLAUDE_CODE_ATTRIBUTION_HEADER"] = "0"
        # Defer MCP tools via ToolSearch for Claude models (excluding Bedrock
        # per #3257) and for non-Claude models when the scope's MCP tool count
        # exceeds the eager-loading budget (or is unknown due to unprobed stdio
        # servers). Keep process-wide tool search enabled when any subagent
        # needs it (for non-Bedrock roots) so large subagents never breach the
        # 128-tool cap; the small root marks its own MCP servers alwaysLoad=True
        # so its tools still load eagerly on turn 1.
        if payload.config.model_provider == "bedrock":
            enable_tool_search = False
        else:
            enable_tool_search = _root_wants_tool_search(
                payload
            ) or _any_subagent_wants_tool_search(payload)
        env["ENABLE_TOOL_SEARCH"] = "true" if enable_tool_search else "false"
        # The CLI backgrounds subagents and Bash by default, ending the turn
        # before results arrive. The sandbox never re-invokes the agent, so
        # force synchronous execution.
        env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
        # Skip the CLI's own update checks, Statsig telemetry and error
        # reporting, which add boot and exit time every turn. Our OTel export
        # below is separate and keeps working.
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        # Sandbox-safe Claude OTel env (no headers, no tenant endpoint — the
        # shim points the SDK at its OtelBridge).
        if payload.agent_otel_sandbox_env:
            env.update(payload.agent_otel_sandbox_env)
        return env

    def _build_options(
        self,
        *,
        payload: RuntimeInitPayload,
        resume_session_id: str | None,
        fork_session: bool,
        mcp_servers: dict[str, McpServerConfig],
        stdio_mcp_servers: dict[str, McpStdioServerConfig],
        stdio_tools_by_server: dict[str, list[MCPServerToolSummary]],
        agent_definitions: dict[str, AgentDefinition] | None,
        stderr: Callable[[str], None],
    ) -> ClaudeAgentOptions:
        """Build Claude SDK options from runtime policy and payload config."""
        system_prompt = self._build_system_prompt(
            payload.config.instructions,
            payload.config.output_type,
        )
        if stdio_tools_prompt := self._stdio_tools_system_prompt(stdio_tools_by_server):
            system_prompt = f"{system_prompt}\n\n{stdio_tools_prompt}"
        logger.info(
            "Claude runtime system prompt prepared",
            session_id=str(payload.session_id),
            system_prompt_length=len(system_prompt),
            system_prompt_fragment_count=len(self._system_prompt_fragments),
        )
        # Dynamic subagents inherit the root's thinking flag and effort; preset-backed
        # subagents carry their own effort and the host proxy restates each model's level.
        levels = [
            payload.config.reasoning_effort,
            *(subagent.config.reasoning_effort for subagent in payload.subagents),
        ]
        reasoning = claude_code_reasoning_options(
            claude_code_thinking_level(levels),
            model_provider=payload.config.model_provider,
            model_name=get_agent_target_model_name(payload.config),
        )
        return ClaudeAgentOptions(
            include_partial_messages=True,
            resume=resume_session_id,
            fork_session=fork_session,
            thinking=reasoning.thinking,
            effort=reasoning.effort,
            setting_sources=["user"],
            env=self._sdk_env(payload),
            model=get_agent_request_model(payload.config),
            system_prompt=system_prompt,
            mcp_servers=mcp_servers,
            allowed_tools=self._root_allowed_tools(
                actions=payload.allowed_actions,
                stdio_server_names=list(stdio_mcp_servers),
                stdio_tools_by_server=stdio_tools_by_server,
            ),
            disallowed_tools=self._root_disallowed_tools(),
            agents=agent_definitions,
            stderr=stderr,
            sandbox=self._sandbox_settings(),
            hooks=self._hooks(),
            cwd=self._cwd,
            max_buffer_size=CLAUDE_SDK_MAX_BUFFER_SIZE_BYTES,
            output_format=build_sdk_output_format(payload.config.output_type),
        )

    async def _handle_system_message(self, message: SystemMessage) -> None:
        """Handle SDK system events that need side effects in Tracecat."""
        await self._emit_new_session_lines()

        # init: emitted once at session start; surfaces MCP server connection
        # results so we can flag failures.
        if message.subtype == "init":
            mcp_servers = message.data.get("mcp_servers")
            if isinstance(mcp_servers, list):
                for server in mcp_servers:
                    if isinstance(server, dict) and server.get("status") == "failed":
                        await self._event_writer.send_log(
                            "error",
                            "MCP server failed to connect",
                            server_name=server.get("name", "<unknown>"),
                        )

        # compact_boundary: emitted after auto-compaction, carrying the
        # pre-compaction token count for UI feedback.
        elif message.subtype == "compact_boundary":
            pre_tokens: int | None = None
            compact_metadata = message.data.get("compact_metadata")
            if isinstance(compact_metadata, dict):
                pre_tokens_value = compact_metadata.get("pre_tokens")
                if isinstance(pre_tokens_value, int):
                    pre_tokens = pre_tokens_value

            await self._event_writer.send_stream_event(
                self._build_compaction_status_event(
                    phase="completed",
                    pre_tokens=pre_tokens,
                )
            )
            self._session_flush_event.set()

        # api_retry: the CLI is retrying a failed model request itself, for
        # example after the LLM proxy ended an interrupted stream.
        elif message.subtype == "api_retry":
            await self._event_writer.send_log(
                "warning",
                "Claude SDK retrying model request",
                attempt=message.data.get("attempt"),
                max_retries=message.data.get("max_retries"),
                retry_delay_ms=message.data.get("retry_delay_ms"),
                error_status=message.data.get("error_status"),
                error=message.data.get("error"),
            )

    async def _handle_result_message(self, message: ResultMessage) -> None:
        """Send the turn's final result, or fail the turn on a model API error."""
        await self._event_writer.send_log(
            "info",
            "Agent turn completed",
            num_turns=message.num_turns,
            duration_ms=message.duration_ms,
            usage=message.usage,
        )
        # An "api_error" terminal reason means the CLI's last model request
        # failed after its own retries, for example a gateway that keeps
        # cutting streams. The result text is that API error, not an answer.
        # Keep the usage, drop the text, and fail the turn. Refusals and other
        # error results keep their existing handling.
        model_request_failed = (
            message.is_error
            and message.subtype == "success"
            and message.terminal_reason == "api_error"
        )
        if model_request_failed:
            result_output = None
        elif message.structured_output is not None:
            result_output = message.structured_output
        else:
            result_output = message.result
        await self._event_writer.send_result(
            usage=message.usage,
            num_turns=message.num_turns,
            duration_ms=message.duration_ms,
            output=result_output,
        )
        if model_request_failed:
            await self._event_writer.send_log(
                "error",
                "Claude SDK model request failed after retries",
                api_error_status=message.api_error_status,
            )
            await self._event_writer.send_error(MODEL_REQUEST_FAILED_MESSAGE)

    async def _emit_user_tool_results(self, message: UserMessage) -> None:
        """Stream non-approval tool results from SDK user messages."""
        if not isinstance(message.content, list):
            return

        for block in message.content:
            if not isinstance(block, ToolResultBlock):
                continue
            if block.tool_use_id in self._pending_approval_tool_ids:
                continue
            await self._event_writer.send_stream_event(
                UnifiedStreamEvent(
                    type=StreamEventType.TOOL_RESULT,
                    tool_call_id=block.tool_use_id,
                    tool_output=block.content,
                    is_error=block.is_error or False,
                )
            )
            self._session_flush_event.set()

    async def run(self, payload: RuntimeInitPayload) -> None:
        """Run an agent with the given initialization payload.

        This is the main entry point for sandboxed execution.
        Called after receiving init payload from orchestrator via socket.

        On resume after approval, session history already contains the
        approved or denied tool_result. The runtime sends a hidden meta tick so
        Claude Code consumes the completed history.
        """
        run_started_at = perf_counter()

        def log_benchmark_phase(phase: str, **extra: object) -> None:
            logger.info(
                "Agent benchmark phase",
                phase=phase,
                elapsed_ms=round((perf_counter() - run_started_at) * 1000, 2),
                session_id=payload.session_id,
                component="runtime",
                **extra,
            )

        self._configure_runtime_state(payload)
        log_benchmark_phase("runtime_start")
        await self._event_writer.send_log(
            "info",
            "Runtime initialized",
        )

        session_flush_task: asyncio.Task[None] | None = None
        transport: Transport | None = None
        exit_flush_done = False

        async def flush_best_effort(reason: str) -> None:
            nonlocal exit_flush_done
            if exit_flush_done or not self._sdk_session_id:
                return
            try:
                await self._emit_new_session_lines(
                    is_approval_continuation=payload.is_approval_continuation
                )
            except Exception as flush_err:
                logger.warning(
                    "Failed to flush session lines",
                    reason=reason,
                    error=str(flush_err),
                )
            exit_flush_done = True

        # Stable per-session working directory for the Claude Code CLI.
        # IMPORTANT: Must be deterministic per session_id. The CLI indexes
        # sessions by project directory (cwd), so if cwd changes between
        # turns (e.g., random mkdtemp), --resume can't find the session.
        # Both nsjail and direct mode use the same scheme for parity.
        self._ensure_working_directory(payload.session_id)

        # Write session file locally if resuming or forking
        try:
            prepared_resume = await self._prepare_resume_and_mcp(
                payload,
                write_session_file=True,
            )
            resume_session_id = prepared_resume.resume_session_id
            fork_session = prepared_resume.fork_session
            mcp_servers = prepared_resume.mcp_servers
            log_benchmark_phase(
                "runtime_resume_ready",
                resumed=resume_session_id is not None,
                fork_session=fork_session,
            )

            stderr_queue: asyncio.Queue[str] = asyncio.Queue()
            reserved_subagent_server_names = self._reserved_subagent_server_names(
                subagent.alias for subagent in payload.subagents
            )
            stdio_mcp_spec = self._stdio_mcp_server_spec(
                source_configs=payload.config.mcp_servers,
                existing_names=set(mcp_servers) | reserved_subagent_server_names,
            )
            self._stdio_approval_blocked_tools = stdio_mcp_spec.blocked_approval_tools
            stdio_mcp_servers = stdio_mcp_spec.servers
            mcp_servers.update(stdio_mcp_servers)
            agent_definitions = self._build_agent_definitions(
                payload=payload, existing_mcp_names=set(mcp_servers)
            )

            def handle_claude_stderr(line: str) -> None:
                """Forward Claude CLI stderr to loopback via queue."""
                stderr_queue.put_nowait(line)

            await self._event_writer.send_log(
                "debug",
                "MCP servers configured",
                extra={
                    "server_count": len(mcp_servers),
                    "servers": list(mcp_servers.keys()),
                },
            )

            options = self._build_options(
                payload=payload,
                resume_session_id=resume_session_id,
                fork_session=fork_session,
                mcp_servers=mcp_servers,
                stdio_mcp_servers=stdio_mcp_servers,
                stdio_tools_by_server=stdio_mcp_spec.tools_by_server,
                agent_definitions=agent_definitions,
                stderr=handle_claude_stderr,
            )

            async def drain_stderr() -> None:
                """Background task to drain stderr queue to loopback."""
                while True:
                    line = await stderr_queue.get()
                    await self._event_writer.send_log("warning", f"[stderr] {line}")

            logger.debug(
                "Creating ClaudeSDKClient",
                mcp_servers=list(mcp_servers.keys()),
            )
            _configure_claude_sdk_process_env()
            if payload.is_approval_continuation:
                query_input = self._meta_text_input_stream(APPROVAL_CONTINUATION_PROMPT)
                query_log_extra = {
                    "prompt_length": len(APPROVAL_CONTINUATION_PROMPT),
                    "is_meta": True,
                }
                logger.info(
                    "Claude runtime user prompt prepared",
                    session_id=str(payload.session_id),
                    is_continuation=True,
                    is_meta=True,
                    prompt_length=len(APPROVAL_CONTINUATION_PROMPT),
                    prompt_preview=_preview_text(APPROVAL_CONTINUATION_PROMPT),
                )
            else:
                query_input = payload.user_prompt
                query_log_extra = {"prompt_length": len(query_input)}
                logger.info(
                    "Claude runtime user prompt prepared",
                    session_id=str(payload.session_id),
                    is_continuation=False,
                    is_meta=False,
                    prompt_length=len(query_input),
                )

            transport = self._transport_factory(options)
            client = ClaudeSDKClient(options=options, transport=transport)
            logger.debug("Client created, entering context")
            async with client:
                self.client = client
                self._client_connected_event.set()
                log_benchmark_phase("runtime_client_connected")
                stderr_task = asyncio.create_task(drain_stderr())
                session_flush_task = asyncio.create_task(
                    self._flush_session_lines_when_signaled(
                        is_approval_continuation=payload.is_approval_continuation
                    )
                )
                try:
                    await self._event_writer.send_log(
                        "info",
                        "Sending query to Claude SDK",
                        is_continuation=payload.is_approval_continuation,
                        **query_log_extra,
                    )
                    if isinstance(
                        query_input, str
                    ) and self._is_manual_compaction_prompt(query_input):
                        await self._event_writer.send_stream_event(
                            self._build_compaction_status_event(phase="started")
                        )
                    await client.query(query_input)
                    log_benchmark_phase("runtime_query_sent")
                    self._query_sent_event.set()
                    await self._send_pending_interrupt()

                    await self._event_writer.send_log(
                        "debug", "Query sent, receiving response"
                    )

                    first_stream_event_logged = False
                    async for message in client.receive_response():
                        logger.debug(
                            "Received message", message_type=type(message).__name__
                        )
                        raw_sdk_session_id = getattr(message, "session_id", None)
                        sdk_session_id = (
                            raw_sdk_session_id
                            if isinstance(raw_sdk_session_id, str)
                            else None
                        )
                        await self._capture_sdk_session_id(
                            sdk_session_id,
                            resume_session_id=resume_session_id,
                            fork_session=fork_session,
                        )
                        if isinstance(message, StreamEvent):
                            if not first_stream_event_logged:
                                first_stream_event_logged = True
                                log_benchmark_phase("runtime_first_stream_event")

                            event_type = message.event.get("type")
                            if message.parent_tool_use_id is None:
                                if event_type == "message_start":
                                    self._root_message_done.clear()
                                elif event_type == "message_stop":
                                    self._root_message_done.set()

                            # Partial streaming delta - forward to UI.
                            # ping events are upstream keep-alives with no content
                            if event_type != "ping":
                                unified = self._stream_adapter.to_unified_event(message)
                                await self._event_writer.send_stream_event(unified)
                            if event_type in ("message_start", "message_stop"):
                                self._session_flush_event.set()

                        elif isinstance(message, ResultMessage):
                            log_benchmark_phase(
                                "runtime_result_received",
                                duration_ms=message.duration_ms,
                                num_turns=message.num_turns,
                            )
                            await self._handle_result_message(message)

                        elif isinstance(message, SystemMessage):
                            await self._handle_system_message(message)

                        else:
                            # AssistantMessage, UserMessage, etc.
                            await self._emit_new_session_lines()

                            if isinstance(message, AssistantMessage):
                                await self._register_assistant_tool_approvals(message)
                            elif isinstance(message, UserMessage):
                                await self._emit_user_tool_results(message)
                finally:
                    # Stop accepting interrupts before SDK context teardown
                    # closes the transport, including while stderr drains.
                    self.client = None
                    stderr_task.cancel()
                    try:
                        await stderr_task
                    except asyncio.CancelledError:
                        pass

            # CLI has exited — session file is fully flushed.
            try:
                await self._emit_new_session_lines(
                    is_approval_continuation=payload.is_approval_continuation
                )
            except Exception:
                exit_flush_done = True
                raise
            exit_flush_done = True
            log_benchmark_phase("runtime_complete")

        except Exception as e:
            await flush_best_effort("runtime_error")
            # The SDK reports a dead sandbox process as a plain Exception, so
            # recover the exit code the transport recorded before attributing.
            error: Exception = _sandbox_process_exit_error(transport) or e
            failure = agent_runtime_failure(error, fallback_message=str(e))
            # Log the attributed error's own type and message together, so the
            # two never describe different exceptions. When attribution
            # replaced the SDK's exception, its text is kept alongside as the
            # cause rather than being passed off as the attributed error's.
            log_fields: dict[str, object] = {
                "error_type": type(error).__name__,
                "error_message": str(error),
            }
            if error is not e:
                log_fields["cause_type"] = type(e).__name__
                log_fields["cause_message"] = str(e)
            await self._event_writer.send_log("error", "Runtime error", **log_fields)
            await self._event_writer.send_error(
                failure.message,
                classification=failure.classification,
                cause=error,
            )
            if error is e:
                raise
            raise error from e
        finally:
            if session_flush_task is not None:
                session_flush_task.cancel()
                with suppress(asyncio.CancelledError):
                    await session_flush_task
            await flush_best_effort("runtime_cleanup")
            self.client = None
            await self._event_writer.send_done()
