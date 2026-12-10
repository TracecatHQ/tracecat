"""Built-in Claude agent backend, preserving the durable workflow contract."""

import copy
from typing import ClassVar

from temporalio.common import Priority
from tracecat_ee.agent.workflows.durable import DurableAgentWorkflow

from tracecat import config
from tracecat.agent.backends.base import AgentBackend
from tracecat.agent.backends.schemas import (
    AgentWorkflowArgs,
)
from tracecat.agent.backends.types import (
    SessionForkContext,
    SessionWorkflowContext,
    TurnResult,
)
from tracecat.agent.common.stream_types import HarnessType
from tracecat.agent.mcp.stdio_probe import probe_stdio_mcp_tools_in_sandbox
from tracecat.agent.mcp.stdio_probe_types import (
    MCP_STDIO_PROBE_TIMEOUT_CAP,
    StdioMCPProbeResult,
)
from tracecat.agent.mcp.stdio_runner import StdioMCPServer
from tracecat.agent.schemas import AgentOutput, RunAgentArgs
from tracecat.agent.types import clamp_agent_timeout_seconds
from tracecat.dsl.common import RETRY_POLICIES


class DefaultBackend(AgentBackend[AgentWorkflowArgs, AgentOutput]):
    """Dispatch and control the existing Claude durable workflow."""

    workflow = DurableAgentWorkflow  # ty: ignore[invalid-assignment]
    task_queue = config.TRACECAT__AGENT_QUEUE
    priority: ClassVar[Priority] = Priority(priority_key=1)
    retry_policy = RETRY_POLICIES["workflow:fail_fast"]
    name = "Open source"
    default_harness = "claude_code"
    supported_harnesses = frozenset({"claude_code"})
    history = None
    caller_owned_turns = True

    async def prepare_fork(self, context: SessionForkContext) -> None:
        """Copy the working snapshot; native history uses the parent session link."""
        context.fork.work_dir_snapshot = copy.deepcopy(context.parent.work_dir_snapshot)

    async def register_stdio_mcp_server(
        self, server: StdioMCPServer, env: dict[str, str] | None
    ) -> StdioMCPProbeResult:
        """Start the server once under nsjail and list its tools.

        Nothing is kept: the Claude runtime starts a turn's stdio servers
        itself, inside the turn's own sandbox.
        """
        return await probe_stdio_mcp_tools_in_sandbox(
            command=server.command,
            args=list(server.args),
            env=env,
            timeout=MCP_STDIO_PROBE_TIMEOUT_CAP,
        )

    def parse_turn_result(self, result: object) -> TurnResult:
        """Read the output; a failed turn raises in the workflow instead.

        A cancelled turn returns normally with no output, and a completed turn
        can too. Either way there is nothing to deliver, so a missing output is
        reported as an error rather than an empty success.
        """
        output = AgentOutput.model_validate(result).output
        if output is None:
            return TurnResult(output=None, error="Agent turn ended without output")
        return TurnResult(output=output)

    async def build_workflow_args(
        self, context: SessionWorkflowContext
    ) -> AgentWorkflowArgs:
        args = RunAgentArgs(
            user_prompt=context.prompt,
            session_id=context.session_id,
            active_stream_id=context.stream_id,
            curr_run_id=context.run_id,
            origin=context.origin,
            author_id=context.author_id,
            from_session_id=context.from_session_id,
            config=context.config,
            # Chat turns always get the agent default, never the ceiling.
            timeout_seconds=clamp_agent_timeout_seconds(None),
        )
        return AgentWorkflowArgs(
            role=context.role,
            environment=context.environment,
            harness_type=HarnessType(context.harness_type or self.default_harness),
            agent_args=args,
            title=context.title,
            entity_type=context.entity_type,
            entity_id=context.entity_id,
            tools=list(context.tools) if context.tools is not None else None,
            agent_preset_id=context.agent_preset_id,
            agent_preset_version_id=context.agent_preset_version_id,
            prompt_run_id=context.prompt_run_id,
            trigger_chain=list(context.trigger_chain),
        )
