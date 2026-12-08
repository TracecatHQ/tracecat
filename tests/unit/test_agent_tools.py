"""Unit tests for agent tools module."""

import pytest

from tracecat.agent.tools import build_agent_tools


class TestBuildAgentTools:
    """Tests for shared agent tool filtering."""

    @pytest.mark.anyio
    async def test_excludes_agent_actions_before_registry_lookup(self) -> None:
        """Excluded actions are unavailable to every agent harness."""
        result = await build_agent_tools(actions=["core.script.run_python"])

        assert result.tools == []
        assert result.collected_secrets == set()
