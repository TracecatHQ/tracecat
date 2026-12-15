"""Agent payloads from older workers decode here with the same thinking choice.

Older app versions write a boolean ``enable_thinking`` into the agent configs
they put on Temporal. While both versions share task queues, this version must
decode those payloads through the production converter: ``true`` runs as
``high`` and ``false`` as ``off``. An explicit ``reasoning_effort`` wins, and
payloads in today's shape decode unchanged. A null or missing level stays unset
on agent configs and defaults to ``medium`` on ``SandboxAgentConfig``.
Constructing a config directly, as in ``AgentConfig(**payload)``, must map the
keys the same way.
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from pydantic import BaseModel
from tracecat_ee.agent.schemas import AgentActionArgs

from tracecat.agent.backends.schemas import AgentWorkflowArgs
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.reasoning import DEFAULT_REASONING_EFFORT
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.executor.activity import AgentExecutorInput
from tracecat.agent.preset.resolver import (
    ResolvedAgentsRuntimeConfig,
    ResolvedSubagentConfig,
)
from tracecat.agent.schemas import RunAgentArgs
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.subagents import ResolvedAttachedSubagentRef
from tracecat.agent.types import AgentConfig
from tracecat.agent.workflow_config import agent_config_to_payload
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl._converter import PydanticORJSONPayloadConverter

# (keys written into each serialized agent config, expected reasoning effort)
CONFIG_CASES: list[tuple[dict[str, Any], ReasoningLevel | None]] = [
    # No level runs the model's default.
    ({}, None),
    ({"enable_thinking": True}, ReasoningLevel.HIGH),
    ({"enable_thinking": False}, ReasoningLevel.OFF),
    ({"enable_thinking": False, "reasoning_effort": "high"}, ReasoningLevel.HIGH),
    ({"enable_thinking": True, "reasoning_effort": "off"}, ReasoningLevel.OFF),
    ({"reasoning_effort": "max"}, ReasoningLevel.MAX),
    ({"reasoning_effort": None}, None),
]
CONFIG_CASE_IDS = [
    "default",
    "legacy-on",
    "legacy-off",
    "explicit-level-wins",
    "explicit-off-wins",
    "current-shape",
    "null-level",
]


def _role() -> Role:
    return Role(
        type="service",
        service_id="tracecat-agent-executor",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-agent-executor"],
    )


def _agent_config() -> AgentConfig:
    return AgentConfig(model_name="gpt-5-mini", model_provider="openai")


def _workflow_args() -> AgentWorkflowArgs:
    return AgentWorkflowArgs(
        role=_role(),
        agent_args=RunAgentArgs(
            user_prompt="Investigate the alert",
            session_id=uuid.uuid4(),
            config=_agent_config(),
        ),
        entity_type=AgentSessionEntity.CASE,
        entity_id=uuid.uuid4(),
    )


def _executor_input() -> AgentExecutorInput:
    config = _agent_config()
    return AgentExecutorInput(
        session_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        user_prompt="Investigate the alert",
        config=config,
        role=_role(),
        mcp_auth_token="synthetic-mcp-token",
        llm_gateway_auth_token="synthetic-llm-token",
        subagents=[
            SandboxSubagentConfig(
                alias="analyst",
                description="Use for enrichment analysis.",
                prompt="Analyze enrichment data.",
                config=SandboxAgentConfig.from_agent_config(config),
                mcp_auth_token="synthetic-subagent-token",
            )
        ],
    )


def _resolved_subagents() -> ResolvedAgentsRuntimeConfig:
    return ResolvedAgentsRuntimeConfig(
        subagents=[
            ResolvedSubagentConfig(
                binding=ResolvedAttachedSubagentRef(
                    preset="analyst",
                    preset_id=uuid.uuid4(),
                    preset_version_id=uuid.uuid4(),
                ),
                description="Use for enrichment analysis.",
                prompt="Analyze enrichment data.",
                config=agent_config_to_payload(_agent_config()),
            )
        ]
    )


def _action_args() -> AgentActionArgs:
    return AgentActionArgs(
        user_prompt="Investigate the alert",
        model_name="gpt-5-mini",
        model_provider="openai",
    )


type ConfigPaths = Callable[[dict[str, Any]], list[dict[str, Any]]]
type ThinkingChoices = Callable[[Any], list[ReasoningLevel]]

# (payload built by today's writer, its serialized configs, decoded thinking choices, sandbox flags)
PAYLOAD_CASES: list[
    tuple[Callable[[], BaseModel], ConfigPaths, ThinkingChoices, tuple[bool, ...]]
] = [
    # Durable agent workflow input.
    (
        _workflow_args,
        lambda data: [data["agent_args"]["config"]],
        lambda args: [args.agent_args.config.reasoning_effort],
        (False,),
    ),
    # run_agent_activity input: root config (AgentConfig) and each subagent's SandboxAgentConfig.
    (
        _executor_input,
        lambda data: [data["config"], data["subagents"][0]["config"]],
        lambda args: [
            args.config.reasoning_effort,
            args.subagents[0].config.reasoning_effort,
        ],
        (False, True),
    ),
    # resolve_agent_preset_config_activity result.
    (
        lambda: agent_config_to_payload(_agent_config()),
        lambda data: [data],
        lambda payload: [payload.reasoning_effort],
        (False,),
    ),
    # resolve_agents_config_activity result.
    (
        _resolved_subagents,
        lambda data: [data["subagents"][0]["config"]],
        lambda result: [result.subagents[0].config.reasoning_effort],
        (False,),
    ),
    # build_agent_args_activity result.
    (
        _action_args,
        lambda data: [data],
        lambda args: [args.reasoning_effort],
        (False,),
    ),
]


@pytest.mark.parametrize(
    ("build", "config_paths", "thinking_choices", "is_sandbox_config"),
    PAYLOAD_CASES,
    ids=[
        "workflow-args",
        "executor-input",
        "preset-config",
        "resolved-subagents",
        "action-args",
    ],
)
@pytest.mark.parametrize(("config_keys", "expected"), CONFIG_CASES, ids=CONFIG_CASE_IDS)
def test_payload_keeps_thinking_choice(
    build: Callable[[], BaseModel],
    config_paths: ConfigPaths,
    thinking_choices: ThinkingChoices,
    is_sandbox_config: tuple[bool, ...],
    config_keys: dict[str, Any],
    expected: ReasoningLevel | None,
) -> None:
    obj = build()
    converter = PydanticORJSONPayloadConverter()
    payload = converter.to_payload(obj)
    assert payload is not None
    data = json.loads(payload.data)
    for config in config_paths(data):
        # The converter omits unset fields, so action args may lack the level.
        config.pop("reasoning_effort", None)
        config.update(config_keys)
    payload.data = json.dumps(data).encode()

    decoded = converter.from_payload(payload, type(obj))

    expected_choices = [
        DEFAULT_REASONING_EFFORT if is_sandbox and expected is None else expected
        for is_sandbox in is_sandbox_config
    ]
    assert thinking_choices(decoded) == expected_choices


# (config type, its required constructor arguments)
CONSTRUCTOR_CASES: list[tuple[Callable[..., Any], dict[str, Any]]] = [
    (AgentConfig, {"model_name": "gpt-5-mini", "model_provider": "openai"}),
    (SandboxAgentConfig, {"model_name": "gpt-5-mini", "model_provider": "openai"}),
    (
        AgentConfigPayload,
        {"model_name": "gpt-5-mini", "model_provider": "openai", "retries": 3},
    ),
    (
        AgentActionArgs,
        {
            "user_prompt": "Investigate the alert",
            "model_name": "gpt-5-mini",
            "model_provider": "openai",
        },
    ),
]


@pytest.mark.parametrize(
    ("config_type", "required"),
    CONSTRUCTOR_CASES,
    ids=["agent-config", "sandbox-config", "config-payload", "action-args"],
)
@pytest.mark.parametrize(("config_keys", "expected"), CONFIG_CASES, ids=CONFIG_CASE_IDS)
def test_constructor_keeps_thinking_choice(
    config_type: Callable[..., Any],
    required: dict[str, Any],
    config_keys: dict[str, Any],
    expected: ReasoningLevel | None,
) -> None:
    """Pydantic dataclass constructors validate ``ArgsKwargs``, not a dict."""
    config = config_type(**required, **config_keys)

    expected_level = (
        DEFAULT_REASONING_EFFORT
        if config_type is SandboxAgentConfig and expected is None
        else expected
    )
    assert config.reasoning_effort == expected_level
