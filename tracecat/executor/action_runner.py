"""Action runner for subprocess-based execution (untrusted mode).

This module provides the ActionRunner class that executes registry actions
in isolated subprocesses with registry artifact caching.

All execution is untrusted - DB credentials are never passed to subprocesses.
Secrets and variables are pre-resolved on the host.

Key features:
- Registry artifacts: Materializes pre-built registry environments from S3
- Caching: Reuses materialized environments by cache key for fast subsequent runs
- Subprocess execution: Runs actions via minimal_runner.py
- nsjail sandboxing: Optional OS-level isolation with resource limits
- Timeout handling: Kills subprocess on timeouts
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import math
import os
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import orjson
from pydantic_core import to_json
from tracecat_ee.tunnels.routing import (
    TunnelRouteError,
    effective_tunnel,
    tunnel_proxy_env,
)

from tracecat import config
from tracecat.concurrency import (
    get_blocking_io_executor,
    run_blocking_rejoin_on_cancel,
)
from tracecat.contexts import ctx_secret_masks
from tracecat.executor.action_gateway.config import (
    ACTION_GATEWAY_SANDBOX_SOCKET,
    action_gateway_socket_path,
)
from tracecat.executor.action_gateway.error_tracker import (
    confirm_platform_gateway_unavailable,
)
from tracecat.executor.platform_errors import ActionGatewayUnavailableError
from tracecat.executor.registry_artifacts import RegistryArtifactCache
from tracecat.executor.schemas import (
    ExecutorActionErrorInfo,
    ResolvedContext,
)
from tracecat.executor.secret_preprocessors import (
    SecretEnvProjection,
    project_secret_env,
)
from tracecat.logger import logger
from tracecat.observability.otel import platform_span, record_platform_span
from tracecat.outbound import TUNNEL_PROXY_ENV
from tracecat.registry.constants import DEFAULT_REGISTRY_ORIGIN
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
    TracecatRuntimeError,
)
from tracecat.sandbox.cgroup import sandbox_cgroup
from tracecat.sandbox.exceptions import (
    SandboxInfrastructureError,
    raise_for_sandbox_error_code,
    sandbox_resource_limit_message,
)
from tracecat.sandbox.executor import (
    ActionSandboxConfig,
    NsjailExecutor,
    workload_stderr_tail,
)
from tracecat.sandbox.networking import gateway_only_network_policy
from tracecat.sandbox.subprocess_loop import (
    run_on_subprocess_loop,
    spawn_rejoin_on_cancel,
)
from tracecat.sandbox.types import (
    ResourceLimits,
    SandboxErrorCode,
    SandboxNetworkPurpose,
    SandboxNetworkRequest,
)
from tracecat.sandbox.utils import (
    communicate_process_group,
    terminate_supervised_process,
)
from tracecat.secrets.common import (
    apply_masks_object,
)

if TYPE_CHECKING:
    from tracecat.auth.types import Role
    from tracecat.dsl.schemas import RunActionInput

type ExecutionResult = Any | ExecutorActionErrorInfo


def _get_tracecat_app_dir() -> Path:
    """Get the tracecat package directory for sandbox mounting.

    Returns the directory containing the tracecat package, which will be
    mounted read-only in the sandbox at /app.
    """
    # Check if explicitly configured
    if config.TRACECAT__EXECUTOR_TRACECAT_APP_DIR:
        return Path(config.TRACECAT__EXECUTOR_TRACECAT_APP_DIR)

    # Auto-detect from installed package location
    import tracecat

    tracecat_path = Path(tracecat.__file__).parent
    # Return parent (site-packages) so sandbox can import tracecat
    return tracecat_path.parent


def _get_site_packages_dir() -> Path | None:
    """Get the site-packages directory containing Python dependencies.

    Returns the site-packages directory where tracecat's dependencies
    (orjson, pydantic, sqlalchemy, etc.) are installed.
    """
    # Check if explicitly configured
    if config.TRACECAT__EXECUTOR_SITE_PACKAGES_DIR:
        return Path(config.TRACECAT__EXECUTOR_SITE_PACKAGES_DIR)

    # Auto-detect using sysconfig
    import sysconfig

    site_packages = sysconfig.get_path("purelib")
    if site_packages:
        return Path(site_packages)
    return None


# Keeps the whole message under the 2048-char cap that
# EventFailure.sanitize_error_text applies before the UI sees it.
_WORKLOAD_STDERR_MESSAGE_CHARS = 1900

# Signals indicating host termination/eviction of the outer direct subprocess
# rather than workload crashes such as SIGABRT or SIGSEGV.
_DIRECT_HOST_TERMINATION_RETURNCODES = frozenset(
    {-signal.SIGTERM, -signal.SIGKILL, -signal.SIGINT}
)


def _sandbox_failure_message(
    error_code: SandboxErrorCode | None,
    *,
    stderr: str = "",
    mask_values: Iterable[str] = (),
) -> str:
    """Return the message carried by the typed exception a sandbox code selects.

    Infrastructure and resource-limit failures never quote sandbox output.
    Other workload failures append the masked tail of the workload's stderr so
    the action author sees the traceback that ended the run.
    """
    match error_code:
        case SandboxErrorCode.INFRASTRUCTURE_FAILURE:
            return "Action sandbox infrastructure failed before producing a result"
        case SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED:
            return sandbox_resource_limit_message(
                memory_mb=config.TRACECAT__SANDBOX_DEFAULT_MEMORY_MB,
                memory_env_var="TRACECAT__SANDBOX_DEFAULT_MEMORY_MB",
            )
        case _:
            message = "Action sandbox workload stopped before producing a result"
            tail = workload_stderr_tail(stderr, limit=_WORKLOAD_STDERR_MESSAGE_CHARS)
            if not tail:
                return message
            masked_tail = apply_masks_object(tail, masks=mask_values)
            return f"{message}. Workload stderr (tail):\n{masked_tail}"


def _direct_subprocess_command(minimal_runner_path: Path) -> list[str]:
    """Build a contained direct-action command with privileges disabled."""
    runner_command = [sys.executable, str(minimal_runner_path)]
    setpriv = shutil.which("setpriv")
    if setpriv is None:
        raise RuntimeError("setpriv is required for direct action subprocess isolation")

    supervisor_path = Path(__file__).with_name("process_supervisor.py")
    return [
        setpriv,
        "--no-new-privs",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        sys.executable,
        # Keep registry-controlled PYTHONPATH out of the supervisor interpreter.
        # Isolated mode leaves the environment intact for the nested action.
        "-I",
        str(supervisor_path),
        *runner_command,
    ]


class ActionRunner:
    """Runs registry actions in subprocesses with registry artifact caching.

    This runner:
    1. Materializes registry artifact URIs to cached Python paths
    2. Builds subprocess or sandbox execution environments
    3. Executes the action in a subprocess with PYTHONPATH set
    4. Returns the result or error
    """

    def __init__(self, cache_dir: Path | None = None):
        self.cache_dir = cache_dir or Path(config.TRACECAT__EXECUTOR_REGISTRY_CACHE_DIR)
        self.registry_artifacts = RegistryArtifactCache(self.cache_dir)
        logger.info("ActionRunner initialized", cache_dir=str(self.cache_dir))

    async def execute_action(
        self,
        input: RunActionInput,
        role: Role,
        resolved_context: ResolvedContext,
        artifact_uris: list[str] | None = None,
        env_vars: dict[str, str] | None = None,
        timeout: float | None = None,
        use_sandbox: bool | None = None,
    ) -> ExecutionResult:
        """Execute an action in a subprocess (untrusted mode).

        All execution is in untrusted mode - DB credentials are never passed
        to subprocesses. Secrets and variables are pre-resolved on the host.

        Args:
            input: The RunActionInput containing task and context
            role: The Role for authorization
            artifact_uris: List of registry artifact S3 URIs (deterministic order)
            env_vars: Additional environment variables for the subprocess
            timeout: Execution timeout in seconds
            use_sandbox: Explicit subprocess mode; defaults to the configured backend.
            resolved_context: Pre-resolved context from service layer (optional,
                will be resolved here if not provided)

        Returns:
            The action result, or ExecutorActionErrorInfo on error
        """
        timeout = timeout or config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT

        # Both execution modes treat registry artifacts as shared import inputs.
        if use_sandbox is None:
            use_sandbox = config.TRACECAT__EXECUTOR_BACKEND.uses_nsjail

        # Materialize each registry artifact, collect paths in deterministic order.
        # The lease is held for the whole subprocess execution so cache eviction
        # cannot delete a directory the subprocess is still importing from.
        async with contextlib.AsyncExitStack() as lease_scope:
            with platform_span("tracecat.action.registry_lease"):
                registry_paths = await lease_scope.enter_async_context(
                    self.registry_artifacts.lease(artifact_uris)
                )
            logger.debug(
                "Using sandbox execution",
                use_sandbox=use_sandbox,
            )

            secret_projection = resolved_context.secret_projection
            if secret_projection is None:
                secret_projection = await project_secret_env(
                    secrets=resolved_context.secrets,
                    role=role,
                    run_context=input.run_context,
                )

            if use_sandbox:
                return await self._execute_sandboxed(
                    input=input,
                    role=role,
                    registry_paths=registry_paths,
                    secret_projection=secret_projection,
                    env_vars=env_vars,
                    timeout=timeout,
                    resolved_context=resolved_context,
                )
            return await self._execute_direct(
                input=input,
                role=role,
                registry_paths=registry_paths,
                secret_projection=secret_projection,
                env_vars=env_vars,
                timeout=timeout,
                resolved_context=resolved_context,
            )

    async def _execute_sandboxed(
        self,
        input: RunActionInput,
        role: Role,
        registry_paths: list[Path],
        secret_projection: SecretEnvProjection,
        resolved_context: ResolvedContext,
        env_vars: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> ExecutionResult:
        """Execute an action in an nsjail sandbox (untrusted mode).

        All sandbox execution is untrusted - DB credentials are never passed.
        Secrets and variables must be pre-resolved and passed via resolved_context.

        Args:
            input: The RunActionInput containing task and context
            role: The Role for authorization
            registry_paths: List of directories containing extracted registry tarballs
            resolved_context: Pre-resolved secrets, variables, and action impl
            env_vars: Additional environment variables for the subprocess
            timeout: Execution timeout in seconds
        """
        timeout = timeout or config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT

        # Track the job directory in a shared container so cleanup still runs if
        # cancellation arrives while preparation is executing in a worker thread.
        job_dir_ref: list[Path] = []
        minimal_runner_src = Path(__file__).with_name("minimal_runner.py")

        try:
            with platform_span("tracecat.action.sandbox.prepare"):
                # Build payload with resolved_context
                payload: dict[str, Any] = {
                    "input": input,
                    "role": role,
                    "resolved_context": resolved_context,
                    "secret_env": secret_projection.env,
                    "secret_mask_values": sorted(masks.values)
                    if (masks := ctx_secret_masks.get())
                    else [],
                    "timeout_seconds": timeout,
                }
                # The runner times the function call; the jail only backstops
                # startup and serialization around it.
                hard_timeout = (
                    timeout + config.TRACECAT__EXECUTOR_SUBPROCESS_STARTUP_GRACE
                )

                def _prepare_job_dir() -> Path:
                    created = Path(tempfile.mkdtemp(prefix="tracecat_action_"))
                    job_dir_ref.append(created)
                    input_json = to_json(payload)
                    (created / "input.json").write_bytes(input_json)
                    shutil.copy2(minimal_runner_src, created / "minimal_runner.py")
                    return created

                try:
                    job_dir = await run_blocking_rejoin_on_cancel(
                        _prepare_job_dir,
                        executor=get_blocking_io_executor(),
                    )
                except OSError as exc:
                    raise SandboxInfrastructureError(
                        "Failed to prepare action sandbox job directory"
                    ) from exc

                # Build environment variables for sandbox (untrusted mode only)
                # NOTE: DB credentials are intentionally NOT passed
                sandbox_env: dict[str, str] = {}
                if env_vars:
                    sandbox_env.update(env_vars)
                # Only the executor may route an action through a tunnel.
                sandbox_env.pop(TUNNEL_PROXY_ENV, None)

                # SDK context for any registry SDK operations
                sandbox_env["TRACECAT__API_URL"] = config.TRACECAT__API_URL
                sandbox_env["TRACECAT__WORKSPACE_ID"] = (
                    str(role.workspace_id) if role.workspace_id else ""
                )
                sandbox_env["TRACECAT__WORKFLOW_ID"] = str(input.run_context.wf_id)
                sandbox_env["TRACECAT__RUN_ID"] = str(input.run_context.wf_run_id)
                sandbox_env["TRACECAT__WF_EXEC_ID"] = str(input.run_context.wf_exec_id)
                sandbox_env["TRACECAT__ENVIRONMENT"] = input.run_context.environment
                action_gateway_socket = action_gateway_socket_path()
                sandbox_env["TRACECAT__ACTION_GATEWAY_SOCKET"] = str(
                    ACTION_GATEWAY_SANDBOX_SOCKET
                )

                # Preserve the signed execution provenance from the service boundary.
                sandbox_env["TRACECAT__EXECUTOR_TOKEN"] = (
                    resolved_context.executor_token
                )

                network: SandboxNetworkRequest | None
                if route := _tunnel_route(input, resolved_context):
                    proxy_url, gateway_ip, gateway_port = route
                    sandbox_env.update(tunnel_proxy_env(proxy_url))
                    network = SandboxNetworkRequest(
                        SandboxNetworkPurpose.ACTION,
                        policy=gateway_only_network_policy(gateway_ip, gateway_port),
                    )
                elif (
                    resolved_context.action_impl.origin == DEFAULT_REGISTRY_ORIGIN
                    and not resolved_context.action_impl.requires_network
                ):
                    # Performance hint that skips NSTUN setup. Not an egress boundary:
                    # the action gateway socket is still mounted, and the direct backend ignores it.
                    network = None
                else:
                    network = SandboxNetworkRequest(SandboxNetworkPurpose.ACTION)

                logger.debug(
                    "Using untrusted mode - no DB credentials passed to sandbox",
                    action=input.task.action,
                )

                # Configure sandbox
                sandbox_config = ActionSandboxConfig(
                    registry_paths=registry_paths,
                    tracecat_app_dir=_get_tracecat_app_dir(),
                    site_packages_dir=_get_site_packages_dir(),
                    env_vars=sandbox_env,
                    network=network,
                    action_gateway_socket=action_gateway_socket,
                    action_gateway_socket_mount_path=ACTION_GATEWAY_SANDBOX_SOCKET,
                    resources=ResourceLimits(
                        memory_mb=config.TRACECAT__SANDBOX_DEFAULT_MEMORY_MB,
                        address_space_mb=config.TRACECAT__SANDBOX_ADDRESS_SPACE_MB,
                        timeout_seconds=math.ceil(hard_timeout),
                    ),
                    timeout_seconds=hard_timeout,
                )

                logger.debug(
                    "Executing action in nsjail sandbox",
                    action=input.task.action,
                    job_dir=str(job_dir),
                    registry_paths_count=len(registry_paths),
                )

            # Execute in sandbox
            start_time = time.monotonic()
            try:
                cgroup_mount = sandbox_cgroup()
            except (RuntimeError, OSError) as exc:
                raise SandboxInfrastructureError(
                    "Sandbox cgroup v2 delegation is unavailable"
                ) from exc
            executor = NsjailExecutor(cgroup_mount=cgroup_mount)
            result = await executor.execute_action(job_dir, sandbox_config)
            elapsed_ms = (time.monotonic() - start_time) * 1000
            logger.info(
                "Sandbox execution completed",
                action=input.task.action,
                elapsed_ms=f"{elapsed_ms:.1f}",
                success=result.success,
                exit_code=result.exit_code,
            )

            # Process result
            if result.success:
                return result.output

            if result.error_code is SandboxErrorCode.PLATFORM_GATEWAY_UNAVAILABLE:
                if await confirm_platform_gateway_unavailable(
                    executor_token=resolved_context.executor_token,
                    socket_path=action_gateway_socket,
                ):
                    raise ActionGatewayUnavailableError()
            else:
                raise_for_sandbox_error_code(
                    result.error_code,
                    _sandbox_failure_message(
                        result.error_code,
                        stderr=result.stderr,
                        mask_values=secret_projection.mask_values,
                    ),
                )

            # Handle error from sandbox
            if result.error:
                max_mask_nodes = config.TRACECAT__EXECUTOR_MAX_MASK_WALK_NODES
                masked_error = apply_masks_object(
                    result.error,
                    masks=secret_projection.mask_values,
                    max_nodes=max_mask_nodes if max_mask_nodes > 0 else None,
                )
                # Try to parse as ExecutorActionErrorInfo
                if isinstance(masked_error, dict):
                    return ExecutorActionErrorInfo.model_validate(masked_error)
                return ExecutorActionErrorInfo(
                    type="SandboxError",
                    message=str(masked_error),
                    action_name=input.task.action,
                    filename="<sandbox>",
                    function="execute_action",
                )

            return ExecutorActionErrorInfo(
                type="SandboxError",
                message=f"Sandbox execution failed with exit code {result.exit_code}",
                action_name=input.task.action,
                filename="<sandbox>",
                function="execute_action",
            )

        finally:
            if job_dir_ref:
                # Delete before tracing: input.json holds resolved secrets, so its
                # removal must never depend on the telemetry path.
                cleanup_started_ns = time.time_ns()
                target_job_dir = job_dir_ref[0]
                try:
                    await run_blocking_rejoin_on_cancel(
                        functools.partial(
                            shutil.rmtree, target_job_dir, ignore_errors=True
                        ),
                        executor=get_blocking_io_executor(),
                    )
                except RuntimeError:
                    # Fallback if the offload pool is already shut down during
                    # teardown so secret-bearing job_dir is still removed.
                    shutil.rmtree(target_job_dir, ignore_errors=True)
                record_platform_span(
                    "tracecat.action.sandbox.cleanup",
                    start_time_ns=cleanup_started_ns,
                    end_time_ns=time.time_ns(),
                )

    async def _execute_direct(
        self,
        input: RunActionInput,
        role: Role,
        registry_paths: list[Path],
        secret_projection: SecretEnvProjection,
        env_vars: dict[str, str] | None = None,
        timeout: float | None = None,
        resolved_context: ResolvedContext | None = None,
    ) -> ExecutionResult:
        """Execute an action in a direct subprocess (no sandbox).

        Every exit kills lingering descendants before the registry-path lease
        protecting their imports can unwind.
        """
        timeout = timeout or config.TRACECAT__EXECUTOR_CLIENT_TIMEOUT

        # Prepare input JSON for subprocess
        payload: dict[str, Any] = {"input": input, "role": role}
        if resolved_context is not None:
            payload["resolved_context"] = resolved_context
            payload["secret_env"] = secret_projection.env
            masks = ctx_secret_masks.get()
            payload["secret_mask_values"] = sorted(masks.values) if masks else []
        payload["timeout_seconds"] = timeout
        input_json = await run_blocking_rejoin_on_cancel(
            functools.partial(to_json, payload),
            executor=get_blocking_io_executor(),
        )
        # The runner times the function call; this only backstops startup and
        # serialization around it.
        hard_timeout = timeout + config.TRACECAT__EXECUTOR_SUBPROCESS_STARTUP_GRACE

        # Build environment with registry paths in PYTHONPATH
        env = os.environ.copy()
        # Platform ingestion credentials belong to the worker, not action code.
        env.pop("SENTRY_DSN", None)
        if env_vars:
            env.update(env_vars)
        env.pop(TUNNEL_PROXY_ENV, None)

        # Ensure SDK context is available for registry actions executed by minimal_runner.
        if resolved_context is not None:
            env["TRACECAT__API_URL"] = config.TRACECAT__API_URL
            env["TRACECAT__WORKSPACE_ID"] = resolved_context.workspace_id
            env["TRACECAT__WORKFLOW_ID"] = resolved_context.workflow_id
            env["TRACECAT__RUN_ID"] = resolved_context.run_id
            env["TRACECAT__WF_EXEC_ID"] = str(input.run_context.wf_exec_id)
            env["TRACECAT__ENVIRONMENT"] = input.run_context.environment
            env["TRACECAT__EXECUTOR_TOKEN"] = resolved_context.executor_token
            env["TRACECAT__ACTION_GATEWAY_SOCKET"] = str(action_gateway_socket_path())
            if route := _tunnel_route(input, resolved_context):
                env.update(tunnel_proxy_env(route[0]))
        elif effective_tunnel(input):
            raise TunnelRouteError("Tunneled actions require a resolved tunnel route")

        # Build PYTHONPATH with multiple registry paths (deterministic order)
        pythonpath_parts = [str(p) for p in registry_paths if p.exists()]
        existing_pythonpath = env.get("PYTHONPATH", "")
        if existing_pythonpath:
            pythonpath_parts.append(existing_pythonpath)
        env["PYTHONPATH"] = ":".join(pythonpath_parts) if pythonpath_parts else ""
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        # Get path to minimal_runner.py for subprocess execution
        from tracecat.executor import minimal_runner as minimal_runner_module

        minimal_runner_path = Path(minimal_runner_module.__file__)
        try:
            command = _direct_subprocess_command(minimal_runner_path)
        except RuntimeError as exc:
            logger.error("Failed to prepare direct action subprocess", error=str(exc))
            raise SandboxInfrastructureError(
                "Direct action subprocess isolation is unavailable"
            ) from exc

        logger.debug(
            "Executing action in subprocess",
            action=input.task.action,
            timeout=timeout,
        )

        start_time = time.monotonic()

        async def _run_direct_subprocess() -> tuple[int | None, bytes, bytes]:
            try:
                proc = await spawn_rejoin_on_cancel(
                    lambda: asyncio.create_subprocess_exec(
                        *command,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env=env,
                        start_new_session=True,
                    ),
                    terminate=terminate_supervised_process,
                )
            except OSError as exc:
                raise SandboxInfrastructureError(
                    "Failed to start direct action subprocess"
                ) from exc

            proc_stdout, proc_stderr = await communicate_process_group(
                proc,
                input=input_json,
                timeout=hard_timeout,
                terminate=terminate_supervised_process,
            )
            return proc.returncode, proc_stdout, proc_stderr

        try:
            returncode, stdout, stderr = await run_on_subprocess_loop(
                _run_direct_subprocess
            )
            elapsed_ms = (time.monotonic() - start_time) * 1000
            logger.info(
                "Subprocess execution completed",
                action=input.task.action,
                elapsed_ms=f"{elapsed_ms:.1f}",
                returncode=returncode,
            )
        except TimeoutError:
            logger.error(
                "Action subprocess outlived its timeout, killing it",
                action=input.task.action,
                timeout=timeout,
                hard_timeout=hard_timeout,
            )
            return ExecutorActionErrorInfo(
                type="TimeoutError",
                message=(
                    f"Action did not stop at its {timeout:g}s timeout and was "
                    f"killed by the executor's backstop after {hard_timeout:g}s"
                ),
                action_name=input.task.action,
                filename="<subprocess>",
                function="execute_action",
            )
        # Check for host termination signals vs workload crashes/exits.
        if returncode is None or returncode in _DIRECT_HOST_TERMINATION_RETURNCODES:
            logger.error(
                "Subprocess terminated by host signal",
                action=input.task.action,
                returncode=returncode,
                stderr_bytes=len(stderr),
            )
            raise SandboxInfrastructureError(
                "Direct action subprocess was terminated by the host"
            )
        if returncode != 0:
            logger.error(
                "Subprocess failed",
                action=input.task.action,
                returncode=returncode,
                stderr_bytes=len(stderr),
            )
            return ExecutorActionErrorInfo(
                type="SubprocessError",
                message=f"Subprocess exited with code {returncode}",
                action_name=input.task.action,
                filename="<subprocess>",
                function="execute_action",
            )

        # Guard executor host RAM before parsing subprocess stdout.
        max_stdout_bytes = config.TRACECAT__EXECUTOR_MAX_STDOUT_BYTES
        if max_stdout_bytes > 0 and len(stdout) > max_stdout_bytes:
            logger.error(
                "Subprocess output exceeded maximum allowed size",
                action=input.task.action,
                stdout_bytes=len(stdout),
                max_stdout_bytes=max_stdout_bytes,
            )
            raise TracecatRuntimeError(
                RuntimeErrorClassification.user(
                    kind=RuntimeErrorKind.SANDBOX_RESOURCE_LIMIT_EXCEEDED,
                    message=(
                        "Action output exceeded the maximum allowed size "
                        f"({len(stdout)} bytes > {max_stdout_bytes} bytes)"
                    ),
                    retry_disposition=RetryDisposition.NON_RETRYABLE,
                )
            )

        # Parse result from stdout. Child-controlled bytes are never logged.
        try:
            result_data = await run_blocking_rejoin_on_cancel(
                functools.partial(orjson.loads, stdout),
                executor=get_blocking_io_executor(),
            )
        except orjson.JSONDecodeError as e:
            logger.error(
                "Failed to parse subprocess output",
                action=input.task.action,
                stdout_bytes=len(stdout),
                parser_position=e.pos,
            )
            return ExecutorActionErrorInfo(
                type="ProtocolError",
                message=f"Failed to parse subprocess output at byte {e.pos}",
                action_name=input.task.action,
                filename="<subprocess>",
                function="execute_action",
            )

        # Handle success or error
        if result_data.get("success"):
            return result_data["result"]

        if (
            result_data.get("error_code")
            == SandboxErrorCode.PLATFORM_GATEWAY_UNAVAILABLE
            and resolved_context is not None
            and await confirm_platform_gateway_unavailable(
                executor_token=resolved_context.executor_token,
                socket_path=action_gateway_socket_path(),
            )
        ):
            raise ActionGatewayUnavailableError()

        # Reconstruct error info
        error_data = result_data.get("error")
        if error_data:
            max_mask_nodes = config.TRACECAT__EXECUTOR_MAX_MASK_WALK_NODES
            return ExecutorActionErrorInfo.model_validate(
                apply_masks_object(
                    error_data,
                    masks=secret_projection.mask_values,
                    max_nodes=max_mask_nodes if max_mask_nodes > 0 else None,
                )
            )

        return ExecutorActionErrorInfo(
            type="UnknownError",
            message="Subprocess returned neither success nor error",
            action_name=input.task.action,
            filename="<subprocess>",
            function="execute_action",
        )


# Lazy singleton - no lifespan required
_action_runner: ActionRunner | None = None


def get_action_runner() -> ActionRunner:
    """Get the global ActionRunner instance (lazy initialized)."""
    global _action_runner
    if _action_runner is None:
        _action_runner = ActionRunner()
    return _action_runner


def _tunnel_route(
    input: RunActionInput, resolved_context: ResolvedContext
) -> tuple[str, str, int] | None:
    """Return the action's gateway route; fail closed if it was not resolved."""
    if not effective_tunnel(input):
        return None
    if (
        resolved_context.tunnel_proxy_url is None
        or resolved_context.tunnel_gateway_ip is None
        or resolved_context.tunnel_gateway_port is None
    ):
        raise TunnelRouteError("Tunneled actions require a resolved tunnel route")
    return (
        resolved_context.tunnel_proxy_url,
        resolved_context.tunnel_gateway_ip,
        resolved_context.tunnel_gateway_port,
    )
