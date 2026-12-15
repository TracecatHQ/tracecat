"""AI agent with tool calling capabilities. Returns the output and full message history."""

from typing import Annotated, Any

from pydantic import Field
from typing_extensions import Doc

from tracecat_registry import registry
from tracecat_registry._internal.exceptions import ActionIsInterfaceError
from tracecat_registry.fields import (
    ActionType,
    AgentModel,
    AgentPreset,
    MCPIntegration,
    ModelSelection,
    TextArea,
)
from tracecat_registry.sdk.agents import OutputType, ReasoningEffort

LEGACY_MODEL_FIELD_DEPRECATION_MESSAGE = "Use `model` instead."
"""Deprecation message for raw model selection fields."""
LEGACY_MODEL_FIELD_SCHEMA_EXTRA: dict[str, Any] = {
    "x-tracecat-deprecation-message": LEGACY_MODEL_FIELD_DEPRECATION_MESSAGE
}
LEGACY_PRESET_VERSION_DEPRECATION_MESSAGE = (
    "Preset agents always resolve the current head."
)
LEGACY_PRESET_VERSION_SCHEMA_EXTRA: dict[str, Any] = {
    "x-tracecat-deprecation-message": LEGACY_PRESET_VERSION_DEPRECATION_MESSAGE
}


@registry.register(
    default_title="AI agent",
    description="AI agent with tool calling capabilities. Returns the output and full message history.",
    display_group="AI",
    doc_url="https://docs.tracecat.com/agents/ai-agent",
    namespace="ai",
)
async def agent(
    user_prompt: Annotated[
        str,
        Doc("User prompt to the agent."),
        TextArea(),
    ],
    model: Annotated[
        ModelSelection | None,
        Doc("Model to use. Pick from the list of models enabled for this workspace."),
        AgentModel(),
    ] = None,
    model_name: Annotated[
        str | None,
        Doc("Deprecated model name. Use `model` instead."),
        Field(
            deprecated=True,
            json_schema_extra=LEGACY_MODEL_FIELD_SCHEMA_EXTRA,
        ),
    ] = None,
    model_provider: Annotated[
        str | None,
        Doc("Deprecated model provider. Use `model` instead."),
        Field(
            deprecated=True,
            json_schema_extra=LEGACY_MODEL_FIELD_SCHEMA_EXTRA,
        ),
    ] = None,
    actions: Annotated[
        list[str] | None,
        Doc("Actions (e.g. 'tools.slack.post_message') to include in the agent."),
        ActionType(multiple=True),
    ] = None,
    mcp_integrations: Annotated[
        list[str] | None,
        Doc("Saved MCP integrations to include in the agent."),
        MCPIntegration(multiple=True),
    ] = None,
    instructions: Annotated[
        str | None, Doc("Instructions for the agent."), TextArea()
    ] = None,
    output_type: Annotated[
        OutputType | None,
        Doc(
            "Output type for agent responses. Select from a list of supported types or provide a JSONSchema."
        ),
    ] = None,
    session_id: Annotated[
        str | None,
        Doc(
            "Optional existing agent session ID to continue from. If provided, the session must already exist."
        ),
    ] = None,
    model_settings: Annotated[
        dict[str, Any] | None, Doc("Model settings for the agent.")
    ] = None,
    max_tool_calls: Annotated[
        int | None,
        Doc("Maximum number of tool calls for the agent. Unlimited by default."),
    ] = None,
    max_requests: Annotated[
        int | None,
        Doc("Maximum number of requests for the agent. Unlimited by default."),
    ] = None,
    retries: Annotated[int, Doc("Number of retries for the agent.")] = 3,
    reasoning_effort: Annotated[
        ReasoningEffort | None,
        Doc(
            "Reasoning effort for the run. A level the model does not support "
            "runs as the nearest lower supported level. On Claude models without "
            "effort levels, the level sets the thinking budget. Omit it to "
            "default to medium (rounded to nearest supported; off for non-reasoning)."
        ),
    ] = None,
    enable_thinking: Annotated[
        bool | None,
        Doc("Deprecated. Use `reasoning_effort` instead: true is high, false is off."),
        Field(deprecated=True),
    ] = None,
    # Paid feature
    tool_approvals: Annotated[
        dict[str, bool] | None,
        Doc(
            "Per-tool approval overrides keyed by action name (e.g. 'core.cases.create_case'). Use true to require approval, false to allow auto-execution."
        ),
    ] = None,
    tool_tunnels: Annotated[
        dict[str, str] | None,
        Doc(
            "Workspace tunnel name keyed by action name (e.g. 'tools.sublime_security.list_messages'). Calls to that tool go through the tunnel."
        ),
    ] = None,
) -> dict[str, Any]:
    raise ActionIsInterfaceError()


