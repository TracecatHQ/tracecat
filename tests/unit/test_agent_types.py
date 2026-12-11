import pytest
from temporalio.converter import value_to_type

from tracecat.agent import types as agent_types
from tracecat.agent.types import AgentConfig, clamp_agent_timeout_seconds


def test_temporal_converter_decodes_agent_config_with_mcp_servers() -> None:
    config = value_to_type(
        AgentConfig,
        {
            "model_name": "claude-3-5-sonnet-20241022",
            "model_provider": "anthropic",
            "mcp_servers": [
                {
                    "name": "Jira",
                    "type": "http",
                    "url": "https://mcp.atlassian.com/v1/mcp",
                    "headers": {"Authorization": "Bearer test-token"},
                }
            ],
        },
    )

    assert config.mcp_servers == [
        {
            "name": "Jira",
            "type": "http",
            "url": "https://mcp.atlassian.com/v1/mcp",
            "headers": {"Authorization": "Bearer test-token"},
        }
    ]


@pytest.mark.parametrize(
    ("ceiling", "cases"),
    [
        pytest.param(
            None,
            [(None, 7200), (900, 1800), (2000, 2000), (100_000, 10800)],
            id="default",
        ),
        pytest.param(
            21600, [(None, 7200), (15000, 15000), (100_000, 21600)], id="raised"
        ),
        pytest.param(
            3600, [(None, 3600), (900, 1800), (2000, 2000)], id="below-default"
        ),
        pytest.param(900, [(None, 900), (60, 900), (2000, 900)], id="below-floor"),
    ],
)
def test_clamp_agent_timeout_seconds(
    monkeypatch: pytest.MonkeyPatch,
    ceiling: int | None,
    cases: list[tuple[int | None, int]],
) -> None:
    if ceiling is not None:
        monkeypatch.setattr(agent_types, "TRACECAT__AGENT_SANDBOX_TIMEOUT", ceiling)
    for requested, expected in cases:
        assert clamp_agent_timeout_seconds(requested) == expected
