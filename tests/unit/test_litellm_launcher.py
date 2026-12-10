"""Unit and subprocess fork-safety tests for the Gunicorn LiteLLM launcher."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tracecat.agent import litellm as litellm_launcher


def test_build_gunicorn_options_uses_safe_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default options enable CoW preload and match chart termination grace."""
    for env_var in (
        "TRACECAT__LITELLM_BASE_URL",
        "TRACECAT__LITELLM_PORT",
        "TRACECAT__LITELLM_NUM_WORKERS",
        "TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS",
        "GRACEFUL_SHUTDOWN_TIMEOUT",
    ):
        monkeypatch.delenv(env_var, raising=False)

    options = litellm_launcher.build_gunicorn_options()

    assert options["bind"] == "0.0.0.0:4000"
    assert options["workers"] == 2
    assert options["worker_class"] == "tracecat.agent.litellm.GatewayUvicornWorker"
    assert litellm_launcher.GatewayUvicornWorker.CONFIG_KWARGS["server_header"] is False
    assert options["preload_app"] is True
    assert options["graceful_timeout"] == 1840
    assert options["on_starting"] is litellm_launcher.on_starting
    assert options["post_fork"] is litellm_launcher.post_fork


def test_graceful_timeout_scales_with_longer_drain_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Longer GRACEFUL_SHUTDOWN_TIMEOUT raises the default grace; explicit override wins."""
    monkeypatch.delenv("TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_TIMEOUT", "3600")
    assert litellm_launcher.get_graceful_timeout_seconds() == 3640

    # Shorter drain budgets keep the 1840s chart floor.
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_TIMEOUT", "30")
    assert litellm_launcher.get_graceful_timeout_seconds() == 1840

    # Explicit TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS takes precedence.
    monkeypatch.setenv("TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS", "600")
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_TIMEOUT", "3600")
    assert litellm_launcher.get_graceful_timeout_seconds() == 600


def test_scrub_prefork_state_fails_closed_if_db_engine_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preload refuses to fork if an async DB engine was materialized in master."""
    from tracecat.db import engine as db_engine

    monkeypatch.setattr(db_engine, "_async_engine", object())
    with pytest.raises(
        RuntimeError, match="Async database engine must not be initialized"
    ):
        litellm_launcher.scrub_prefork_state()


def test_env_overrides_and_blank_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blank env vars fall back to defaults; explicit overrides are honored."""
    monkeypatch.delenv("GRACEFUL_SHUTDOWN_TIMEOUT", raising=False)
    monkeypatch.setenv("TRACECAT__LITELLM_PORT", "")
    monkeypatch.setenv("TRACECAT__LITELLM_NUM_WORKERS", "   ")
    monkeypatch.setenv("TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS", "")

    assert litellm_launcher.get_port() == litellm_launcher.DEFAULT_PORT
    assert litellm_launcher.get_num_workers() == litellm_launcher.DEFAULT_NUM_WORKERS
    assert (
        litellm_launcher.get_graceful_timeout_seconds()
        == litellm_launcher.DEFAULT_GRACEFUL_TIMEOUT_SECONDS
    )

    monkeypatch.setenv("TRACECAT__LITELLM_BASE_URL", "http://127.0.0.1:4123")
    monkeypatch.setenv("TRACECAT__LITELLM_PORT", "4123")
    monkeypatch.setenv("TRACECAT__LITELLM_NUM_WORKERS", "8")
    monkeypatch.setenv("TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS", "600")

    options = litellm_launcher.build_gunicorn_options()
    assert options["bind"] == "127.0.0.1:4123"
    assert options["workers"] == 8
    assert options["graceful_timeout"] == 600


@pytest.mark.parametrize(
    ("env_var", "bad_value"),
    [
        ("TRACECAT__LITELLM_PORT", "0"),
        ("TRACECAT__LITELLM_NUM_WORKERS", "-1"),
        ("TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS", "0"),
    ],
)
def test_non_positive_numeric_env_vars_raise(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    bad_value: str,
) -> None:
    """Zero or negative worker/port/timeout config fails fast instead of hanging."""
    monkeypatch.setenv(env_var, bad_value)
    with pytest.raises(ValueError, match=env_var):
        litellm_launcher.build_gunicorn_options()


def test_build_exec_env_preserves_pythonpath(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_exec_env prepends the app paths ahead of any existing PYTHONPATH."""
    monkeypatch.setenv("PYTHONPATH", "/custom/lib")
    env = litellm_launcher.build_exec_env()
    assert env["PYTHONPATH"] == (
        "/app:/app/packages/tracecat-registry:/app/packages/tracecat-ee:/custom/lib"
    )