@registry.register(
    default_title="Run agent preset",
    description=(
        "Run an AI agent using a saved agent preset. Tools come from the preset "
        "and its skills."
    ),
    display_group="AI",
    namespace="ai",
)
async def preset_agent(
    preset: Annotated[
        str,
        Doc("Preset of the agent to run (e.g. 'security-analyst')."),
        AgentPreset(),
    ],
    user_prompt: Annotated[
        str,
        Doc("User prompt to the agent."),
        TextArea(),
    ],
    preset_version: Annotated[
        int | None,
        Doc(
            "Deprecated compatibility input. Preset agents always resolve the current head."
        ),
        Field(
            deprecated=True,
            json_schema_extra=LEGACY_PRESET_VERSION_SCHEMA_EXTRA,
        ),
    ] = None,
    actions: Annotated[
        list[str] | None,
        Doc(
            "Optional. Swaps the preset's registry actions for this run (MCP tools "
            "stay; an empty list is ignored). Handy for tests and evals; tools the "
            "agent normally needs fit better on the preset or a skill."
        ),
        ActionType(multiple=True),
    ] = None,
    instructions: Annotated[
        str | None,
        Doc(
            "Appended to the preset instructions for this run; durable instructions "
            "fit better on the preset."
        ),
        TextArea(),
    ] = None,
    output_type: Annotated[
        OutputType | None,
        Doc(
            "Optional. Replaces the preset's output type for this run. Select from "
            "a list of supported types or provide a JSONSchema."
        ),
    ] = None,
    session_id: Annotated[
        str | None,
        Doc(
            "Optional existing agent session ID to continue from. If provided, the session must already exist."
        ),
    ] = None,
    max_tool_calls: Annotated[
        int | None,
        Doc("Maximum number of tool calls for the agent. Unlimited by default."),
    ] = None,
    max_requests: Annotated[
        int | None,
        Doc("Maximum number of requests for the agent. Unlimited by default."),
    ] = None,
    channel: Annotated[
        str | None,
        Doc(
            "Optional. Posts the agent's reply as a new synced thread: a Slack "
            "channel ID, or the email of a user who linked Slack for a DM. Replies "
            "in the thread continue the session. Needs the preset's channel bot."
        ),
    ] = None,
) -> dict[str, Any]:
    raise ActionIsInterfaceError()


@registry.register(
    default_title="AI action",
    description="Call an LLM with a given prompt and model.",
    display_group="AI",
    doc_url="https://docs.tracecat.com/agents/ai-action",
    namespace="ai",
)
async def action(
    user_prompt: Annotated[
        str,
        Doc("User prompt to the agent."),
        TextArea(),
    ],
    model: Annotated[
        ModelSelection | None,
        Doc("Model to use. Pick from the list of models enabled for this workspace."),
        AgentModel(),
    ] = None,
    model_name: Annotated[
        str | None,
        Doc("Deprecated model name. Use `model` instead."),
        Field(
            deprecated=True,
            json_schema_extra=LEGACY_MODEL_FIELD_SCHEMA_EXTRA,
        ),
    ] = None,
    model_provider: Annotated[
        str | None,
        Doc("Deprecated model provider. Use `model` instead."),
        Field(
            deprecated=True,
            json_schema_extra=LEGACY_MODEL_FIELD_SCHEMA_EXTRA,
        ),
    ] = None,
    instructions: Annotated[
        str | None, Doc("Instructions for the agent."), TextArea()
    ] = None,
    output_type: Annotated[
        OutputType | None,
        Doc(
            "Output type for agent responses. Select from a list of supported types or provide a JSONSchema."
        ),
    ] = None,
    model_settings: Annotated[
        dict[str, Any] | None, Doc("Model settings for the agent.")
    ] = None,
    max_requests: Annotated[
        int | None,
        Doc("Maximum number of requests for the agent. Unlimited by default."),
    ] = None,
    retries: Annotated[int, Doc("Number of retries for the agent.")] = 3,
    reasoning_effort: Annotated[
        ReasoningEffort | None,
        Doc(
            "Reasoning effort for the run. A level the model does not support "
            "runs as the nearest lower supported level. On Claude models without "
            "effort levels, the level sets the thinking budget. Omit it to "
            "default to medium (rounded to nearest supported; off for non-reasoning)."
        ),
    ] = None,
    enable_thinking: Annotated[
        bool | None,
        Doc("Deprecated. Use `reasoning_effort` instead: true is high, false is off."),
        Field(deprecated=True),
    ] = None,
) -> dict[str, Any]:
    """Call an LLM with a given prompt and model (no tools)."""
    raise ActionIsInterfaceError()
