"""Agents without a reasoning level default to medium, resolved to supported levels.

Non-reasoning (off-only) models stay off with no thinking parameter; conflicting
levels on a shared model route leave thinking fields as the runtime sent them.
"""

from typing import Any
from uuid import UUID

import orjson
import pytest

from tests.unit.test_claude_code_reasoning import _platform_models, _reasoning_fields
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.server_facts import (
    compute_stored_auto_match,
    resolve_catalog_row_facts,
)
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.common.types import SandboxAgentConfig, SandboxSubagentConfig
from tracecat.agent.executor.activity import _config_with_catalog_facts
from tracecat.agent.gateway_reasoning import send_reasoning_level_as_provider_parameter
from tracecat.agent.sandbox.llm_proxy import LLMRoutingPlan, build_llm_routing_plan

# A custom Bedrock Claude row without explicit reasoning_effort.
_BEDROCK_CLAUDE_UNSET = SandboxAgentConfig(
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


def _claude_forwarded(
    plan: LLMRoutingPlan, body: dict, *, model_facts: CatalogModelFacts | None = None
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
        forwarded, provider, model_facts=model_facts
    )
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
                # Root defaults to medium while child on same route asks for high -> conflict leaves route unrestated.
                "openai/gpt-5": None,
                "openai/gpt-5.1": ReasoningLevel.LOW,
                "openai/gpt-5.2": ReasoningLevel.MEDIUM,
            },
            id="defaults-unset-agents-to-medium",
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
                "anthropic/claude-sonnet-4-5": ReasoningLevel.MEDIUM,
                "openai/gpt-5": ReasoningLevel.MEDIUM,
            },
            id="both-unset-agents-default-to-medium",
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
            {"bedrock/prod-assistant": ReasoningLevel.MEDIUM},
            id="cloud-row-targets-claude-defaults-medium",
        ),
        pytest.param(
            _resolved("claude-opus-4-6", ReasoningLevel.LOW),
            [_subagent(_CLAUDE_NAMED_VERTEX_GEMINI)],
            {"vertex_ai/claude-alt": ReasoningLevel.MEDIUM},
            id="cloud-row-named-claude-targets-gemini-defaults-medium",
        ),
    ],
)
def test_routing_plan_reasoning_by_model(
    root: SandboxAgentConfig,
    children: list[SandboxSubagentConfig],
    expected: dict[str, ReasoningLevel | None],
) -> None:
    plan = build_llm_routing_plan(root, children)

    assert {model: plan.reasoning_for(model) for model in expected} == expected


def _bedrock_facts(model_name: str) -> CatalogModelFacts:
    assignment = compute_stored_auto_match("bedrock", model_name, {})
    return resolve_catalog_row_facts(
        {},
        organization_id=UUID("00000000-0000-0000-0000-000000000001"),
        model_provider="bedrock",
        matched_model_id=assignment.matched_model_id,
        match_source=assignment.match_source,
    )


# Bodies the bundled CLI sends under the runtime's flags in a mixed session.
_MIXED_SESSION_CASES = [
    pytest.param(
        # Opus at high sets --max-thinking-tokens 1024; unset Haiku child defaults to medium (2048 budget).
        _resolved("claude-opus-4-6", ReasoningLevel.HIGH),
        _resolved("claude-haiku-4-5", None),
        {
            "model": "anthropic/claude-haiku-4-5",
            "max_tokens": 32000,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        },
        None,
        {"thinking": {"type": "enabled", "budget_tokens": 2048}},
        id="default-medium-budget-child",
    ),
    pytest.param(
        _resolved("claude-opus-4-6", ReasoningLevel.HIGH),
        _resolved("claude-haiku-4-5", None),
        {
            "model": "anthropic/claude-haiku-4-5",
            "max_tokens": 1500,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        },
        None,
        {"thinking": {"type": "enabled", "budget_tokens": 1499}},
        id="default-medium-budget-child-capped-by-max-tokens",
    ),
    pytest.param(
        # Unset Opus 4.7 child defaults to medium.
        _resolved("claude-opus-4-6", ReasoningLevel.LOW),
        _resolved("claude-opus-4-7", None),
        {
            "model": "anthropic/claude-opus-4-7",
            "max_tokens": 64000,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "low"},
        },
        None,
        {"thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"}},
        id="default-medium-adaptive-child",
    ),
    pytest.param(
        _resolved("claude-haiku-4-5", None),
        _resolved("claude-opus-4-6", ReasoningLevel.LOW),
        {
            "model": "anthropic/claude-haiku-4-5",
            "max_tokens": 32000,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        },
        None,
        {"thinking": {"type": "enabled", "budget_tokens": 2048}},
        id="default-medium-budget-root",
    ),
    pytest.param(
        # Unset Bedrock Claude child defaults to medium when DB catalog facts exist.
        _resolved("claude-opus-4-6", ReasoningLevel.LOW),
        _BEDROCK_CLAUDE_UNSET,
        {
            "model": f"bedrock/{_BEDROCK_CLAUDE_UNSET.model_name}",
            "max_tokens": 32000,
            "thinking": {"type": "enabled", "budget_tokens": 1024},
            "output_config": {"effort": "low"},
        },
        _bedrock_facts(_BEDROCK_CLAUDE_UNSET.model_name),
        {"thinking": {"type": "enabled", "budget_tokens": 2048}},
        id="unset-bedrock-claude-defaults-medium",
    ),
    pytest.param(
        # Shared model with conflicting levels (low vs default medium): proxy leaves CLI fields intact.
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
        None,
        {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}},
        id="shared-model-conflicting-levels-unrestated",
    ),
]  # fmt: skip


@pytest.mark.parametrize(
    ("root", "child", "sent", "model_facts", "expected"), _MIXED_SESSION_CASES
)
def test_unset_claude_agent_defaults_to_medium_in_mixed_sessions(
    root: SandboxAgentConfig,
    child: SandboxAgentConfig,
    sent: dict[str, Any],
    model_facts: CatalogModelFacts | None,
    expected: dict[str, Any],
) -> None:
    plan = build_llm_routing_plan(root, [_subagent(child)])

    assert _claude_forwarded(plan, sent, model_facts=model_facts) == expected


def test_off_only_claude_model_sends_no_thinking_parameter() -> None:
    off_only = CatalogModelFacts(reasoning_levels=(ReasoningLevel.OFF,))
    resolved = _config_with_catalog_facts(
        SandboxAgentConfig(model_name="claude-3-5-haiku", model_provider="anthropic"),
        off_only,
    )
    assert resolved.reasoning_effort == ReasoningLevel.OFF
    plan = build_llm_routing_plan(resolved)
    forwarded = _claude_forwarded(
        plan,
        {
            "model": "anthropic/claude-3-5-haiku",
            "max_tokens": 8192,
            "thinking": {"type": "disabled"},
            "output_config": {"effort": "medium"},
        },
        model_facts=off_only,
    )
    assert forwarded == {}
