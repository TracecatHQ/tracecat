"""NSJail configuration generation for agent runtime sandbox.

This module generates protobuf-format nsjail configurations specifically
for running the agent runtime in an isolated sandbox.

Security model:
- Network namespace always isolated for private loopback; NSTUN controls outbound access
- LLM access via internal bridge (localhost:4100) proxied through Unix socket to host LLM gateway
- Namespace isolation (PID, user, mount, IPC, UTS namespaces)
- Fresh read-only /proc inside the jail PID namespace
- All tool execution via MCP socket to trusted server outside sandbox
- Uses same base rootfs as action sandbox (Python 3.12)
- Site-packages or a minimal Claude SDK subtree mounted read-only

Key design:
- Runtime executes a standalone shim script from the per-job /run/tracecat/job directory
- Shim mode avoids Tracecat package mounts entirely
- Control socket at /run/tracecat/control.sock
- LLM socket at /run/tracecat/llm.sock (proxied to LLM gateway)
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tracecat.sandbox.types import SandboxNetworkRequest

from tracecat.agent.common.config import (
    AGENT_RUNTIME_DIR,
    AGENT_RUNTIME_PROTECTED_ENV_VARS,
    CONTROL_SOCKET_NAME,
    JAILED_CONTROL_SOCKET_PATH,
    JAILED_LLM_SOCKET_PATH,
    JAILED_OTEL_SOCKET_PATH,
    TRACECAT__AGENT_SANDBOX_ADDRESS_SPACE_MB,
    TRACECAT__AGENT_SANDBOX_MEMORY_MB,
    TRACECAT__AGENT_SANDBOX_TIMEOUT,
    TRUSTED_MCP_SOCKET_PATH,
    build_agent_runtime_uv_env,
)
from tracecat.agent.common.exceptions import AgentSandboxValidationError
from tracecat.agent.constants import AGENT_TIMEOUT_CLEANUP_BUFFER_SECONDS
from tracecat.agent.runtime.session_paths import (
    JAILED_AGENT_HOME_DIR,
    JAILED_AGENT_JOB_DIR,
    JAILED_AGENT_UV_STATE_DIR,
    JAILED_AGENT_WORK_DIR,
    JAILED_PLATFORM_SKILL_PLUGIN_DIR,
    job_uv_state_dir,
)
from tracecat.process_env import LOADER_ENV_VAR_ERROR, is_loader_env_var

# Valid environment variable name pattern (POSIX compliant)
_ENV_VAR_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _sandbox_kill_ceiling_seconds() -> int:
    """Kernel kill ceiling: above any per-run timeout, plus the cleanup buffer."""
    return TRACECAT__AGENT_SANDBOX_TIMEOUT + AGENT_TIMEOUT_CLEANUP_BUFFER_SECONDS


def _contains_dangerous_chars(value: str) -> tuple[bool, str | None]:
    """Check for null bytes and control characters that could affect sandbox behavior.

    Null bytes can truncate strings in C-based tools like nsjail. Control characters
    could affect sandbox behavior in unexpected ways.

    Args:
        value: String value to check.

    Returns:
        Tuple of (is_dangerous, reason). If is_dangerous is False, reason is None.
    """
    if "\x00" in value:
        return True, "contains null byte"

    for char in value:
        code = ord(char)
        # Control chars 0x01-0x1F (except tab 0x09, newline 0x0A, CR 0x0D) and DEL 0x7F
        if code < 0x20 and code not in (0x09, 0x0A, 0x0D):
            return True, f"contains control character 0x{code:02x}"
        if code == 0x7F:
            return True, "contains DEL control character"

    return False, None


@dataclass(frozen=True)
class AgentResourceLimits:
    """Resource limits for agent sandbox execution.

    Defaults are read from environment variables:
    - TRACECAT__AGENT_SANDBOX_MEMORY_MB: memory_mb (default 4096 = 4 GiB)

    Default cpu_seconds/timeout_seconds are a kill ceiling, not the per-run
    timeout: that is enforced upstream by the executor activity, which cancels
    the turn gracefully. The kernel limit only reaps orphaned sandboxes, so it
    sits above the deployment ceiling.

    Attributes:
        memory_mb: Aggregate cgroup memory budget in MiB.
        address_space_mb: Per-process virtual address-space cap in MiB.
            Unset means uncapped under a cgroup memory limit, otherwise twice
            memory_mb.
        cpu_seconds: Maximum CPU time in seconds.
        max_file_size_mb: Maximum file size in megabytes.
        max_open_files: Maximum number of open file descriptors.
        max_processes: Maximum number of processes/threads.
        timeout_seconds: Maximum wall-clock execution time.
    """

    memory_mb: int = field(default_factory=lambda: TRACECAT__AGENT_SANDBOX_MEMORY_MB)
    cpu_seconds: int = field(default_factory=lambda: _sandbox_kill_ceiling_seconds())
    max_file_size_mb: int = 256
    max_open_files: int = 512
    max_processes: int = 128
    timeout_seconds: int = field(
        default_factory=lambda: _sandbox_kill_ceiling_seconds()
    )

    address_space_mb: int | None = field(
        default_factory=lambda: TRACECAT__AGENT_SANDBOX_ADDRESS_SPACE_MB
    )

    def __post_init__(self) -> None:
        if self.memory_mb <= 0:
            raise ValueError("memory_mb must be positive")
        if self.address_space_mb is not None and self.address_space_mb <= 0:
            raise ValueError("address_space_mb must be positive")

    def address_space_limit_mb(self, *, cgroup_memory_limit: bool) -> int | None:
        """Resolve the per-process address-space cap; None means uncapped.

        rlimit_as bounds virtual reservations, not RAM. Under a cgroup memory
        limit the cgroup bounds RAM, so an unset cap stays uncapped. Without the
        cgroup, rlimit_as is the only memory guard, so keep a finite fallback.
        """
        if self.address_space_mb is not None:
            return self.address_space_mb
        return None if cgroup_memory_limit else 2 * self.memory_mb


@dataclass
class AgentSandboxConfig:
    """Configuration for agent sandbox execution.

    Attributes:
        resources: Resource limits for the sandbox.
        env_vars: Environment variables to inject into the sandbox.
    """

    resources: AgentResourceLimits = field(default_factory=AgentResourceLimits)
    env_vars: dict[str, str] = field(default_factory=dict)


# In-jail path for the standalone Claude shim copied into the per-job runtime dir.
JAILED_SHIM_ENTRYPOINT_PATH = str(JAILED_AGENT_JOB_DIR / "shim_entrypoint.py")

# Minimal base environment for sandboxed agent processes
AGENT_SANDBOX_BASE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/home/agent",
    "USER": "agent",
    # Keep UV caches, credentials, managed Pythons, and tools out of stable home.
    **build_agent_runtime_uv_env(JAILED_AGENT_UV_STATE_DIR),
    "TRACECAT__EXECUTOR_BACKEND": "nsjail",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    # Required for Python to find libpython3.12.so in nsjail sandbox
    "LD_LIBRARY_PATH": "/usr/local/lib:/usr/lib:/lib",
    # PYTHONPATH: /site-packages for the mounted Claude SDK package tree.
    "PYTHONPATH": "/site-packages",
}


def _validate_env_key(key: str) -> None:
    """Validate environment variable key is safe for protobuf config.

    Args:
        key: Environment variable name to validate.

    Raises:
        AgentSandboxValidationError: If key contains invalid characters.
    """
    if not _ENV_VAR_KEY_PATTERN.match(key):
        raise AgentSandboxValidationError(
            f"Invalid environment variable key: {key!r}. "
            "Keys must match pattern [A-Za-z_][A-Za-z0-9_]*"
        )


def _validate_env_value(key: str, value: str) -> None:
    """Validate environment variable value is safe for sandbox execution.

    Args:
        key: Environment variable name (for error messages).
        value: Environment variable value to validate.

    Raises:
        AgentSandboxValidationError: If value contains dangerous characters.
    """
    is_dangerous, reason = _contains_dangerous_chars(value)
    if is_dangerous:
        raise AgentSandboxValidationError(
            f"Invalid environment variable value for {key!r}: {reason}"
        )


def _validate_path(path: Path, name: str) -> None:
    """Validate path is safe for protobuf config interpolation.

    Args:
        path: Path to validate.
        name: Human-readable name for error messages.

    Raises:
        AgentSandboxValidationError: If path contains dangerous characters or traversal.
    """
    path_str = str(path)

    # Check for null bytes and control characters
    is_dangerous, reason = _contains_dangerous_chars(path_str)
    if is_dangerous:
        raise AgentSandboxValidationError(f"Invalid {name} path: {reason}")

    # Check for path traversal attempts
    # Resolve to absolute and check it doesn't escape expected boundaries
    try:
        path.resolve()
    except (OSError, ValueError) as e:
        raise AgentSandboxValidationError(
            f"Invalid {name} path: failed to resolve - {e}"
        ) from e

    # Characters that could break protobuf text format parsing
    dangerous_chars = {'"', "'", "\n", "\r", "\\", "{", "}"}
    found_chars = [c for c in dangerous_chars if c in path_str]
    if found_chars:
        raise AgentSandboxValidationError(
            f"Invalid {name} path: contains dangerous characters {found_chars!r}"
        )

    # Reject raw ".." components even before resolution (defense in depth)
    path_parts = path_str.split("/")
    if ".." in path_parts:
        raise AgentSandboxValidationError(
            f"Invalid {name} path: contains '..' path traversal component"
        )


def build_agent_nsjail_config(
    rootfs: Path,
    job_dir: Path,
    socket_dir: Path,
    config: AgentSandboxConfig,
    site_packages_dir: Path,
    llm_socket_path: Path | None,
    mcp_socket_path: Path | None = None,
    *,
    mount_control_socket: bool = True,
    control_socket_path: Path | None = None,
    session_home_dir: Path | None = None,
    session_work_dir: Path | None = None,
    network: SandboxNetworkRequest | None = None,
    skills_dir: Path | None = None,
    platform_plugin_dir: Path | None = None,
    otel_socket_path: Path | None = None,
    cgroup_mount: Path | None = None,
) -> str:
    """Build nsjail protobuf config for agent runtime execution.

    Args:
        rootfs: Path to the sandbox rootfs (same as action sandbox).
        job_dir: Directory for job-specific data.
        socket_dir: Directory containing the per-job control socket
            (control.sock) created by the orchestrator.
        config: Agent sandbox configuration.
        site_packages_dir: Path to site-packages with Claude SDK deps.
        llm_socket_path: Optional path to the LLM socket for proxied LLM gateway
            access.
        mcp_socket_path: Optional path to the trusted MCP socket for tool calls.
        mount_control_socket: Whether to mount the per-job control socket into the
            jail. The current shim path does not require this.
        control_socket_path: Optional explicit control socket path. When omitted
            and mount_control_socket is True, defaults to socket_dir/control.sock.
        session_home_dir: Optional host directory mounted as the jailed agent home.
        session_work_dir: Optional host directory mounted as the jailed work dir.
        network: Requested outbound capability. None leaves the private network
            namespace without an outbound backend.
        skills_dir: Optional host path containing staged workspace skills.
        platform_plugin_dir: Optional host path of the worker's shared platform
            skill plugin, mounted read-only.

    Returns:
        nsjail protobuf configuration as a string.

    Raises:
        AgentSandboxValidationError: If any input contains dangerous characters.
    """
    # Import lazily so sandboxed runtime imports of this module do not require
    # the full tracecat.sandbox package to be mounted inside the jail.
    from tracecat.sandbox.networking import resolve_sandbox_network_plan
    from tracecat.sandbox.seccomp import build_untrusted_seccomp_policy
    from tracecat.sandbox.types import nsjail_rlimit_as

    if cgroup_mount is not None:
        _validate_path(cgroup_mount, "cgroup_mount")
    # Validate inputs to prevent injection into protobuf config
    _validate_path(rootfs, "rootfs")
    _validate_path(job_dir, "job_dir")
    uv_state_dir = job_uv_state_dir(job_dir)
    _validate_path(uv_state_dir, "uv_state_dir")
    _validate_path(socket_dir, "socket_dir")
    _validate_path(site_packages_dir, "site_packages_dir")
    if llm_socket_path is not None:
        _validate_path(llm_socket_path, "llm_socket_path")
    if mcp_socket_path is not None:
        _validate_path(mcp_socket_path, "mcp_socket_path")
    if otel_socket_path is not None:
        _validate_path(otel_socket_path, "otel_socket_path")
    if skills_dir is not None:
        _validate_path(skills_dir, "skills_dir")
    if platform_plugin_dir is not None:
        _validate_path(platform_plugin_dir, "platform_plugin_dir")

    # Derive control socket path from socket_dir using well-known name when enabled.
    resolved_control_socket_path: Path | None
    if mount_control_socket:
        resolved_control_socket_path = control_socket_path or (
            socket_dir / CONTROL_SOCKET_NAME
        )
    else:
        resolved_control_socket_path = None
    if resolved_control_socket_path is not None:
        _validate_path(resolved_control_socket_path, "control_socket_path")
    if session_home_dir is not None:
        _validate_path(session_home_dir, "session_home_dir")
    if session_work_dir is not None:
        _validate_path(session_work_dir, "session_work_dir")
    claude_sdk_package_dir = site_packages_dir / "claude_agent_sdk"
    _validate_path(claude_sdk_package_dir, "claude_sdk_package_dir")
    # JAILED_LLM_SOCKET_PATH is a constant, no validation needed.

    network_plan = resolve_sandbox_network_plan(socket_dir, network)

    # Network behavior:
    # - always isolate the network namespace and its private loopback
    # - internet enabled: NSTUN applies the deployment-owned outbound policy
    # - internet disabled: no user_net backend and no route out
    lines = [
        'name: "agent_sandbox"',
        "mode: ONCE",
        'hostname: "agent"',
        "keep_env: false",
        "",
        "# Namespace isolation",
        "clone_newnet: true",
        "clone_newuser: true",
        "clone_newns: true",
        "clone_newpid: true",
        "clone_newipc: true",
        "clone_newuts: true",
        "",
        "# UID/GID mapping - map container user to sandbox user",
        f'uidmap {{ inside_id: "1000" outside_id: "{os.getuid()}" count: 1 }}',
        f'gidmap {{ inside_id: "1000" outside_id: "{os.getgid()}" count: 1 }}',
        "",
        "# Syscall filtering",
        f'seccomp_string: "{build_untrusted_seccomp_policy()}"',
        "",
        "# Rootfs mounts - read-only base system (same rootfs as action sandbox)",
        f'mount {{ src: "{rootfs}/usr" dst: "/usr" is_bind: true rw: false }}',
        f'mount {{ src: "{rootfs}/lib" dst: "/lib" is_bind: true rw: false }}',
        f'mount {{ src: "{rootfs}/bin" dst: "/bin" is_bind: true rw: false }}',
        f'mount {{ src: "{rootfs}/etc" dst: "/etc" is_bind: true rw: false }}',
    ]

    lines.extend(network_plan.user_net_lines)

    # Optional mounts - only include if the directories exist in rootfs
    lib64_path = rootfs / "lib64"
    if lib64_path.exists():
        lines.append(
            f'mount {{ src: "{lib64_path}" dst: "/lib64" is_bind: true rw: false }}'
        )

    sbin_path = rootfs / "sbin"
    if sbin_path.exists():
        lines.append(
            f'mount {{ src: "{sbin_path}" dst: "/sbin" is_bind: true rw: false }}'
        )

    lines.extend(network_plan.dns_mount_lines)

    # NOTE: bind mounts expose their host-side source paths (rootfs, job
    # directory, and socket paths) via /proc/self/mountinfo inside the jail.
    # This is inherent to bind-mount sandboxes and is accepted: mount sources
    # reveal filesystem layout but grant no access beyond the read-only
    # rootfs and explicitly mounted directories.

    # Fresh procfs avoids leaking executor-container process metadata. Docker
    # runtimes must run these containers with systempaths=unconfined; otherwise
    # masked proc entries like /proc/kcore prevent nested procfs mounts.
    lines.extend(
        [
            "",
            "# /proc - fresh read-only procfs scoped to the jail PID namespace",
            'mount { dst: "/proc" fstype: "proc" rw: false }',
            "",
            "# /dev essentials",
            'mount { src: "/dev/null" dst: "/dev/null" is_bind: true rw: true }',
            'mount { src: "/dev/urandom" dst: "/dev/urandom" is_bind: true rw: false }',
            'mount { src: "/dev/random" dst: "/dev/random" is_bind: true rw: false }',
            'mount { src: "/dev/zero" dst: "/dev/zero" is_bind: true rw: false }',
            "",
            "# Temporary filesystems",
            'mount { dst: "/tmp" fstype: "tmpfs" rw: true options: "size=256M" }',
            "",
            "# Tracecat job mountpoint namespace",
            "# The tmpfs only backs files placed directly under this directory;",
            "# job data and its UV-managed state are separate host bind mounts.",
            f'mount {{ dst: "{AGENT_RUNTIME_DIR}" fstype: "tmpfs" rw: true options: "size=1M" }}',
            f'mount {{ src: "{job_dir}" dst: "{JAILED_AGENT_JOB_DIR}" is_bind: true rw: false }}',
            f'mount {{ src: "{uv_state_dir}" dst: "{JAILED_AGENT_UV_STATE_DIR}" is_bind: true rw: true }}',
        ]
    )
    lines.extend(
        [
            "",
            "# Standalone shim: mount only the Claude SDK package tree",
            "# so the jailed Claude binary can execute without exposing the",
            "# entire host site-packages directory.",
            'mount { dst: "/site-packages" fstype: "tmpfs" rw: false options: "size=1M" }',
            f'mount {{ src: "{claude_sdk_package_dir}" dst: "/site-packages/claude_agent_sdk" is_bind: true rw: false }}',
        ]
    )

    if resolved_control_socket_path is not None:
        lines.extend(
            [
                "",
                "# Per-job control socket",
                f'mount {{ src: "{resolved_control_socket_path}" dst: "{JAILED_CONTROL_SOCKET_PATH}" is_bind: true rw: false }}',
            ]
        )

    if llm_socket_path is not None:
        lines.extend(
            [
                "",
                "# Per-job LLM socket (proxied to LLM gateway on host)",
                f'mount {{ src: "{llm_socket_path}" dst: "{JAILED_LLM_SOCKET_PATH}" is_bind: true rw: false }}',
            ]
        )

    if otel_socket_path is not None:
        lines.extend(
            [
                "",
                "# Per-job OTel relay socket (forwarded to tenant collector on host)",
                f'mount {{ src: "{otel_socket_path}" dst: "{JAILED_OTEL_SOCKET_PATH}" is_bind: true rw: false }}',
            ]
        )

    if mcp_socket_path is not None:
        lines.extend(
            [
                "",
                "# Trusted MCP socket (proxied to the agent runtime over localhost)",
                f'mount {{ src: "{mcp_socket_path}" dst: "{TRUSTED_MCP_SOCKET_PATH}" is_bind: true rw: false }}',
            ]
        )

    if session_work_dir is not None:
        lines.extend(
            [
                "",
                "# Stable agent work dir shared across jailed turns",
                f'mount {{ src: "{session_work_dir}" dst: "{JAILED_AGENT_WORK_DIR}" is_bind: true rw: true }}',
            ]
        )
    else:
        lines.extend(
            [
                "",
                "# Ephemeral agent work dir",
                f'mount {{ dst: "{JAILED_AGENT_WORK_DIR}" fstype: "tmpfs" rw: true options: "size=256M" }}',
            ]
        )

    if session_home_dir is not None:
        lines.extend(
            [
                "",
                "# Stable agent home shared across jailed turns",
                f'mount {{ src: "{session_home_dir}" dst: "{JAILED_AGENT_HOME_DIR}" is_bind: true rw: true }}',
            ]
        )
    else:
        lines.extend(
            [
                "",
                "# Ephemeral agent home",
                f'mount {{ dst: "{JAILED_AGENT_HOME_DIR}" fstype: "tmpfs" rw: true options: "size=64M" }}',
            ]
        )

    if skills_dir is not None:
        if session_home_dir is not None:
            lines.extend(
                [
                    "",
                    "# Workspace skills for the Claude Code Skill tool",
                    f'mount {{ src: "{skills_dir}" dst: "{JAILED_AGENT_HOME_DIR}/.claude/skills" is_bind: true rw: false }}',
                ]
            )
        else:
            lines.extend(
                [
                    "",
                    "# Workspace skills for the Claude Code Skill tool",
                    'mount { dst: "/home/agent/.claude" fstype: "tmpfs" rw: true options: "size=64M" }',
                    f'mount {{ src: "{skills_dir}" dst: "/home/agent/.claude/skills" is_bind: true rw: false }}',
                ]
            )

    if platform_plugin_dir is not None:
        lines.extend(
            [
                "",
                "# Worker-shared platform skill plugin (read-only; reused across runs)",
                f'mount {{ src: "{platform_plugin_dir}" dst: "{JAILED_PLATFORM_SKILL_PLUGIN_DIR}" is_bind: true rw: false }}',
            ]
        )

    # Resource limits
    lines.extend(
        [
            "",
            "# Resource limits",
            nsjail_rlimit_as(
                config.resources.address_space_limit_mb(
                    cgroup_memory_limit=cgroup_mount is not None
                )
            ),
            f"rlimit_cpu: {config.resources.cpu_seconds}",
            f"rlimit_fsize: {config.resources.max_file_size_mb}",
            f"rlimit_nofile: {config.resources.max_open_files}",
            f"rlimit_nproc: {config.resources.max_processes}",
            f"time_limit: {config.resources.timeout_seconds}",
        ]
    )
    if cgroup_mount is not None:
        lines.extend(
            [
                "use_cgroupv2: true",
                f'cgroupv2_mount: "{cgroup_mount}"',
                f"cgroup_mem_max: {config.resources.memory_mb * 1024 * 1024}",
                "cgroup_mem_swap_max: 0",
            ]
        )

    # Execution settings.
    lines.extend(
        [
            "",
            f'cwd: "{JAILED_AGENT_JOB_DIR}"',
            "# Execution - standalone shim script",
            # The shim is stdlib-only. Isolated mode (-I -S) keeps PYTHONPATH and
            # the persistent home's user site-packages from running code before
            # its process cap; -B and -u replace the PYTHON* variables -I ignores.
            f'exec_bin {{ path: "/usr/local/bin/python3" arg: "-I" arg: "-S" arg: "-B" arg: "-u" arg: "{JAILED_SHIM_ENTRYPOINT_PATH}" }}',
        ]
    )

    return "\n".join(lines)


def build_agent_env_map(config: AgentSandboxConfig) -> dict[str, str]:
    """Construct a sanitized environment for the nsjail agent process.

    Args:
        config: Agent sandbox configuration.

    Returns:
        Dictionary of environment variables to pass to nsjail.

    Raises:
        AgentSandboxValidationError: If any env var key or value is invalid.
    """
    env_map: dict[str, str] = {**AGENT_SANDBOX_BASE_ENV}
    # Enforce the process cap inside the jail: nsjail cannot apply
    # rlimit_nproc under clone_newuser, so the trusted shim applies this
    # injected value before starting the Claude runtime.
    env_map["TRACECAT__SANDBOX_RLIMIT_NPROC"] = str(config.resources.max_processes)
    if value := os.environ.get("TRACECAT__LITELLM_BASE_URL"):
        env_map["TRACECAT__LITELLM_BASE_URL"] = value

    for key, value in config.env_vars.items():
        _validate_env_key(key)
        _validate_env_value(key, value)
        if is_loader_env_var(key):
            raise AgentSandboxValidationError(LOADER_ENV_VAR_ERROR)
        if key in AGENT_SANDBOX_BASE_ENV or key in AGENT_RUNTIME_PROTECTED_ENV_VARS:
            raise AgentSandboxValidationError(
                f"Cannot override protected env var: {key}"
            )
        env_map[key] = value

    return env_map