def test_configure_process_environment_sets_worker_config_and_drain_hook(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """configure_process_environment populates WORKER_CONFIG and merges drain hook."""
    config_path = tmp_path / "litellm_config.yaml"
    config_path.write_text("model_list: []\n")
    monkeypatch.setenv("LITELLM_WORKER_STARTUP_HOOKS", "custom.mod:init_hook")

    litellm_launcher.configure_process_environment(config_path)
    # Calling twice must not duplicate the drain hook.
    litellm_launcher.configure_process_environment(config_path)

    worker_config = json.loads(os.environ["WORKER_CONFIG"])
    assert worker_config["config"] == str(config_path)
    assert worker_config["add_function_to_prompt"] is False
    assert worker_config["telemetry"] is False

    hooks = os.environ["LITELLM_WORKER_STARTUP_HOOKS"].split(",")
    assert hooks == [
        "custom.mod:init_hook",
        litellm_launcher.DRAIN_STARTUP_HOOK,
    ]


def test_gunicorn_application_loads_config_and_rejects_unknown_keys() -> None:
    """LiteLLMGunicornApplication wires Gunicorn cfg settings and rejects typos."""
    sentinel_app = object()
    options = litellm_launcher.build_gunicorn_options(
        host="127.0.0.1",
        port=4567,
        workers=4,
        graceful_timeout=900,
    )
    app = litellm_launcher.LiteLLMGunicornApplication(
        options=options,
        app_loader=lambda: sentinel_app,
    )

    assert app.cfg is not None
    assert app.cfg.bind == ["127.0.0.1:4567"]
    assert app.cfg.workers == 4
    assert app.cfg.worker_class_str == "tracecat.agent.litellm.GatewayUvicornWorker"
    assert app.cfg.worker_class is litellm_launcher.GatewayUvicornWorker
    assert app.cfg.preload_app is True
    assert app.cfg.graceful_timeout == 900
    assert app.cfg.on_starting is litellm_launcher.on_starting
    assert app.cfg.post_fork is litellm_launcher.post_fork
    assert app.wsgi() is sentinel_app

    bad_options: dict[str, Any] = {**options, "preload": True}
    with pytest.raises(SystemExit):
        litellm_launcher.LiteLLMGunicornApplication(
            options=bad_options,
            app_loader=lambda: sentinel_app,
        )


def test_preload_fork_safety_in_fresh_subprocess() -> None:
    """Master preload leaves only MainThread, zero pre-fork HTTP clients, and no Linux sockets.

    Also verifies that ``post_fork`` rehydrates worker-local HTTP handlers using
    Tracecat's guarded ``OutboundHTTPTransport``.
    """
    config_path = (
        Path(__file__).resolve().parents[2]
        / "tracecat"
        / "agent"
        / "litellm_config.yaml"
    )
    script = f"""
import asyncio
import gc
import json
import os
import sys
import threading
from pathlib import Path

from tracecat.agent.litellm import (
    LiteLLMGunicornApplication,
    build_gunicorn_options,
    configure_process_environment,
)

configure_process_environment(Path({str(config_path)!r}))
app = LiteLLMGunicornApplication(
    options=build_gunicorn_options(
        host="127.0.0.1",
        port=4000,
        workers=2,
        graceful_timeout=1840,
    )
)

# Run Gunicorn's preload hook and audit before gc.freeze() hides objects from gc.get_objects().
loaded_app = app.wsgi()
assert app.cfg is not None

import httpx
import litellm
from litellm.llms.custom_httpx import http_handler
from litellm.proxy import proxy_server
from tracecat.agent import gateway
from tracecat.db import engine as db_engine
from tracecat.outbound import OutboundHTTPTransport

assert loaded_app is proxy_server.app

gc.collect()
live_httpx_clients = [
    type(o).__name__
    for o in gc.get_objects()
    if isinstance(o, (httpx.Client, httpx.AsyncClient))
]
assert live_httpx_clients == [], f"Pre-fork httpx clients leaked: {{live_httpx_clients}}"
assert len(litellm.in_memory_llm_clients_cache.cache_dict) == 0
assert len(http_handler._ssl_context_cache) == 0
assert http_handler._shared_realtime_ssl_context is None
assert "module_level_client" not in litellm.__dict__
assert "module_level_aclient" not in litellm.__dict__
assert db_engine._async_engine is None
assert db_engine._async_auth_engine is None
assert db_engine._async_cancel_engine is None
assert gateway.callback_handler._outbound_http_handler is None

# Now run Gunicorn's on_starting hook (gc.collect + gc.freeze) and verify threads, freeze, and fds.
app.cfg.on_starting(None)

threads = [t.name for t in threading.enumerate()]
assert threads == ["MainThread"], f"Unexpected pre-fork threads: {{threads}}"

try:
    asyncio.get_running_loop()
except RuntimeError:
    running_loop = False
else:
    running_loop = True
assert not running_loop, "Event loop must not be running in master before fork"
assert gc.get_freeze_count() > 0

socket_fds = []
if sys.platform.startswith("linux") and os.path.isdir("/proc/self/fd"):
    for entry in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{{entry}}")
        except OSError:
            continue
        if target.startswith("socket:"):
            socket_fds.append((entry, target))
    assert socket_fds == [], f"Open sockets after preload: {{socket_fds}}"

# Simulate worker post_fork and verify worker-local handlers are rehydrated with guarded transport.
app.cfg.post_fork(None, None)
assert proxy_server._license_check.http_handler is not None
assert proxy_server.jwt_handler.http_handler is not None
for handler in (
    litellm.vertex_fine_tuning_apis_instance.async_handler,
    litellm.vertex_ai_files_instance.async_httpx_client,
    litellm.bedrock_files_instance.async_httpx_client,
    proxy_server.proxy_logging_obj.slack_alerting_instance.async_http_handler,
):
    assert handler is not None
    assert isinstance(handler.client._transport, OutboundHTTPTransport), (
        f"Expected OutboundHTTPTransport, got {{type(handler.client._transport)}}"
    )

print(json.dumps({{
    "threads": threads,
    "freeze_count": gc.get_freeze_count(),
    "platform": sys.platform,
    "socket_fds": socket_fds,
}}))
"""
    env = os.environ.copy()
    # Keep unit test offline and deterministic (no GitHub fetch of model cost map).
    env["LITELLM_LOCAL_MODEL_COST_MAP"] = "true"
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, (
        f"Subprocess fork-safety check failed (rc={result.returncode}):\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["threads"] == ["MainThread"]
    assert payload["freeze_count"] > 0
