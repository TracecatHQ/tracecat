"""Launcher for the managed LiteLLM service.

Runs LiteLLM under Gunicorn with ``preload_app=True`` and ``gc.freeze()`` so
the master imports LiteLLM and the Tracecat gateway hooks once and forked
``UvicornWorker`` processes share those pages copy-on-write, while preserving
the config path shape that LiteLLM expects for custom auth and callback module
resolution.

Shutdown contract: Gunicorn runs the preloaded app with ``UvicornWorker``
processes. On SIGTERM the master closes its listener sockets, forwards SIGTERM
to every worker, and waits up to ``TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS``
(default 1840 s, matching the Helm chart's default
``terminationGracePeriodSeconds``) before sending SIGKILL. Each worker stops
accepting new requests and drains in-flight streams until they finish or
Gunicorn's ``graceful_timeout`` (or pod grace, whichever is shorter) cuts them
off. LiteLLM's ``GRACEFUL_SHUTDOWN_TIMEOUT`` env var (``D``; LiteLLM default
30 s, set by the deployment) does not cut requests here;
``tracecat.agent.gateway_drain`` (installed via
``LITELLM_WORKER_STARTUP_HOOKS`` in every worker's ASGI lifespan) logs each
worker's drain and marks requests still open after ``D``.
"""

from __future__ import annotations

import asyncio
import gc
import json
import math
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import urlparse

from gunicorn.app.base import BaseApplication
from uvicorn.workers import UvicornWorker

DEFAULT_PORT = 4000
DEFAULT_NUM_WORKERS = 2
# Matches Helm chart tracecat.litellm.terminationGracePeriodSeconds default:
# preStopSleepSeconds (10) + drainTimeoutSeconds (1800) + cleanup margin (30).
DEFAULT_GRACEFUL_TIMEOUT_SECONDS = 1840
_GRACEFUL_SHUTDOWN_MARGIN_SECONDS = 40
DEFAULT_WORKER_TIMEOUT_SECONDS = 120
DEFAULT_KEEPALIVE_SECONDS = 5
WORKER_CLASS = "tracecat.agent.litellm.GatewayUvicornWorker"
DRAIN_STARTUP_HOOK = "tracecat.agent.gateway_drain:install_drain_logging"


class GatewayUvicornWorker(UvicornWorker):
    """UvicornWorker preserving LiteLLM CLI's disabled ``Server`` header."""

    CONFIG_KWARGS = {**UvicornWorker.CONFIG_KWARGS, "server_header": False}


_APP_PATHS = (
    "/app",
    "/app/packages/tracecat-registry",
    "/app/packages/tracecat-ee",
)


class GunicornOptions(TypedDict):
    """Typed Gunicorn configuration passed to ``LiteLLMGunicornApplication``."""

    bind: str
    workers: int
    worker_class: str
    preload_app: bool
    graceful_timeout: int
    timeout: int
    keepalive: int
    accesslog: str
    errorlog: str
    on_starting: Callable[[Any], None]
    post_fork: Callable[[Any, Any], None]


def prepare_runtime_config() -> Path:
    """Create the runtime config path LiteLLM resolves hooks against."""
    source_config = Path(__file__).with_name("litellm_config.yaml")
    if not source_config.exists():
        raise FileNotFoundError(f"LiteLLM config not found: {source_config}")

    runtime_config = Path("/app/litellm_config.yaml")
    temp_symlink = runtime_config.with_suffix(f".yaml.{os.getpid()}.tmp")
    try:
        temp_symlink.symlink_to(source_config)
        temp_symlink.replace(runtime_config)
    except FileExistsError:
        # Stale temp symlink from a previous run — remove and retry.
        temp_symlink.unlink(missing_ok=True)
        temp_symlink.symlink_to(source_config)
        temp_symlink.replace(runtime_config)
    finally:
        temp_symlink.unlink(missing_ok=True)

    return runtime_config


def build_exec_env() -> dict[str, str]:
    """Build the environment for the managed LiteLLM process."""
    env = os.environ.copy()
    pythonpath = env.get("PYTHONPATH", "")
    app_paths = ":".join(_APP_PATHS)
    env["PYTHONPATH"] = f"{app_paths}:{pythonpath}" if pythonpath else app_paths
    return env


