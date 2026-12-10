"""Every Tracecat process uses LiteLLM's bundled model map."""

import os
import subprocess
import sys

import pytest
from litellm.litellm_core_utils.get_model_cost_map import (
    get_model_cost_map_source_info,
)

from tracecat.agent.litellm import build_exec_env


def test_this_process_uses_the_bundled_model_map() -> None:
    source = get_model_cost_map_source_info()
    assert (source["source"], source["is_env_forced"]) == ("local", True)


def test_tracecat_import_overrides_a_deployment_that_asks_for_the_remote_map() -> None:
    script = (
        "import tracecat, litellm\n"
        "from litellm.litellm_core_utils.get_model_cost_map import "
        "get_model_cost_map_source_info\n"
        "print(get_model_cost_map_source_info()['source'])"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "LITELLM_LOCAL_MODEL_COST_MAP": "false"},
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    assert result.stdout.strip().splitlines()[-1] == "local"


def test_managed_gateway_process_uses_the_bundled_model_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "false")

    assert build_exec_env()["LITELLM_LOCAL_MODEL_COST_MAP"] == "true"
