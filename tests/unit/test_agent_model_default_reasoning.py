"""Agents without a reasoning level run their model's default.

A non-Claude agent's request loses its reasoning fields. A Claude agent runs its
catalog default, or high beside agents that set the CLI's thinking flags.
"""

from typing import Any

import orjson
import pytest
from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from tests.unit.test_claude_code_reasoning import _platform_models, _reasoning_fields
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.executor.activity import _config_with_catalog_facts
from tracecat.agent.gateway_reasoning import send_reasoning_level_as_provider_parameter
from tracecat.agent.runtime.claude_code.reasoning import claude_code_reasoning_options
from tracecat.agent.sandbox.llm_proxy import LLMRoutingPlan, build_llm_routing_plan
from tracecat.agent.sandbox.llm_reasoning import (
    StripReasoning,
    without_reasoning_fields,
)


def _openai_child(
    alias: str, model_name: str, level: ReasoningLevel | None
) -> SandboxSubagentConfig:
    return SandboxSubagentConfig(
        alias=alias,
        description="Synthetic child",
        prompt="Synthetic prompt",
        model_route=f"openai/{model_name}",
        config=SandboxAgentConfig(
            model_name=model_name,
            model_provider="openai",
            reasoning_effort=level,
        ),
        mcp_auth_token="synthetic-token",
    )


def test_routing_plan_restates_leveled_agents_beside_model_default_ones() -> None:
    plan = build_llm_routing_plan(
        SandboxAgentConfig(model_name="gpt-5", model_provider="openai"),
        [
            _openai_child("same", "gpt-5", ReasoningLevel.HIGH),
            _openai_child("other", "gpt-5.1", ReasoningLevel.LOW),
            _openai_child("default", "gpt-5.2", None),
        ],
    )

    # A model-default agent sharing a model runs the leveled agent's level.
    assert plan.reasoning_for("openai/gpt-5") == ReasoningLevel.HIGH
    assert plan.reasoning_for("openai/gpt-5.1") == ReasoningLevel.LOW
    assert plan.reasoning_for("openai/gpt-5.2") == StripReasoning.FIELDS


def test_routing_plan_leaves_claude_models_alone_when_no_agent_has_a_level() -> None:
    plan = build_llm_routing_plan(
        SandboxAgentConfig(model_name="claude-sonnet-4-5", model_provider="anthropic"),
        [_openai_child("default", "gpt-5", None)],
    )

    # No level sets the CLI's thinking flags, so its own default applies.
    assert plan.reasoning_for("anthropic/claude-sonnet-4-5") is None
    assert plan.reasoning_for("openai/gpt-5") == StripReasoning.FIELDS


# A custom Bedrock Claude row without catalog metadata, so it has no default level.
_BEDROCK_CLAUDE_WITHOUT_DEFAULT = SandboxAgentConfig(
    model_name="arn:aws:bedrock:us-east-1:000000000000:application-inference-profile/synthetic",
    model_provider="bedrock",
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


def _claude_child(config: SandboxAgentConfig) -> SandboxSubagentConfig:
    return SandboxSubagentConfig(
        alias="child",
        description="Synthetic child",
        prompt="Synthetic prompt",
        config=config,
        mcp_auth_token="synthetic-token",
    )


def _claude_forwarded(
    plan: LLMRoutingPlan,
    body: dict,
    *,
    reasoning_levels: tuple[ReasoningLevel, ...] | None = None,
) -> dict:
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
    send_reasoning_level_as_provider_parameter(
        forwarded, provider, reasoning_levels=reasoning_levels
    )
    return _reasoning_fields({"body": forwarded})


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
        {
            "thinking": {"type": "enabled", "budget_tokens": 4096},
        },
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
        {
            "thinking": {"type": "enabled", "budget_tokens": 2047},
        },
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
        {
            "thinking": {"type": "enabled", "budget_tokens": 4096},
        },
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
]  # fmt: skip