def get_bind_host() -> str:
    """Return the bind host for the managed LiteLLM process."""
    if base_url := os.environ.get("TRACECAT__LITELLM_BASE_URL"):
        parsed = urlparse(base_url)
        if parsed.hostname in {"0.0.0.0", "127.0.0.1", "localhost"}:
            return parsed.hostname
    return "0.0.0.0"


def _parse_positive_int_env(name: str, default: int) -> int:
    """Parse a positive integer environment variable, treating blank as unset."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = int(raw)
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer; got {raw!r}")
    return value


def get_port() -> int:
    """Return the bind port for the managed LiteLLM process."""
    return _parse_positive_int_env("TRACECAT__LITELLM_PORT", DEFAULT_PORT)


def get_num_workers() -> int:
    """Return the Gunicorn worker count for the managed LiteLLM process."""
    return _parse_positive_int_env("TRACECAT__LITELLM_NUM_WORKERS", DEFAULT_NUM_WORKERS)


def get_graceful_timeout_seconds() -> int:
    """Return Gunicorn's graceful shutdown timeout in seconds.

    Honors ``TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS`` when explicitly set.
    Otherwise keeps at least ``DEFAULT_GRACEFUL_TIMEOUT_SECONDS`` (1840 s) and
    scales up to ``ceil(GRACEFUL_SHUTDOWN_TIMEOUT) + 40`` if a deployment
    configures a longer LiteLLM drain budget.
    """
    explicit = os.environ.get("TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS")
    if explicit is not None and explicit.strip():
        return _parse_positive_int_env(
            "TRACECAT__LITELLM_GRACEFUL_TIMEOUT_SECONDS",
            DEFAULT_GRACEFUL_TIMEOUT_SECONDS,
        )

    raw_drain = os.environ.get("GRACEFUL_SHUTDOWN_TIMEOUT")
    if raw_drain is not None and raw_drain.strip():
        try:
            drain_seconds = float(raw_drain)
        except ValueError:
            drain_seconds = 0.0
        if math.isfinite(drain_seconds) and drain_seconds > 0:
            return max(
                DEFAULT_GRACEFUL_TIMEOUT_SECONDS,
                math.ceil(drain_seconds) + _GRACEFUL_SHUTDOWN_MARGIN_SECONDS,
            )

    return DEFAULT_GRACEFUL_TIMEOUT_SECONDS


def build_worker_config(config_path: Path) -> str:
    """Serialize LiteLLM's ``WORKER_CONFIG`` JSON payload for worker lifespan init.

    Matches the ``save_worker_config()`` payload produced by
    ``litellm --config <config_path>`` with CLI defaults.
    """
    return json.dumps(
        {
            "model": None,
            "alias": None,
            "api_base": None,
            "api_version": None,
            "debug": False,
            "detailed_debug": False,
            "temperature": None,
            "max_tokens": None,
            "request_timeout": None,
            "max_budget": None,
            "telemetry": False,
            "drop_params": False,
            "add_function_to_prompt": False,
            "headers": None,
            "save": False,
            "config": str(config_path),
            "use_queue": False,
        }
    )


def _merge_startup_hook(existing: str, hook: str) -> str:
    """Append ``hook`` to a comma-separated hook list without duplicating it."""
    hooks = [entry.strip() for entry in existing.split(",") if entry.strip()]
    if hook not in hooks:
        hooks.append(hook)
    return ",".join(hooks)


def configure_process_environment(config_path: Path) -> None:
    """Apply runtime ``PYTHONPATH``, ``WORKER_CONFIG``, and worker startup hooks."""
    exec_env = build_exec_env()
    os.environ["PYTHONPATH"] = exec_env["PYTHONPATH"]
    for app_path in reversed(_APP_PATHS):
        if os.path.isdir(app_path) and app_path not in sys.path:
            sys.path.insert(0, app_path)

    os.environ["WORKER_CONFIG"] = build_worker_config(config_path)
    os.environ["LITELLM_WORKER_STARTUP_HOOKS"] = _merge_startup_hook(
        os.environ.get("LITELLM_WORKER_STARTUP_HOOKS", ""),
        DRAIN_STARTUP_HOOK,
    )


def _assert_no_prefork_db_engines() -> None:
    """Fail closed if any async DB engine was initialized before ``fork()``."""
    from tracecat.db import engine as db_engine

    if any(
        eng is not None
        for eng in (
            db_engine._async_engine,
            db_engine._async_auth_engine,
            db_engine._async_cancel_engine,
        )
    ):
        raise RuntimeError(
            "Async database engine must not be initialized in the Gunicorn master before fork()"
        )


def scrub_prefork_state() -> None:
    """Drop pre-fork HTTP clients, SSL contexts, and caches before ``fork()``.

    Importing ``litellm`` and ``litellm.proxy.proxy_server`` eagerly constructs
    several module-level ``HTTPHandler`` / ``AsyncHTTPHandler`` instances and
    caches an ``ssl.SSLContext`` before ``install_outbound_http_policy()`` runs
    and before Gunicorn forks workers. Scrubbing them here ensures zero live
    HTTP clients or cached SSL contexts cross ``fork()``; ``post_fork``
    recreates fresh worker-local handlers under the guarded outbound transport.
    """
    # Lazy: keeps LiteLLM (~335 MiB) out of launcher module import until preload.
    import litellm
    from litellm.llms.custom_httpx import http_handler
    from litellm.proxy import proxy_server

    from tracecat.agent import gateway
    from tracecat.outbound import _cached_default_ssl_context

    _assert_no_prefork_db_engines()

    license_check = proxy_server._license_check
    if license_check.http_handler is not None:
        license_check.http_handler.client.close()
        license_check.http_handler = None  # ty: ignore[invalid-assignment]

    proxy_server.jwt_handler.http_handler = None  # ty: ignore[invalid-assignment]
    litellm.vertex_fine_tuning_apis_instance.async_handler = None
    litellm.vertex_ai_files_instance.async_httpx_client = None  # ty: ignore[invalid-assignment]
    litellm.bedrock_files_instance.async_httpx_client = None  # ty: ignore[invalid-assignment]
    proxy_server.proxy_logging_obj.slack_alerting_instance.async_http_handler = None  # ty: ignore[invalid-assignment]

    litellm.in_memory_llm_clients_cache.flush_cache()
    http_handler._ssl_context_cache.clear()
    http_handler._shared_realtime_ssl_context = None
    _cached_default_ssl_context.cache_clear()

    if (sync_client := litellm.__dict__.pop("module_level_client", None)) is not None:
        sync_client.client.close()
    litellm.__dict__.pop("module_level_aclient", None)

    gateway.callback_handler._outbound_http_handler = None


def rehydrate_worker_state() -> None:
    """Initialize fresh worker-local HTTP handlers and clear inherited caches."""
    # Lazy: runs only inside forked Gunicorn workers after preload.
    import litellm
    from litellm.constants import NON_LLM_CONNECTION_TIMEOUT
    from litellm.llms.custom_httpx import http_handler
    from litellm.llms.custom_httpx.http_handler import (
        HTTPHandler,
        get_async_httpx_client,
    )
    from litellm.llms.custom_httpx.httpx_handler import (
        HTTPHandler as HttpxHTTPHandler,
    )
    from litellm.proxy import proxy_server
    from litellm.types.llms.custom_http import httpxSpecialProvider

    from tracecat.agent import gateway
    from tracecat.outbound import _cached_default_ssl_context

    _assert_no_prefork_db_engines()

    gateway.callback_handler._outbound_http_handler = None

    litellm.__dict__.pop("module_level_client", None)
    litellm.__dict__.pop("module_level_aclient", None)
    litellm.in_memory_llm_clients_cache.flush_cache()
    http_handler._ssl_context_cache.clear()
    http_handler._shared_realtime_ssl_context = None
    _cached_default_ssl_context.cache_clear()

    proxy_server._license_check.http_handler = HTTPHandler(
        timeout=NON_LLM_CONNECTION_TIMEOUT
    )
    proxy_server.jwt_handler.http_handler = HttpxHTTPHandler()
    litellm.vertex_fine_tuning_apis_instance.async_handler = get_async_httpx_client(
        llm_provider=litellm.LlmProviders.VERTEX_AI,
        params={"timeout": 600.0},
    )
    litellm.vertex_ai_files_instance.async_httpx_client = get_async_httpx_client(
        llm_provider=litellm.LlmProviders.VERTEX_AI,
    )
    litellm.bedrock_files_instance.async_httpx_client = get_async_httpx_client(
        llm_provider=litellm.LlmProviders.BEDROCK,
    )
    slack = proxy_server.proxy_logging_obj.slack_alerting_instance
    slack.async_http_handler = get_async_httpx_client(
        llm_provider=httpxSpecialProvider.LoggingCallback,
    )
    slack.flush_lock = asyncio.Lock()
    slack.digest_lock = asyncio.Lock()


def preload_gateway_app() -> Any:
    """Import LiteLLM's ASGI app and Tracecat gateway hooks once in the master.

    Preloading ``tracecat.agent.gateway`` alongside ``litellm.proxy.proxy_server``
    shares its ~83 MiB dependency graph (``boto3``, ``sqlalchemy``,
    ``tracecat.*``) copy-on-write across workers and applies compatibility and
    outbound HTTP policy patches before scrubbing pre-fork clients.
    """
    # Lazy: imports LiteLLM + gateway graph only during master preload.
    from litellm.proxy import proxy_server

    import tracecat.agent.gateway  # noqa: F401  # preload hooks & shared imports

    scrub_prefork_state()
    return proxy_server.app


def on_starting(server: Any) -> None:
    """Freeze preloaded objects in the master before Gunicorn forks workers."""
    del server
    gc.collect()
    gc.freeze()


def post_fork(server: Any, worker: Any) -> None:
    """Rehydrate worker-local HTTP clients and locks after ``os.fork()``."""
    del server, worker
    rehydrate_worker_state()


def build_gunicorn_options(
    *,
    host: str | None = None,
    port: int | None = None,
    workers: int | None = None,
    graceful_timeout: int | None = None,
) -> GunicornOptions:
    """Build the Gunicorn configuration for the managed LiteLLM gateway."""
    resolved_host = host if host is not None else get_bind_host()
    resolved_port = port if port is not None else get_port()
    resolved_workers = workers if workers is not None else get_num_workers()
    resolved_graceful_timeout = (
        graceful_timeout
        if graceful_timeout is not None
        else get_graceful_timeout_seconds()
    )
    return {
        "bind": f"{resolved_host}:{resolved_port}",
        "workers": resolved_workers,
        "worker_class": WORKER_CLASS,
        "preload_app": True,
        "graceful_timeout": resolved_graceful_timeout,
        "timeout": DEFAULT_WORKER_TIMEOUT_SECONDS,
        "keepalive": DEFAULT_KEEPALIVE_SECONDS,
        "accesslog": "-",
        "errorlog": "-",
        "on_starting": on_starting,
        "post_fork": post_fork,
    }


class LiteLLMGunicornApplication(BaseApplication):
    """Gunicorn application wrapper that preloads the managed LiteLLM proxy."""

    def __init__(
        self,
        options: Mapping[str, Any],
        app_loader: Callable[[], Any] = preload_gateway_app,
    ) -> None:
        self._options = dict(options)
        self._app_loader = app_loader
        super().__init__()

    def load_config(self) -> None:
        """Apply validated Gunicorn settings to ``self.cfg``."""
        assert self.cfg is not None
        unknown_keys = [key for key in self._options if key not in self.cfg.settings]
        if unknown_keys:
            raise ValueError(f"Unknown Gunicorn option(s): {', '.join(unknown_keys)}")
        for key, value in self._options.items():
            if value is not None:
                self.cfg.set(key.lower(), value)

    def load(self) -> Any:
        """Load the preloaded ASGI application in the Gunicorn master."""
        return self._app_loader()


def main() -> None:
    """Launch LiteLLM under Gunicorn with copy-on-write preload."""
    runtime_config = prepare_runtime_config()
    configure_process_environment(runtime_config)
    options = build_gunicorn_options()
    LiteLLMGunicornApplication(options=options).run()


if __name__ == "__main__":
    main()
