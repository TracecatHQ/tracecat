"""NSJail spawning utilities for agent runtime.

Provides utilities for spawning the standalone Claude shim inside an NSJail
sandbox. The orchestrator is responsible for:
- Creating Unix sockets
- Starting the trusted MCP server
- Managing the runtime lifecycle

This module handles:
- Generating nsjail config
- Spawning the sandboxed process

Uses the same rootfs as the action sandbox (TRACECAT__SANDBOX_ROOTFS_PATH).
The sandbox mounts only the standalone shim script and the Claude SDK package
subtree needed to launch the bundled Claude executable.

When TRACECAT__EXECUTOR_BACKEND=direct, the runtime is spawned as a direct
subprocess instead of through nsjail. This is useful for:
- Testing on platforms without nsjail (macOS, Windows, CI)
- Development workflows
- Integration tests
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from tracecat.agent.common.config import (
    CONTROL_SOCKET_NAME,
    JAILED_OTEL_SOCKET_PATH,
    TRACECAT__AGENT_MCP_SOCKET_PATH,
    TRACECAT__EXECUTOR_BACKEND,
    build_agent_runtime_uv_env,
)
from tracecat.agent.common.exceptions import (
    AgentSandboxExecutionError,
    AgentSandboxTimeoutError,
)
from tracecat.agent.common.fs import force_rmtree
from tracecat.agent.runtime.session_paths import (
    JAILED_AGENT_HOME_DIR,
    JAILED_AGENT_JOB_DIR,
    JAILED_AGENT_WORK_DIR,
    job_uv_state_dir,
)
from tracecat.agent.sandbox.cgroup import sandbox_cgroup
from tracecat.agent.sandbox.config import (
    JAILED_SHIM_ENTRYPOINT_PATH,
    AgentSandboxConfig,
    build_agent_env_map,
    build_agent_nsjail_config,
)
from tracecat.config import (
    TRACECAT__SANDBOX_NSJAIL_PATH,
    TRACECAT__SANDBOX_ROOTFS_PATH,
)
from tracecat.logger import logger
from tracecat.sandbox.file_io import ensure_directory_beneath
from tracecat.sandbox.types import SandboxNetworkPurpose, SandboxNetworkRequest

BROKER_SHIM_SCRIPT_NAME = Path(JAILED_SHIM_ENTRYPOINT_PATH).name
SESSION_HOME_ENV_VAR = "TRACECAT__AGENT_SESSION_HOME_DIR"
SESSION_WORK_DIR_ENV_VAR = "TRACECAT__AGENT_SESSION_WORK_DIR"
CLAUDE_SHIM_STDIO_LIMIT_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class SpawnedRuntime:
    """Result from spawning an agent runtime subprocess.

    Contains the subprocess and optional job directory for cleanup.
    Works for both nsjail (sandboxed) and direct (development) modes.
    Callers should call cleanup_spawned_runtime() after the process completes.
    """

    process: asyncio.subprocess.Process
    """The spawned subprocess."""

    job_dir: Path | None
    """Runtime-owned job directory for cleanup, if one was allocated."""


def cleanup_spawned_runtime(result: SpawnedRuntime) -> None:
    """Clean up resources from a spawned runtime after the process completes.

    Safe to call multiple times. Best effort - logs warnings on failure.

    Args:
        result: The SpawnedRuntime from spawn_jailed_runtime().
    """
    if result.job_dir is not None:
        _cleanup_job_dir(result.job_dir)


def _get_site_packages_dir() -> Path:
    """Get the site-packages directory containing tracecat dependencies."""
    # Find site-packages from the current interpreter
    for path in sys.path:
        if "site-packages" in path and Path(path).exists():
            return Path(path)

    # Fallback: derive from sys.prefix
    site_packages = (
        Path(sys.prefix)
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    if site_packages.exists():
        return site_packages

    raise AgentSandboxExecutionError("Could not find site-packages directory")


def _get_tracecat_pkg_dir() -> Path:
    """Get the tracecat package directory.

    This finds the tracecat package directory itself, which is typically
    /app/tracecat in Docker or {project_root}/tracecat in development.
    """
    import tracecat

    # tracecat.__file__ is /app/tracecat/__init__.py, we want /app/tracecat
    return Path(tracecat.__file__).parent


async def spawn_jailed_runtime(
    socket_dir: Path,
    init_payload_path: Path,
    llm_socket_path: Path | None = None,
    mcp_socket_path: Path | None = None,
    config: AgentSandboxConfig | None = None,
    nsjail_path: str = TRACECAT__SANDBOX_NSJAIL_PATH,
    rootfs_path: str = TRACECAT__SANDBOX_ROOTFS_PATH,
    *,
    control_socket_required: bool = True,
    pipe_stdin: bool = False,
    job_dir: Path | None = None,
    session_home_dir: Path | None = None,
    session_work_dir: Path | None = None,
    enable_internet_access: bool = False,
    skills_dir: Path | None = None,
    platform_plugin_dir: Path | None = None,
    inherited_fds: tuple[int, ...] = (),
    otel_socket_path: Path | None = None,
) -> SpawnedRuntime:
    """Spawn the Claude shim inside an NSJail sandbox or direct subprocess.

    This is the entrypoint for the orchestrator to spawn a Claude shim runtime.
    The orchestrator is responsible for:
    - Creating socket_dir with control.sock
    - Starting the LLM socket proxy on llm_socket_path
    - Starting the trusted MCP HTTP server on socket_dir/mcp.sock
    - Reading events from the shim stdout/stderr streams

    When TRACECAT__EXECUTOR_BACKEND=direct, the runtime is spawned as a direct
    subprocess instead of through nsjail. This enables testing on platforms
    without nsjail (macOS, Windows, CI environments).

    Args:
        socket_dir: Directory containing the per-job control socket (control.sock).
        llm_socket_path: Optional path to the LLM socket for proxied LLM gateway
            access.
        mcp_socket_path: Optional path to the trusted MCP socket.
        init_payload_path: Path to the per-job runtime init payload file.
        config: Optional sandbox configuration. Defaults to standard agent config.
        nsjail_path: Path to the nsjail binary.
        rootfs_path: Path to the sandbox rootfs (same rootfs as action sandbox).
        job_dir: Optional caller-owned job directory. When omitted, this function
            allocates one and returns it on ``SpawnedRuntime`` for cleanup.

    Returns:
        SpawnedRuntime containing the subprocess and job directory.
        Caller is responsible for managing lifecycle and calling
        cleanup_spawned_runtime() after the process completes.

    Raises:
        AgentSandboxExecutionError: If process fails to spawn.

    Example:
        ```python
        # Orchestrator usage:
        socket_dir = Path("/tmp/agent-job-xxx")
        socket_dir.mkdir(parents=True)

        # Start LLM socket proxy on socket_dir / "llm.sock"
        # Start trusted MCP server on socket_dir / "mcp.sock"
        # Create control socket at socket_dir / "control.sock"

        result = await spawn_jailed_runtime(
            socket_dir=socket_dir,
            llm_socket_path=socket_dir / "llm.sock",
        )
        try:
            # Stream shim output until done
            await result.process.wait()
        finally:
            cleanup_spawned_runtime(result)
        ```
    """
    if config is None:
        config = AgentSandboxConfig()

    if not socket_dir.exists():
        raise AgentSandboxExecutionError(f"Socket directory not found: {socket_dir}")

    owns_job_dir = job_dir is None
    if job_dir is None:
        job_id = uuid.uuid4().hex[:12]
        job_dir = Path(tempfile.mkdtemp(prefix=f"agent-runtime-{job_id}-"))

    try:
        job_dir.mkdir(parents=True, exist_ok=True)
        uv_state_dir = job_uv_state_dir(job_dir)
        uv_state_dir.mkdir(mode=0o700, exist_ok=True)
        if uv_state_dir.is_symlink() or not uv_state_dir.is_dir():
            raise AgentSandboxExecutionError(
                f"UV state path must be a real directory: {uv_state_dir}"
            )
        uv_state_dir.chmod(0o700)

        # Direct subprocess mode for testing (no nsjail)
        if not TRACECAT__EXECUTOR_BACKEND.uses_nsjail:
            process = await _spawn_direct_runtime(
                socket_dir=socket_dir,
                llm_socket_path=llm_socket_path,
                mcp_socket_path=mcp_socket_path,
                init_payload_path=init_payload_path,
                control_socket_required=control_socket_required,
                pipe_stdin=pipe_stdin,
                job_dir=job_dir,
                session_home_dir=session_home_dir,
                session_work_dir=session_work_dir,
                skills_dir=skills_dir,
                inherited_fds=inherited_fds,
                otel_socket_path=otel_socket_path,
            )
        else:
            # NSJail mode for production - isolated runs require the per-job LLM socket.
            if llm_socket_path is None and not enable_internet_access:
                raise AgentSandboxExecutionError(
                    "llm_socket_path is required in production mode (NSJail) when network isolation is enabled"
                )

            process = await _spawn_nsjail_runtime(
                socket_dir=socket_dir,
                llm_socket_path=llm_socket_path,
                mcp_socket_path=mcp_socket_path,
                init_payload_path=init_payload_path,
                config=config,
                nsjail_path=nsjail_path,
                rootfs_path=rootfs_path,
                control_socket_required=control_socket_required,
                pipe_stdin=pipe_stdin,
                job_dir=job_dir,
                session_home_dir=session_home_dir,
                session_work_dir=session_work_dir,
                enable_internet_access=enable_internet_access,
                skills_dir=skills_dir,
                platform_plugin_dir=platform_plugin_dir,
                otel_socket_path=otel_socket_path,
            )
    except BaseException:
        if owns_job_dir:
            _cleanup_job_dir(job_dir)
        raise

    return SpawnedRuntime(
        process=process,
        job_dir=job_dir if owns_job_dir else None,
    )


async def _sync_direct_skills_dir(
    *,
    skills_dir: Path | None,
    session_home_dir: Path | None,
) -> None:
    """Mirror per-run skills into the direct-mode Claude home."""
    if skills_dir is None or session_home_dir is None:
        return

    skills_dir.mkdir(parents=True, exist_ok=True)
    target = session_home_dir / ".claude" / "skills"
    if target.exists():
        await asyncio.to_thread(shutil.rmtree, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(
        shutil.copytree,
        skills_dir,
        target,
        dirs_exist_ok=True,
    )


async def _spawn_direct_runtime(
    *,
    socket_dir: Path,
    llm_socket_path: Path | None,
    mcp_socket_path: Path | None,
    init_payload_path: Path,
    control_socket_required: bool,
    pipe_stdin: bool,
    job_dir: Path,
    session_home_dir: Path | None,
    session_work_dir: Path | None,
    skills_dir: Path | None,
    inherited_fds: tuple[int, ...] = (),
    otel_socket_path: Path | None = None,
) -> asyncio.subprocess.Process:
    """Spawn the Claude shim as a direct subprocess (for development/testing).

    This bypasses nsjail and runs the same standalone shim script in the current
    Python environment. Used when TRACECAT__EXECUTOR_BACKEND=direct.

    Security: Uses minimal base environment to prevent host secrets from
    leaking into the subprocess. Only passes socket paths and essential
    Python configuration.
    """
    from tracecat.agent.sandbox.config import (
        AGENT_SANDBOX_BASE_ENV,
        JAILED_CONTROL_SOCKET_PATH,
    )

    control_socket_path = socket_dir / CONTROL_SOCKET_NAME
    shim_script_path = (
        _get_tracecat_pkg_dir() / "agent" / "sandbox" / BROKER_SHIM_SCRIPT_NAME
    )

    cmd = [
        sys.executable,
        str(shim_script_path),
    ]

    logger.info(
        "Spawning agent runtime (direct subprocess - DEVELOPMENT MODE)",
        control_socket_path=str(JAILED_CONTROL_SOCKET_PATH),
        mcp_socket_path=str(mcp_socket_path or TRACECAT__AGENT_MCP_SOCKET_PATH),
    )

    # Use minimal base environment instead of inheriting full host env
    # This prevents secrets and sensitive env vars from leaking
    env = {
        **AGENT_SANDBOX_BASE_ENV,
        # Override for direct mode
        "TRACECAT__EXECUTOR_BACKEND": "direct",
        # Point the runtime at the per-job init payload file without changing cwd.
        "TRACECAT__AGENT_INIT_PAYLOAD_PATH": str(init_payload_path),
    }
    env.update(build_agent_runtime_uv_env(job_uv_state_dir(job_dir)))
    if control_socket_required:
        env["TRACECAT__AGENT_CONTROL_SOCKET_PATH"] = str(control_socket_path)
    if llm_socket_path is not None:
        # If the runtime uses SandboxSocketBridge (internet access disabled), it
        # must connect to the orchestrator-side LLM socket.
        env["TRACECAT__AGENT_LLM_SOCKET_PATH"] = str(llm_socket_path)
    env["TRACECAT__AGENT_MCP_SOCKET_PATH"] = str(
        mcp_socket_path or TRACECAT__AGENT_MCP_SOCKET_PATH
    )
    if otel_socket_path is not None:
        env["TRACECAT__AGENT_OTEL_SOCKET_PATH"] = str(otel_socket_path)
    for key in ("TRACECAT__LITELLM_BASE_URL",):
        if value := os.environ.get(key):
            env[key] = value
    if session_home_dir is not None:
        session_home_dir.mkdir(parents=True, exist_ok=True)
        env[SESSION_HOME_ENV_VAR] = str(session_home_dir)
        env["HOME"] = str(session_home_dir)
    if session_work_dir is not None:
        session_work_dir.mkdir(parents=True, exist_ok=True)
        env[SESSION_WORK_DIR_ENV_VAR] = str(session_work_dir)
    await _sync_direct_skills_dir(
        skills_dir=skills_dir,
        session_home_dir=session_home_dir,
    )

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if pipe_stdin else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        pass_fds=inherited_fds,
        limit=CLAUDE_SHIM_STDIO_LIMIT_BYTES,
    )

    return process


async def _spawn_nsjail_runtime(
    socket_dir: Path,
    llm_socket_path: Path | None,
    mcp_socket_path: Path | None,
    init_payload_path: Path,
    config: AgentSandboxConfig,
    nsjail_path: str,
    rootfs_path: str,
    *,
    control_socket_required: bool,
    pipe_stdin: bool,
    job_dir: Path,
    session_home_dir: Path | None,
    session_work_dir: Path | None,
    enable_internet_access: bool = False,
    skills_dir: Path | None = None,
    platform_plugin_dir: Path | None = None,
    otel_socket_path: Path | None = None,
) -> asyncio.subprocess.Process:
    """Spawn the Claude shim inside an NSJail sandbox (production mode).

    The host copies the standalone shim script into the job directory and the
    nsjail config executes that script from the mounted /run/tracecat/job directory.
    """
    rootfs = Path(rootfs_path)
    nsjail = Path(nsjail_path)

    # Validate paths
    if not rootfs.exists():
        raise AgentSandboxExecutionError(f"Rootfs not found: {rootfs}")
    if not nsjail.exists():
        raise AgentSandboxExecutionError(f"nsjail binary not found: {nsjail}")
    if llm_socket_path is not None and not llm_socket_path.exists():
        raise AgentSandboxExecutionError(f"LLM socket not found: {llm_socket_path}")
    if mcp_socket_path is None:
        mcp_socket_path = TRACECAT__AGENT_MCP_SOCKET_PATH
    if not mcp_socket_path.exists():
        raise AgentSandboxExecutionError(f"MCP socket not found: {mcp_socket_path}")

    # Get site-packages and tracecat package directories
    site_packages_dir = _get_site_packages_dir()
    tracecat_pkg_dir = _get_tracecat_pkg_dir()

    jailed_init_payload_path = job_dir / "init.json"

    try:
        if session_home_dir is not None:
            session_home_dir.mkdir(parents=True, exist_ok=True)
        if session_work_dir is not None:
            session_work_dir.mkdir(parents=True, exist_ok=True)
        if skills_dir is not None:
            skills_dir.mkdir(parents=True, exist_ok=True)
            if session_home_dir is not None:
                ensure_directory_beneath(
                    session_home_dir,
                    Path(".claude/skills"),
                )
        # Build nsjail config (socket paths are derived from socket_dir internally)
        await asyncio.to_thread(
            shutil.copy2, init_payload_path, jailed_init_payload_path
        )
        host_shim_path = (
            tracecat_pkg_dir / "agent" / "sandbox" / BROKER_SHIM_SCRIPT_NAME
        )
        jailed_shim_path = job_dir / BROKER_SHIM_SCRIPT_NAME
        await asyncio.to_thread(shutil.copy2, host_shim_path, jailed_shim_path)

        nsjail_config = build_agent_nsjail_config(
            cgroup_mount=sandbox_cgroup(),
            rootfs=rootfs,
            job_dir=job_dir,
            socket_dir=socket_dir,
            config=config,
            site_packages_dir=site_packages_dir,
            llm_socket_path=llm_socket_path,
            mcp_socket_path=mcp_socket_path,
            mount_control_socket=control_socket_required,
            control_socket_path=socket_dir / CONTROL_SOCKET_NAME
            if control_socket_required
            else None,
            session_home_dir=session_home_dir,
            session_work_dir=session_work_dir,
            network=(
                SandboxNetworkRequest(SandboxNetworkPurpose.AGENT)
                if enable_internet_access
                else None
            ),
            skills_dir=skills_dir,
            platform_plugin_dir=platform_plugin_dir,
            otel_socket_path=otel_socket_path,
        )

        # Write config to job directory
        config_path = job_dir / "nsjail.cfg"
        await asyncio.to_thread(config_path.write_text, nsjail_config)
        await asyncio.to_thread(config_path.chmod, 0o600)

        # Build environment
        env_map = build_agent_env_map(config)
        env_map["TRACECAT__AGENT_INIT_PAYLOAD_PATH"] = str(
            JAILED_AGENT_JOB_DIR / "init.json"
        )
        if session_home_dir is not None:
            env_map[SESSION_HOME_ENV_VAR] = str(JAILED_AGENT_HOME_DIR)
            env_map["HOME"] = str(JAILED_AGENT_HOME_DIR)
        if session_work_dir is not None:
            env_map[SESSION_WORK_DIR_ENV_VAR] = str(JAILED_AGENT_WORK_DIR)
        # The relay socket is bind-mounted inside the jail at
        # JAILED_OTEL_SOCKET_PATH, so the shim must resolve that path (not the
        # host source path) or telemetry is silently dropped in `drop` mode.
        if otel_socket_path is not None:
            env_map["TRACECAT__AGENT_OTEL_SOCKET_PATH"] = str(JAILED_OTEL_SOCKET_PATH)
        env_args: list[str] = []
        for key, value in env_map.items():
            env_args.extend(["--env", f"{key}={value}"])

        # Build nsjail command
        cmd = [
            str(nsjail),
            "--config",
            str(config_path),
            *env_args,
        ]

        logger.info(
            "Spawning jailed agent runtime",
            job_dir=str(job_dir),
            socket_dir=str(socket_dir),
            site_packages=str(site_packages_dir),
            tracecat_pkg=str(tracecat_pkg_dir),
        )

        # Spawn nsjail process
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if pipe_stdin else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(job_dir),
            env=env_map,
            limit=CLAUDE_SHIM_STDIO_LIMIT_BYTES,
        )

        return process

    except Exception as e:
        raise AgentSandboxExecutionError(f"Failed to spawn jailed runtime: {e}") from e


async def wait_for_process(
    process: asyncio.subprocess.Process,
    timeout_seconds: int,
) -> tuple[int, str, str]:
    """Wait for a jailed runtime process to complete.

    Args:
        process: The nsjail subprocess.
        timeout_seconds: Maximum time to wait.

    Returns:
        Tuple of (return_code, stdout, stderr).

    Raises:
        AgentSandboxTimeoutError: If process doesn't complete within timeout.
    """
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout_seconds + 10,  # Buffer for nsjail overhead
        )
    except TimeoutError as e:
        process.kill()
        await process.wait()
        raise AgentSandboxTimeoutError(
            f"Agent execution timed out after {timeout_seconds}s"
        ) from e

    stdout = stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else ""
    stderr = stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else ""

    return process.returncode or 0, stdout, stderr


def _cleanup_job_dir(job_dir: Path) -> None:
    """Clean up a job directory (best effort)."""
    try:
        force_rmtree(job_dir)
    except Exception as e:
        logger.warning("Failed to clean up job dir", job_dir=str(job_dir), error=str(e))