@pytest.mark.parametrize(("root", "child", "sent", "expected"), _MIXED_SESSION_CASES)
def test_model_default_claude_agent_runs_the_catalog_default_in_mixed_sessions(
    root: SandboxAgentConfig,
    child: SandboxAgentConfig,
    sent: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    plan = build_llm_routing_plan(root, [_claude_child(child)])
    levels = (
        (ReasoningLevel.OFF, ReasoningLevel.LOW, ReasoningLevel.HIGH)
        if sent["model"].startswith("bedrock/")
        else None
    )

    assert _claude_forwarded(plan, sent, reasoning_levels=levels) == expected


def test_claude_agent_without_a_catalog_default_runs_high_in_mixed_sessions() -> None:
    plan = build_llm_routing_plan(
        _resolved("claude-opus-4-6", ReasoningLevel.LOW),
        [_claude_child(_BEDROCK_CLAUDE_WITHOUT_DEFAULT)],
    )
    sent = {
        "model": f"bedrock/{_BEDROCK_CLAUDE_WITHOUT_DEFAULT.model_name}",
        "max_tokens": 32000,
        "thinking": {"type": "enabled", "budget_tokens": 1024},
        "output_config": {"effort": "low"},
    }

    assert _claude_forwarded(
        plan,
        sent,
        reasoning_levels=(ReasoningLevel.OFF, ReasoningLevel.LOW, ReasoningLevel.HIGH),
    ) == {
        "thinking": {"type": "enabled", "budget_tokens": 4096},
    }


def test_claude_agent_alone_without_a_catalog_default_is_untouched() -> None:
    plan = build_llm_routing_plan(_BEDROCK_CLAUDE_WITHOUT_DEFAULT)
    body = {
        "model": f"bedrock/{_BEDROCK_CLAUDE_WITHOUT_DEFAULT.model_name}",
        "max_tokens": 32000,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "xhigh"},
    }
    raw = orjson.dumps(body)

    request = plan.managed_route.prepare_forward_request(
        path="/v1/messages",
        headers={"Content-Type": "application/json"},
        body=raw,
        data=body,
        reasoning=plan.reasoning_for(body["model"]),
    )

    assert request.body == raw


def test_model_default_agent_sharing_a_model_runs_the_leveled_agents_level() -> None:
    plan = build_llm_routing_plan(
        SandboxAgentConfig(
            model_name="claude-opus-4-6",
            model_provider="anthropic",
            reasoning_effort=ReasoningLevel.LOW,
        ),
        [
            _claude_child(
                SandboxAgentConfig(
                    model_name="claude-opus-4-6", model_provider="anthropic"
                )
            )
        ],
    )
    sent = {
        "model": "anthropic/claude-opus-4-6",
        "max_tokens": 64000,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "low"},
    }

    # The proxy cannot tell the two agents' requests apart.
    assert plan.reasoning_for("anthropic/claude-opus-4-6") == ReasoningLevel.LOW
    assert _claude_forwarded(plan, sent) == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "low"},
    }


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


@pytest.mark.parametrize(
    ("child", "expected"),
    [
        pytest.param(_NAMED_BEDROCK_CLAUDE, ReasoningLevel.HIGH, id="targets-claude"),
        pytest.param(
            _CLAUDE_NAMED_VERTEX_GEMINI,
            StripReasoning.FIELDS,
            id="named-claude-targets-gemini",
        ),
    ],
)
def test_model_default_cloud_row_is_classed_by_its_target(
    child: SandboxAgentConfig, expected: ReasoningLevel | StripReasoning
) -> None:
    plan = build_llm_routing_plan(
        _resolved("claude-opus-4-6", ReasoningLevel.LOW), [_claude_child(child)]
    )

    assert plan.reasoning_for(f"{child.model_provider}/{child.model_name}") == expected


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


def test_cli_gets_no_thinking_flags_without_a_level() -> None:
    options = claude_code_reasoning_options(
        None, model_provider="anthropic", model_name="claude-sonnet-4-5"
    )

    args = SubprocessCLITransport(
        prompt="hi",
        options=ClaudeAgentOptions(
            thinking=options.thinking, effort=options.effort, cli_path="claude"
        ),
    )._build_command()

    for flag in ("--thinking", "--max-thinking-tokens", "--effort"):
        assert flag not in args


def test_routing_plan_leaves_a_model_sent_at_different_levels_unrestated() -> None:
    def agent(alias: str, level: ReasoningLevel) -> SandboxSubagentConfig:
        return SandboxSubagentConfig(
            alias=alias,
            description="Synthetic child",
            prompt="Synthetic prompt",
            model_route="gemini/gemini-3-pro-preview",
            config=SandboxAgentConfig(
                model_name="gemini-3-pro-preview",
                model_provider="gemini",
                reasoning_effort=level,
            ),
            mcp_auth_token="synthetic-token",
        )

    plan = build_llm_routing_plan(
        SandboxAgentConfig(
            model_name="gemini-3-pro-preview",
            model_provider="gemini",
            reasoning_effort=ReasoningLevel.LOW,
        ),
        [agent("same", ReasoningLevel.LOW), agent("other", ReasoningLevel.HIGH)],
    )

    assert plan.reasoning_for("gemini/gemini-3-pro-preview") is None
