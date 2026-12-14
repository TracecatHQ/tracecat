"""Agents without a reasoning level run their model's default.

A non-Claude agent's request loses its reasoning fields. A Claude agent runs its
catalog default, or high beside agents that set the CLI's thinking flags.
"""

from typing import Any

import orjson
import pytest

from tests.unit.test_claude_code_reasoning import _platform_models, _reasoning_fields
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.executor.activity import _config_with_catalog_facts
from tracecat.agent.gateway_reasoning import send_reasoning_level_as_provider_parameter
from tracecat.agent.sandbox.llm_proxy import LLMRoutingPlan, build_llm_routing_plan
from tracecat.agent.sandbox.llm_reasoning import (
    StripReasoning,
    without_reasoning_fields,
)

# A custom Bedrock Claude row without a catalog default level.
_BEDROCK_CLAUDE_WITHOUT_DEFAULT = SandboxAgentConfig(
    model_name="us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    model_provider="bedrock",
)
# A Bedrock row with a display name whose target is Claude.
_NAMED_BEDROCK_CLAUDE = SandboxAgentConfig(
    model_name="prod-assistant",
    model_provider="bedrock",
    target_model_name="anthropic.claude-sonnet-4-5-20250929-v1:0",
)
# A Vertex row named like Claude whose target is Gemini.
_CLAUDE_NAMED_VERTEX_GEMINI = SandboxAgentConfig(
    model_name="claude-alt",
    model_provider="vertex_ai",
    target_model_name="gemini-2.5-pro",
)


def _subagent(
    config: SandboxAgentConfig,
    *,
    alias: str = "child",
    model_route: str | None = None,
) -> SandboxSubagentConfig:
    return SandboxSubagentConfig(
        alias=alias,
        description="Synthetic child",
        prompt="Synthetic prompt",
        model_route=model_route,
        config=config,
        mcp_auth_token="synthetic-token",
    )


def _resolved(model_name: str, level: ReasoningLevel | None) -> SandboxAgentConfig:
    """An Anthropic agent's config after the executor applies its platform catalog row."""
    [row] = [
        row for row in _platform_models("anthropic") if row["model_name"] == model_name
    ]
    return _config_with_catalog_facts(
        SandboxAgentConfig(
            model_name=model_name, model_provider="anthropic", reasoning_effort=level
        ),
        CatalogModelFacts.from_metadata(row["metadata"]),
    )


def _claude_forwarded(plan: LLMRoutingPlan, body: dict) -> dict:
    """The reasoning fields reaching upstream after host proxy + gateway translation."""
    request = plan.managed_route.prepare_forward_request(
        path="/v1/messages",
        headers={"Content-Type": "application/json"},
        body=orjson.dumps(body),
        data=body,
        reasoning=plan.reasoning_for(body["model"]),
    )
    forwarded = orjson.loads(request.body)
    provider = body["model"].partition("/")[0]
    send_reasoning_level_as_provider_parameter(forwarded, provider)
    return _reasoning_fields({"body": forwarded})


@pytest.mark.parametrize(
    ("root", "children", "expected"),
    [
        pytest.param(
            SandboxAgentConfig(model_name="gpt-5", model_provider="openai"),
            [
                _subagent(
                    SandboxAgentConfig(
                        model_name="gpt-5",
                        model_provider="openai",
                        reasoning_effort=ReasoningLevel.HIGH,
                    ),
                    alias="same",
                    model_route="openai/gpt-5",
                ),
                _subagent(
                    SandboxAgentConfig(
                        model_name="gpt-5.1",
                        model_provider="openai",
                        reasoning_effort=ReasoningLevel.LOW,
                    ),
                    alias="other",
                    model_route="openai/gpt-5.1",
                ),
                _subagent(
                    SandboxAgentConfig(model_name="gpt-5.2", model_provider="openai"),
                    alias="default",
                    model_route="openai/gpt-5.2",
                ),
            ],
            {
                "openai/gpt-5": ReasoningLevel.HIGH,
                "openai/gpt-5.1": ReasoningLevel.LOW,
                "openai/gpt-5.2": StripReasoning.FIELDS,
            },
            id="restates-leveled-beside-model-default",
        ),
        pytest.param(
            SandboxAgentConfig(
                model_name="claude-sonnet-4-5", model_provider="anthropic"
            ),
            [
                _subagent(
                    SandboxAgentConfig(model_name="gpt-5", model_provider="openai"),
                    alias="default",
                    model_route="openai/gpt-5",
                )
            ],
            {
                "anthropic/claude-sonnet-4-5": None,
                "openai/gpt-5": StripReasoning.FIELDS,
            },
            id="leaves-claude-alone-when-no-agent-has-level",
        ),
        pytest.param(
            SandboxAgentConfig(
                model_name="gemini-3-pro-preview",
                model_provider="gemini",
                reasoning_effort=ReasoningLevel.LOW,
            ),
            [
                _subagent(
                    SandboxAgentConfig(
                        model_name="gemini-3-pro-preview",
                        model_provider="gemini",
                        reasoning_effort=ReasoningLevel.LOW,
                    ),
                    alias="same",
                    model_route="gemini/gemini-3-pro-preview",
                ),
                _subagent(
                    SandboxAgentConfig(
                        model_name="gemini-3-pro-preview",
                        model_provider="gemini",
                        reasoning_effort=ReasoningLevel.HIGH,
                    ),
                    alias="other",
                    model_route="gemini/gemini-3-pro-preview",
                ),
            ],
            {"gemini/gemini-3-pro-preview": None},
            id="leaves-conflicting-levels-unrestated",
        ),
        pytest.param(
            _resolved("claude-opus-4-6", ReasoningLevel.LOW),
            [_subagent(_NAMED_BEDROCK_CLAUDE)],
            {"bedrock/prod-assistant": ReasoningLevel.HIGH},
            id="cloud-row-targets-claude",
        ),
        pytest.param(
            _resolved("claude-opus-4-6", ReasoningLevel.LOW),
            [_subagent(_CLAUDE_NAMED_VERTEX_GEMINI)],
            {"vertex_ai/claude-alt": StripReasoning.FIELDS},
            id="cloud-row-named-claude-targets-gemini",
        ),
    ],
)
def test_routing_plan_reasoning_by_model(
    root: SandboxAgentConfig,
    children: list[SandboxSubagentConfig],
    expected: dict[str, ReasoningLevel | StripReasoning | None],
) -> None:
    plan = build_llm_routing_plan(root, children)

    assert {model: plan.reasoning_for(model) for model in expected} == expected


