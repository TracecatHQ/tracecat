"""Agent configs carry the preset they were built from across Temporal.

Configs naming a preset keep it through the production converter; configs
recorded without one, or with an explicit null, decode unchanged. Configs
ignore any other unknown key. An unset preset stays off the wire, which
``test_dsl_converter`` covers.
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from pydantic import BaseModel

from tracecat.agent.backends.schemas import AgentWorkflowArgs
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.executor.activity import AgentExecutorInput
from tracecat.agent.preset.activities import (
    AgentPresetRef,
    ResolveAgentConfigActivityInput,
)
from tracecat.agent.preset.resolver import (
    ResolvedAgentsRuntimeConfig,
    ResolvedSubagentConfig,
)
from tracecat.agent.schemas import RunAgentArgs
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.agent.subagents import ResolvedAttachedSubagentRef
from tracecat.agent.types import AgentConfig
from tracecat.agent.workflow_config import agent_config_to_payload
from tracecat.agent.workflow_schemas import (
    AgentConfigPayload,
    MCPHttpServerConfigPayload,
    MCPStdioServerConfigPayload,
)
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.dsl._converter import PydanticORJSONPayloadConverter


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


type ConfigPaths = Callable[[dict[str, Any]], list[dict[str, Any]]]

# (payload built by today's writer, the agent configs inside it)
PAYLOAD_CASES: list[tuple[Callable[[], BaseModel], ConfigPaths]] = [
    # Durable agent workflow input.
    (_workflow_args, lambda data: [data["agent_args"]["config"]]),
    # run_agent_activity input: root config and each subagent's sandbox config.
    (_executor_input, lambda data: [data["config"], data["subagents"][0]["config"]]),
    # resolve_agent_preset_config_activity result.
    (lambda: agent_config_to_payload(_agent_config()), lambda data: [data]),
    # resolve_agents_config_activity result.
    (_resolved_subagents, lambda data: [data["subagents"][0]["config"]]),
]
PAYLOAD_CASE_IDS = [
    "workflow-args",
    "executor-input",
    "preset-config",
    "resolved-subagents",
]


def _with_config_keys(
    obj: BaseModel, config_paths: ConfigPaths, keys: dict[str, Any]
) -> Any:
    converter = PydanticORJSONPayloadConverter()
    payload = converter.to_payload(obj)
    assert payload is not None
    data = json.loads(payload.data)
    for config in config_paths(data):
        config.update(keys)
    payload.data = json.dumps(data).encode()
    return payload


@pytest.mark.parametrize(("build", "config_paths"), PAYLOAD_CASES, ids=PAYLOAD_CASE_IDS)
def test_payload_naming_a_preset_keeps_it(
    build: Callable[[], BaseModel], config_paths: ConfigPaths
) -> None:
    obj = build()
    converter = PydanticORJSONPayloadConverter()
    preset_id = str(uuid.uuid4())
    payload = _with_config_keys(obj, config_paths, {"preset_id": preset_id})

    decoded = converter.from_payload(payload, type(obj))

    reencoded = converter.to_payload(decoded)
    assert reencoded is not None
    configs = config_paths(json.loads(reencoded.data))
    assert [config["preset_id"] for config in configs] == [preset_id] * len(configs)


@pytest.mark.parametrize(("build", "config_paths"), PAYLOAD_CASES, ids=PAYLOAD_CASE_IDS)
def test_payload_with_a_null_preset_decodes_as_today(
    build: Callable[[], BaseModel], config_paths: ConfigPaths
) -> None:
    obj = build()
    converter = PydanticORJSONPayloadConverter()
    payload = _with_config_keys(obj, config_paths, {"preset_id": None})

    assert converter.from_payload(payload, type(obj)) == obj


@pytest.mark.parametrize(("build", "config_paths"), PAYLOAD_CASES, ids=PAYLOAD_CASE_IDS)
def test_payload_without_a_preset_decodes_as_today(
    build: Callable[[], BaseModel], config_paths: ConfigPaths
) -> None:
    obj = build()
    converter = PydanticORJSONPayloadConverter()
    payload = converter.to_payload(obj)
    assert payload is not None

    decoded = converter.from_payload(payload, type(obj))

    assert decoded == obj


@pytest.mark.parametrize(("build", "config_paths"), PAYLOAD_CASES, ids=PAYLOAD_CASE_IDS)
def test_payload_with_an_unknown_future_key_decodes_and_never_reemits_it(
    build: Callable[[], BaseModel], config_paths: ConfigPaths
) -> None:
    obj = build()
    converter = PydanticORJSONPayloadConverter()
    payload = _with_config_keys(obj, config_paths, {"future_key": {"nested": 1}})

    decoded = converter.from_payload(payload, type(obj))

    assert decoded == obj
    reencoded = converter.to_payload(decoded)
    assert reencoded is not None
    assert "future_key" not in json.dumps(config_paths(json.loads(reencoded.data)))


@pytest.mark.parametrize(
    ("config_type", "required"),
    [
        (SandboxAgentConfig, {"model_name": "gpt-5-mini", "model_provider": "openai"}),
        (
            AgentConfigPayload,
            {"model_name": "gpt-5-mini", "model_provider": "openai", "retries": 3},
        ),
    ],
    ids=["sandbox-config", "config-payload"],
)
def test_configs_keep_the_preset_and_drop_unknown_keys(
    config_type: type[BaseModel], required: dict[str, Any]
) -> None:
    preset_id = uuid.uuid4()
    config = config_type.model_validate(required | {"preset_id": str(preset_id)})
    assert config.model_dump()["preset_id"] == preset_id

    config = config_type.model_validate(required | {"unknown_key": "value"})
    assert "unknown_key" not in config.model_dump()


def test_stdio_mcp_server_with_unknown_keys_still_decodes_as_stdio() -> None:
    converter = PydanticORJSONPayloadConverter()
    payload = converter.to_payload(agent_config_to_payload(_agent_config()))
    assert payload is not None
    data = json.loads(payload.data)
    # A stdio server carrying an HTTP-only key and a future key.
    data["mcp_servers"] = [
        {
            "type": "stdio",
            "name": "local-tools",
            "command": "npx",
            "args": ["server"],
            "url": "http://unused.example",
            "future_key": "value",
        },
        {"name": "remote-tools", "url": "https://mcp.example", "future_key": 1},
    ]
    payload.data = json.dumps(data).encode()

    decoded = converter.from_payload(payload, AgentConfigPayload)

    assert decoded.mcp_servers is not None
    stdio, http = decoded.mcp_servers
    assert isinstance(stdio, MCPStdioServerConfigPayload)
    assert stdio.command == "npx"
    assert stdio.args == ["server"]
    assert isinstance(http, MCPHttpServerConfigPayload)
    assert http.url == "https://mcp.example"
    reencoded = converter.to_payload(decoded)
    assert reencoded is not None
    servers = json.loads(reencoded.data)["mcp_servers"]
    assert [server["type"] for server in servers] == ["stdio", "http"]
    assert "future_key" not in json.dumps(servers)
    assert "url" not in servers[0]


def test_config_naming_a_preset_with_unknown_keys_stays_a_config() -> None:
    converter = PydanticORJSONPayloadConverter()
    activity_input = ResolveAgentConfigActivityInput(
        role=_role(), source=agent_config_to_payload(_agent_config())
    )
    preset_id = uuid.uuid4()
    payload = _with_config_keys(
        activity_input,
        lambda data: [data["source"]],
        {"preset_id": str(preset_id), "future_key": "value"},
    )

    decoded = converter.from_payload(payload, ResolveAgentConfigActivityInput)

    assert isinstance(decoded.source, AgentConfigPayload)
    assert not isinstance(decoded.source, AgentPresetRef)
    assert decoded.source.preset_id == preset_id
    assert (
        decoded.model_copy(
            update={"source": decoded.source.model_copy(update={"preset_id": None})}
        )
        == activity_input
    )
