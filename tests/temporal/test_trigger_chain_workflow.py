"""The trigger chain reaches a run's actions and its child runs, and histories
recorded before the chain existed still replay."""

from __future__ import annotations

import pathlib
import uuid
from collections.abc import AsyncGenerator

import pytest
from temporalio.client import WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer

from tests.temporal import trigger_chain_harness as harness
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.interceptor import RuntimeErrorAttributionInterceptor
from tracecat.dsl.worker import new_sandbox_runner
from tracecat.dsl.workflow import DSLWorkflow
from tracecat.workflow.executions.enums import TemporalSearchAttr

pytestmark = [pytest.mark.temporal, pytest.mark.integration]

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "trigger_chain"


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    async with await WorkflowEnvironment.start_local(
        data_converter=get_data_converter(compression_enabled=False),
        search_attributes=[TemporalSearchAttr.ERROR_OWNER.key],
        dev_server_log_level="error",
    ) as environment:
        yield environment


def _chains() -> dict[str, list[str]]:
    return {ref: context["trigger_chain"] for ref, context in harness.SEEN}


async def _replay(env: WorkflowEnvironment, *histories: WorkflowHistory) -> None:
    replayer = Replayer(
        workflows=[DSLWorkflow],
        workflow_runner=new_sandbox_runner(),
        data_converter=env.client.data_converter,
        interceptors=[RuntimeErrorAttributionInterceptor()],
    )
    for history in histories:
        result = await replayer.replay_workflow(history, raise_on_replay_failure=False)
        assert result.replay_failure is None, history.workflow_id


@pytest.mark.anyio
async def test_chain_reaches_the_actions_of_a_run_and_its_child_run(
    env: WorkflowEnvironment,
) -> None:
    harness.SEEN.clear()
    chain = [uuid.uuid4(), uuid.uuid4()]

    parent, child = await harness.run_parent(
        env.client, harness.parent_run_args(trigger_chain=chain)
    )

    expected = [str(trigger_id) for trigger_id in chain]
    # The action's run context is what its executor token is minted from.
    assert _chains() == {"parent_action": expected, "child_action": expected}
    # The new histories replay too.
    await _replay(env, await parent.fetch_history(), await child.fetch_history())


@pytest.mark.anyio
async def test_a_run_no_trigger_started_has_an_empty_chain(
    env: WorkflowEnvironment,
) -> None:
    harness.SEEN.clear()

    await harness.run_parent(env.client, harness.parent_run_args())

    assert _chains() == {"parent_action": [], "child_action": []}


@pytest.mark.anyio
async def test_histories_recorded_before_the_chain_still_replay(
    env: WorkflowEnvironment,
) -> None:
    """Runs in flight when this ships: a parent and its child, recorded on base."""
    parent_id, child_id = (FIXTURES / "ids.txt").read_text().split()
    await _replay(
        env,
        WorkflowHistory.from_json(parent_id, (FIXTURES / "parent.json").read_text()),
        WorkflowHistory.from_json(child_id, (FIXTURES / "child.json").read_text()),
    )