# Bodies the bundled CLI sends under the runtime's flags in a mixed session.
_MIXED_SESSION_CASES = [
    pytest.param(
        # Opus at high sets --max-thinking-tokens 1024 and --effort high.
        _resolved("claude-opus-4-6", ReasoningLevel.HIGH),
        _resolved("claude-haiku-4-5", None),
        {
            "model": "anthropic/claude-haiku-4-5",
            "max_tokens": 32000,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        },
        {"thinking": {"type": "enabled", "budget_tokens": 4096}},
        id="catalog-default-budget-child",
    ),
    pytest.param(
        _resolved("claude-opus-4-6", ReasoningLevel.HIGH),
        _resolved("claude-haiku-4-5", None),
        {
            "model": "anthropic/claude-haiku-4-5",
            "max_tokens": 2048,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        },
        {"thinking": {"type": "enabled", "budget_tokens": 2047}},
        id="catalog-default-budget-child-capped-by-max-tokens",
    ),
    pytest.param(
        # The child inherits the root's --effort.
        _resolved("claude-opus-4-6", ReasoningLevel.LOW),
        _resolved("claude-opus-4-7", None),
        {
            "model": "anthropic/claude-opus-4-7",
            "max_tokens": 64000,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "low"},
        },
        {"thinking": {"type": "adaptive"}, "output_config": {"effort": "xhigh"}},
        id="catalog-default-adaptive-child",
    ),
    pytest.param(
        _resolved("claude-haiku-4-5", None),
        _resolved("claude-opus-4-6", ReasoningLevel.LOW),
        {
            "model": "anthropic/claude-haiku-4-5",
            "max_tokens": 32000,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        },
        {"thinking": {"type": "enabled", "budget_tokens": 4096}},
        id="catalog-default-root",
    ),
    pytest.param(
        # An off root beside an agent without a level sets no CLI flags.
        _resolved("claude-opus-4-6", ReasoningLevel.OFF),
        _BEDROCK_CLAUDE_WITHOUT_DEFAULT,
        {
            "model": f"bedrock/{_BEDROCK_CLAUDE_WITHOUT_DEFAULT.model_name}",
            "max_tokens": 32000,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "xhigh"},
        },
        {"thinking": {"type": "adaptive"}, "output_config": {"effort": "xhigh"}},
        id="off-root-beside-child-without-catalog-default",
    ),
    pytest.param(
        # Without a catalog default, Claude runs high beside a leveled agent.
        _resolved("claude-opus-4-6", ReasoningLevel.LOW),
        _BEDROCK_CLAUDE_WITHOUT_DEFAULT,
        {
            "model": f"bedrock/{_BEDROCK_CLAUDE_WITHOUT_DEFAULT.model_name}",
            "max_tokens": 32000,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
            "output_config": {"effort": "low"},
        },
        {"thinking": {"type": "enabled", "budget_tokens": 4096}},
        id="no-catalog-default-runs-high",
    ),
    pytest.param(
        # Shared model: proxy cannot tell the two agents' requests apart.
        SandboxAgentConfig(
            model_name="claude-opus-4-6",
            model_provider="anthropic",
            reasoning_effort=ReasoningLevel.LOW,
        ),
        SandboxAgentConfig(model_name="claude-opus-4-6", model_provider="anthropic"),
        {
            "model": "anthropic/claude-opus-4-6",
            "max_tokens": 64000,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "low"},
        },
        {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}},
        id="shared-model-runs-leveled-agents-level",
    ),
]  # fmt: skip


@pytest.mark.parametrize(("root", "child", "sent", "expected"), _MIXED_SESSION_CASES)
def test_model_default_claude_agent_runs_the_catalog_default_in_mixed_sessions(
    root: SandboxAgentConfig,
    child: SandboxAgentConfig,
    sent: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    plan = build_llm_routing_plan(root, [_subagent(child)])

    assert _claude_forwarded(plan, sent) == expected


def test_dropping_reasoning_keeps_other_output_config() -> None:
    body = {
        "model": "openai/gpt-5",
        "thinking": {"type": "adaptive"},
        "reasoning_effort": "high",
        "output_config": {"effort": "high", "format": {"type": "json_schema"}},
    }

    assert without_reasoning_fields(body) == {
        "model": "openai/gpt-5",
        "output_config": {"format": {"type": "json_schema"}},
    }
    assert "output_config" not in without_reasoning_fields(
        {"output_config": {"effort": "high"}}
    )
