"""nsjail executor for sandboxed Python execution."""

import functools
import importlib.util
import itertools
import os
import re
import signal
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from opentelemetry.trace import Span

from tracecat.concurrency import (
    get_blocking_io_executor,
    run_blocking_rejoin_on_cancel,
)
from tracecat.config import (
    TRACECAT__EXECUTOR_PAYLOAD_MAX_SIZE_BYTES,
    TRACECAT__SANDBOX_ADDRESS_SPACE_MB,
    TRACECAT__SANDBOX_CACHE_DIR,
    TRACECAT__SANDBOX_DEFAULT_MEMORY_MB,
    TRACECAT__SANDBOX_NSJAIL_PATH,
    TRACECAT__SANDBOX_PYPI_EXTRA_INDEX_URLS,
    TRACECAT__SANDBOX_PYPI_INDEX_URL,
    TRACECAT__SANDBOX_ROOTFS_PATH,
)
from tracecat.logger import logger
from tracecat.observability.otel import platform_span, record_platform_span
from tracecat.process_env import LOADER_ENV_VAR_ERROR, is_loader_env_var
from tracecat.sandbox.exceptions import (
    SandboxValidationError,
)
from tracecat.sandbox.networking import resolve_sandbox_network_plan
from tracecat.sandbox.nsjail_protocol import NsjailCompletedProcess, invoke_nsjail
from tracecat.sandbox.result_envelope import (
    ResultEnvelopeOutcome,
    decode_result_envelope,
)
from tracecat.sandbox.seccomp import build_untrusted_seccomp_policy
from tracecat.sandbox.types import (
    ResourceLimits,
    RunnerPhaseMarks,
    SandboxConfig,
    SandboxErrorCode,
    SandboxNetworkPurpose,
    SandboxNetworkRequest,
    SandboxResult,
    nsjail_rlimit_as,
)

RUN_PYTHON_ACTION_GATEWAY_SOCKET = Path("/var/run/tracecat/action-gateway.sock")
"""Path visible inside run_python nsjail for executor-owned SDK calls."""


@dataclass
class ActionSandboxConfig:
    """Configuration for action sandbox execution (untrusted mode only).

    All sandbox execution is untrusted - DB credentials are never passed.
    Secrets and variables must be pre-resolved before sandbox execution.

    Attributes:
        registry_paths: List of directories containing extracted registry tarballs.
            Mounted at /packages/0, /packages/1, etc. in deterministic order.
        tracecat_app_dir: Directory containing tracecat package (not mounted in untrusted mode).
        site_packages_dir: Directory containing Python site-packages (not mounted in untrusted mode).
        env_vars: Environment variables to inject (SDK context, NOT DB credentials).
        action_gateway_socket: Optional host-side action gateway Unix socket to bind
            into the sandbox for SDK calls.
        action_gateway_socket_mount_path: Socket path visible inside the sandbox.
        network: Requested outbound capability. None disables networking.
        resources: Resource limits for the sandbox.
        timeout_seconds: Maximum execution time in seconds.
        use_baked_runner: Execute the precompiled minimal_runner.pyc baked into
            the sandbox rootfs instead of copying minimal_runner.py into /work.
    """

    registry_paths: list[Path]
    tracecat_app_dir: Path
    site_packages_dir: Path | None = None
    env_vars: dict[str, str] = field(default_factory=dict)
    action_gateway_socket: Path | None = None
    action_gateway_socket_mount_path: Path = Path(
        "/var/run/tracecat/action-gateway.sock"
    )
    network: SandboxNetworkRequest | None = field(
        default_factory=lambda: SandboxNetworkRequest(SandboxNetworkPurpose.ACTION)
    )
    resources: ResourceLimits = field(default_factory=ResourceLimits)
    timeout_seconds: float = 300
    use_baked_runner: bool = False


# Valid environment variable name pattern (POSIX compliant)
_ENV_VAR_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Valid cache key pattern (SHA256 hex string)
_CACHE_KEY_PATTERN = re.compile(r"^[a-f0-9]+$")

# Minimal base environment for sandboxed processes
SANDBOX_BASE_ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/tmp",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUNBUFFERED": "1",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
}

SANDBOX_PROTECTED_ENV_VARS = frozenset({"TRACECAT__SANDBOX_RLIMIT_NPROC"})
"""Host-injected sandbox environment variables users cannot override.

Loader variables (``is_loader_env_var``) are also refused: the env map becomes
nsjail's own process environment before any jail exists.
"""

_NSJAIL_HINT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\bCLONE_NEWUSER\b|clone_newuser", re.IGNORECASE),
        "User namespaces appear to be unavailable. Ensure USERNS is enabled on the host "
        "(e.g., sysctls like kernel.unprivileged_userns_clone and user.max_user_namespaces).",
    ),
    (
        re.compile(r"\bOperation not permitted\b|\bEPERM\b", re.IGNORECASE),
        "nsjail was denied a required operation (often mount/namespace). In containers, ensure "
        "CAP_SYS_ADMIN is present and seccomp/AppArmor/SELinux policies allow mounts "
        "(Docker commonly needs SYS_ADMIN + seccomp:unconfined; some hosts also need AppArmor unconfined).",
    ),
    (
        re.compile(r"/dev/net/tun|TUN|tun", re.IGNORECASE),
        "NSTUN userspace networking requires /dev/net/tun. Ensure the container/pod "
        "has the TUN device available.",
    ),
]


def _nsjail_log_tail(completed: NsjailCompletedProcess) -> str:
    """NsJail's own log tail; the workload cannot write to it."""
    return completed.nsjail_log[-2000:].decode("utf-8", errors="replace")


def _nsjail_failure_hint(completed: NsjailCompletedProcess) -> str | None:
    # A drain kill is not a host misconfiguration; NSTUN lines would match "tun".
    if completed.nsjail_signaled:
        return None
    diagnostics = (completed.nsjail_log + completed.stderr).decode(
        "utf-8", errors="replace"
    )
    for pattern, hint in _NSJAIL_HINT_PATTERNS:
        if pattern.search(diagnostics):
            return hint
    return None


_NSJAIL_LAUNCH_FAILURE_EXIT_CODE = 0xFF
_NSJAIL_POLICY_VIOLATION_EXIT_CODES = {128 + signal.SIGSYS}
_NSJAIL_SIGKILL_EXIT_CODE = 128 + signal.SIGKILL
# SIGABRT (134) is deliberately absent. A Python workload reports allocation
# failure in-band as MemoryError, which the wrapper and minimal runner turn
# into a structured ``resource_limit_exceeded`` envelope code. A SIGABRT from
# Python has other structural causes (os.abort(), native assertion failures,
# glibc heap-corruption checks), and the exit code alone cannot separate them
# without inspecting stderr text, which this codebase forbids.
_NSJAIL_RESOURCE_LIMIT_EXIT_CODES = {
    _NSJAIL_SIGKILL_EXIT_CODE,
    128 + signal.SIGXCPU,
    128 + signal.SIGXFSZ,
}
_WORKLOAD_LAUNCHER_REL_PATH = Path("usr/local/bin/tracecat-workload-launcher")
_WORKLOAD_LAUNCHER_JAIL_PATH = "/usr/local/bin/tracecat-workload-launcher"
_WORKLOAD_LAUNCHER_NAME = ".tracecat-workload-launcher.py"
_WORKLOAD_STARTED_MARKER = b"\x00tracecat-workload-started\x00"
_BAKED_MINIMAL_RUNNER_REL_PATH = Path("usr/local/lib/tracecat/minimal_runner.pyc")
_BAKED_MINIMAL_RUNNER_JAIL_PATH = "/usr/local/lib/tracecat/minimal_runner.pyc"
_PYC_HEADER_SIZE = 16
_PYC_HASH_BASED_BIT = 0b01
_FAILURE_STDERR_TAIL_CHARS = 8192
_NSJAIL_LOG_LINE_PATTERN = re.compile(r"^\[[A-Z]\]\[")


def python_path_mount(index: int) -> str:
    """Return the jail path where ``SandboxConfig.python_path_dirs[index]`` is mounted."""
    return f"/pythonpath/{index}"


def workload_stderr_tail(stderr: str, *, limit: int) -> str:
    """Return the trailing workload-authored stderr with nsjail log lines removed.

    NsJail writes host-path log lines to stderr only before ``log_fd`` takes
    effect; the workload's own output is what a caller debugging a crash needs.
    """
    lines = [
        line for line in stderr.splitlines() if not _NSJAIL_LOG_LINE_PATTERN.match(line)
    ]
    text = "\n".join(lines).strip()
    return text[-limit:]


_WORKLOAD_LAUNCHER_SCRIPT = f"""\
import os
import resource
import sys

# Authoritative in-jail process cap: the trusted launcher enforces the
# host-injected RLIMIT_NPROC BEFORE the workload-started marker exists, so a
# guard failure classifies as infrastructure failure, not a workload fault.
# Lowering the hard limit is irreversible for the unprivileged workload, so
# enforcement here cannot be undone by jailed code. The jail starts this
# launcher with -I -S, so no PYTHONPATH or site-packages module (sitecustomize,
# a shadowing resource.py) runs before the cap; the exec'd workload gets the
# full environment, PYTHONPATH included.
_guard_raw = os.environ.get("TRACECAT__SANDBOX_RLIMIT_NPROC")
if _guard_raw:
    try:
        _limit = int(_guard_raw)
        if _limit <= 0:
            raise ValueError(f"non-positive cap: {{_limit}}")
        _soft, _hard = resource.getrlimit(resource.RLIMIT_NPROC)
        if not (_hard != resource.RLIM_INFINITY and 0 < _hard <= _limit):
            resource.setrlimit(resource.RLIMIT_NPROC, (_limit, _limit))
    except (ValueError, OSError, OverflowError):
        os._exit({_NSJAIL_LAUNCH_FAILURE_EXIT_CODE})

os.write(2, {_WORKLOAD_STARTED_MARKER!r})
os.execv("/usr/local/bin/python3", ["/usr/local/bin/python3", sys.argv[1]])
"""


@functools.lru_cache(maxsize=32)
def _has_native_workload_launcher(rootfs: Path) -> bool:
    """Return whether the native C++ launcher is executable in ``rootfs``.

    Cached per rootfs path so each sandbox invocation avoids an extra stat,
    and logs one warning when falling back to the Python launcher (for example
    when running new executor code against an older local dev rootfs).
    """
    launcher = rootfs / _WORKLOAD_LAUNCHER_REL_PATH
    if launcher.is_file() and os.access(launcher, os.X_OK):
        return True
    logger.warning(
        "Native sandbox workload launcher not found; falling back to Python launcher",
        launcher_path=str(launcher),
    )
    return False


@functools.lru_cache(maxsize=32)
def has_valid_baked_minimal_runner(rootfs: Path, source_path: Path) -> bool:
    """Return whether ``rootfs`` holds a baked ``minimal_runner.pyc`` matching ``source_path``.

    Verifies the 16-byte PEP 552 checked-hash header (Python magic number,
    hash-based flag bit, and 64-bit source hash) once per ``(rootfs, source_path)``
    pair. On any mismatch or missing file (for example local dev bind mounts or
    an older rootfs), logs one warning so callers fall back to copying ``minimal_runner.py``.
    """
    baked_pyc = rootfs / _BAKED_MINIMAL_RUNNER_REL_PATH
    if not baked_pyc.is_file():
        logger.warning(
            "Baked precompiled minimal runner not found; falling back to minimal_runner.py",
            baked_path=str(baked_pyc),
        )
        return False

    try:
        with baked_pyc.open("rb") as pyc_file:
            header = pyc_file.read(_PYC_HEADER_SIZE)
        source_bytes = source_path.read_bytes()
    except OSError as exc:
        logger.warning(
            "Failed to inspect baked precompiled minimal runner; falling back to minimal_runner.py",
            baked_path=str(baked_pyc),
            error=str(exc),
        )
        return False

    if len(header) != _PYC_HEADER_SIZE:
        logger.warning(
            "Baked precompiled minimal runner has a truncated header; falling back to minimal_runner.py",
            baked_path=str(baked_pyc),
            header_len=len(header),
        )
        return False

    if header[:4] != importlib.util.MAGIC_NUMBER:
        logger.warning(
            "Baked precompiled minimal runner magic number mismatch; falling back to minimal_runner.py",
            baked_path=str(baked_pyc),
            baked_magic=header[:4].hex(),
            expected_magic=importlib.util.MAGIC_NUMBER.hex(),
        )
        return False

    flags = struct.unpack("<I", header[4:8])[0]
    if not (flags & _PYC_HASH_BASED_BIT):
        logger.warning(
            "Baked precompiled minimal runner is not hash-based; falling back to minimal_runner.py",
            baked_path=str(baked_pyc),
            flags=flags,
        )
        return False

    expected_hash = importlib.util.source_hash(source_bytes)
    if header[8:16] != expected_hash:
        logger.warning(
            "Baked precompiled minimal runner source hash mismatch; falling back to minimal_runner.py",
            baked_path=str(baked_pyc),
            baked_hash=header[8:16].hex(),
            expected_hash=expected_hash.hex(),
        )
        return False

    return True


# Phases between consecutive bounds of spawn, the runner's marks and exit.
# "finish" runs from the action returning until the host has collected the
# exited jail: result serialization and write, interpreter shutdown, jail
# teardown, and the host's exit detection (see NsjailCompletedProcess).
_RUNNER_PHASE_SPAN_NAMES = (
    "tracecat.action.runner.startup",
    "tracecat.action.runner.load_input",
    "tracecat.action.runner.import",
    "tracecat.action.runner.call",
    "tracecat.action.runner.finish",
)


def _record_runner_phase_spans(
    parent: Span | None,
    marks: RunnerPhaseMarks | None,
    completed: NsjailCompletedProcess,
) -> None:
    """Break the jailed process span into the phases its runner reported.

    The marks come from jailed code, so a set that runs backwards or leaves
    the host-measured process window is dropped whole. A phase is recorded
    only when the runner reached both of its bounds, and every span says its
    timing came from the runner rather than from the host.
    """
    if (
        parent is None
        or marks is None
        or completed.spawned_ns is None
        or completed.exited_ns is None
    ):
        return
    bounds = (
        completed.spawned_ns,
        marks.main,
        marks.input_loaded,
        marks.imported,
        marks.called,
        completed.exited_ns,
    )
    reached = [bound for bound in bounds if bound is not None]
    if any(later < earlier for earlier, later in itertools.pairwise(reached)):
        return
    for name, (start, end) in zip(
        _RUNNER_PHASE_SPAN_NAMES, itertools.pairwise(bounds), strict=True
    ):
        if start is not None and end is not None:
            record_platform_span(
                name,
                parent=parent,
                start_time_ns=start,
                end_time_ns=end,
                attributes={"tracecat.timing.source": "runner"},
            )


def _usable_result(
    outcome: ResultEnvelopeOutcome | None,
    completed: NsjailCompletedProcess,
) -> SandboxResult | None:
    """Return the decoded result, discarding any invalid envelope under a drain kill."""
    if outcome is None:
        return None
    if (
        not outcome.valid_envelope
        and completed.returncode == _NSJAIL_SIGKILL_EXIT_CODE
        and completed.nsjail_signaled
    ):
        return None
    return outcome.result


def _classify_missing_nsjail_result(
    returncode: int | None,
    *,
    result_file_exists: bool,
    workload_started: bool,
    nsjail_signaled: bool,
) -> SandboxErrorCode:
    """Classify an NsJail exit that did not produce a usable result.

    NsJail uses ``255`` when it cannot launch its child, but also forwards a
    child's normal ``255`` exit. Before execing the workload, an executor-owned
    launcher writes a binary marker to the captured stderr pipe. The workload
    cannot erase that invocation-scoped evidence after it starts.

    Decision matrix:
    - ``None`` or a negative parent return code: infrastructure failure.
    - ``255`` without a start marker or result file: infrastructure failure.
    - ``255`` with a start marker or result file: workload failure.
    - ``137`` after NsJail itself caught a fatal signal, as when a node
      shutdown stops the pod: infrastructure failure.
    - Child policy/resource signals: policy or resource failure, respectively.
    - Every other missing-result exit: workload failure.
    """
    if returncode is None or returncode < 0:
        return SandboxErrorCode.INFRASTRUCTURE_FAILURE
    if (
        returncode == _NSJAIL_LAUNCH_FAILURE_EXIT_CODE
        and not workload_started
        and not result_file_exists
    ):
        return SandboxErrorCode.INFRASTRUCTURE_FAILURE
    if returncode in _NSJAIL_POLICY_VIOLATION_EXIT_CODES:
        return SandboxErrorCode.POLICY_VIOLATION
    if returncode == _NSJAIL_SIGKILL_EXIT_CODE and nsjail_signaled:
        return SandboxErrorCode.INFRASTRUCTURE_FAILURE
    if returncode in _NSJAIL_RESOURCE_LIMIT_EXIT_CODES:
        return SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED
    return SandboxErrorCode.WORKLOAD_FAILURE


def _missing_nsjail_result_message(
    error_code: SandboxErrorCode,
    completed: NsjailCompletedProcess,
) -> str:
    """Return a safe message for an NsJail run without a usable result."""
    match error_code:
        case SandboxErrorCode.INFRASTRUCTURE_FAILURE:
            if completed.nsjail_signaled:
                return "Sandbox host stopped before the workload finished"
            message = "Sandbox infrastructure failed before producing a result"
            if hint := _nsjail_failure_hint(completed):
                return f"{message}. {hint}"
            return message
        case SandboxErrorCode.POLICY_VIOLATION:
            return "Sandbox policy blocked the workload"
        case SandboxErrorCode.RESOURCE_LIMIT_EXCEEDED:
            return "Sandbox workload exceeded a resource limit"
        case (
            SandboxErrorCode.WORKLOAD_FAILURE
            | SandboxErrorCode.TIMEOUT
            | SandboxErrorCode.PLATFORM_GATEWAY_UNAVAILABLE
        ):
            return "Sandbox workload exited without producing a result"


def _validate_env_key(key: str) -> None:
    """Validate environment variable key is safe for protobuf config.

    Args:
        key: Environment variable name to validate.

    Raises:
        SandboxValidationError: If key contains invalid characters.
    """
    if not _ENV_VAR_KEY_PATTERN.match(key):
        raise SandboxValidationError(
            f"Invalid environment variable key: {key!r}. "
            "Keys must match pattern [A-Za-z_][A-Za-z0-9_]*"
        )


def _validate_path(path: Path, name: str) -> None:
    """Validate path is safe for protobuf config interpolation.

    Args:
        path: Path to validate.
        name: Human-readable name for error messages.

    Raises:
        SandboxValidationError: If path contains dangerous characters.
    """
    path_str = str(path)
    # Characters that could break protobuf text format parsing
    dangerous_chars = {'"', "'", "\n", "\r", "\\", "{", "}"}
    found_chars = [c for c in dangerous_chars if c in path_str]
    if found_chars:
        raise SandboxValidationError(
            f"Invalid {name} path: contains dangerous characters {found_chars!r}"
        )


def _validate_cache_key(cache_key: str) -> None:
    """Validate cache key is a safe hex string.

    Args:
        cache_key: Cache key to validate (expected to be SHA256 hex).

    Raises:
        SandboxValidationError: If cache key is not a valid hex string.
    """
    if not _CACHE_KEY_PATTERN.match(cache_key):
        raise SandboxValidationError(
            f"Invalid cache_key: {cache_key!r}. Must be a lowercase hex string."
        )


class NsjailExecutor:
    """Low-level nsjail invocation for sandboxed Python execution.

    Handles the execution of Python scripts inside an nsjail sandbox with:
    - Namespace isolation (PID, network, mount, IPC, UTS)
    - Resource limits (memory, CPU, file size, processes)
    - Read-only rootfs with specific writable mounts
    - Configurable network access
    """

    def __init__(
        self,
        nsjail_path: str = TRACECAT__SANDBOX_NSJAIL_PATH,
        rootfs_path: str = TRACECAT__SANDBOX_ROOTFS_PATH,
        cache_dir: str = TRACECAT__SANDBOX_CACHE_DIR,
        cgroup_mount: Path | None = None,
    ):
        self.nsjail_path = Path(nsjail_path)
        self.rootfs = Path(rootfs_path)
        self.cache_dir = Path(cache_dir)
        self.cgroup_mount = cgroup_mount
        self.package_cache = self.cache_dir / "packages"

    def _launcher_exec_line(self, script_path: str) -> str:
        """Build the nsjail exec_bin line for either the native or Python launcher."""
        if _has_native_workload_launcher(self.rootfs):
            return (
                f'exec_bin {{ path: "{_WORKLOAD_LAUNCHER_JAIL_PATH}" '
                f'arg: "{script_path}" }}'
            )
        launcher_path = f"/work/{_WORKLOAD_LAUNCHER_NAME}"
        return (
            f'exec_bin {{ path: "/usr/local/bin/python3" arg: "-I" arg: "-S" '
            f'arg: "-B" arg: "-u" arg: "{launcher_path}" arg: "{script_path}" }}'
        )

    def _launcher_invocation_files(self) -> tuple[str | None, str | None]:
        """Return per-job Python launcher files only when the native binary is absent."""
        if _has_native_workload_launcher(self.rootfs):
            return None, None
        return _WORKLOAD_LAUNCHER_NAME, _WORKLOAD_LAUNCHER_SCRIPT

    def _build_config(
        self,
        job_dir: Path,
        phase: Literal["install", "execute"],
        config: SandboxConfig,
        cache_key: str | None = None,
        script_name: str = "wrapper.py",
    ) -> str:
        """Build nsjail protobuf config.

        Args:
            job_dir: Directory containing the job files.
            phase: Either "install" (package installation) or "execute" (script execution).
            config: Sandbox configuration.
            cache_key: Cache key for package lookup.
            script_name: Name of the script to execute (for execute phase).

        Returns:
            nsjail protobuf configuration as a string.

        Raises:
            SandboxValidationError: If any input contains dangerous characters.
        """
        # Validate inputs to prevent injection into protobuf config
        _validate_path(job_dir, "job_dir")
        _validate_path(self.rootfs, "rootfs")
        if self.cgroup_mount is not None:
            _validate_path(self.cgroup_mount, "cgroup_mount")
        for i, python_path_dir in enumerate(config.python_path_dirs):
            _validate_path(python_path_dir, f"python_path_dir_{i}")
        for i, bind_mount in enumerate(config.bind_mounts):
            _validate_path(bind_mount.source, f"bind_mount_source_{i}")
            _validate_path(bind_mount.destination, f"bind_mount_destination_{i}")
            if not bind_mount.destination.is_absolute():
                raise SandboxValidationError(
                    f"Sandbox bind mount destination must be absolute: "
                    f"{bind_mount.destination}"
                )
            if not bind_mount.source.exists():
                raise SandboxValidationError(
                    f"Sandbox bind mount source does not exist: {bind_mount.source}"
                )
        if cache_key:
            _validate_cache_key(cache_key)
        if config.action_gateway_socket is not None:
            _validate_path(config.action_gateway_socket, "action_gateway_socket")

        network_plan = resolve_sandbox_network_plan(job_dir, config.network)

        # Network behavior:
        # - always isolate the network namespace and its private loopback
        # - network enabled: NSTUN applies the trusted outbound policy
        # - network disabled: no user_net backend and no route out
        lines = [
            'name: "python_sandbox"',
            "mode: ONCE",
            'hostname: "sandbox"',
            "keep_env: false",
            "",
            "# Namespace isolation",
            "clone_newnet: true",
            "clone_newuser: true",
            "clone_newns: true",
            "clone_newpid: true",
            "clone_newipc: true",
            "clone_newuts: true",
        ]

        lines.extend(network_plan.user_net_lines)

        lines.extend(
            [
                "",
                "# UID/GID mapping - map container user to current user",
                f'uidmap {{ inside_id: "1000" outside_id: "{os.getuid()}" count: 1 }}',
                f'gidmap {{ inside_id: "1000" outside_id: "{os.getgid()}" count: 1 }}',
                "",
                "# Syscall filtering",
                f'seccomp_string: "{build_untrusted_seccomp_policy()}"',
                "",
                "# Rootfs mounts - read-only base system",
                f'mount {{ src: "{self.rootfs}/usr" dst: "/usr" is_bind: true rw: false }}',
                f'mount {{ src: "{self.rootfs}/lib" dst: "/lib" is_bind: true rw: false }}',
                f'mount {{ src: "{self.rootfs}/bin" dst: "/bin" is_bind: true rw: false }}',
                f'mount {{ src: "{self.rootfs}/etc" dst: "/etc" is_bind: true rw: false }}',
            ]
        )

        # Optional mounts - only include if the directories exist in rootfs
        lib64_path = self.rootfs / "lib64"
        if lib64_path.exists():
            lines.append(
                f'mount {{ src: "{lib64_path}" dst: "/lib64" is_bind: true rw: false }}'
            )

        sbin_path = self.rootfs / "sbin"
        if sbin_path.exists():
            lines.append(
                f'mount {{ src: "{sbin_path}" dst: "/sbin" is_bind: true rw: false }}'
            )

        lines.extend(network_plan.dns_mount_lines)

        # NOTE: bind mounts expose their host-side source paths (rootfs,
        # cache, and job directories) via /proc/self/mountinfo inside the
        # jail. This is inherent to bind-mount sandboxes and is accepted:
        # mount sources reveal filesystem layout but grant no access beyond
        # the read-only rootfs and explicitly mounted job directories.
        lines.extend(
            [
                "",
                "# /dev essentials",
                'mount { src: "/dev/null" dst: "/dev/null" is_bind: true rw: true }',
                'mount { src: "/dev/urandom" dst: "/dev/urandom" is_bind: true rw: false }',
                'mount { src: "/dev/random" dst: "/dev/random" is_bind: true rw: false }',
                'mount { src: "/dev/zero" dst: "/dev/zero" is_bind: true rw: false }',
                "",
                "# Temporary filesystems",
                'mount { dst: "/tmp" fstype: "tmpfs" rw: true options: "size=256M" }',
                "# Fresh procfs requires Docker systempaths=unconfined for nested nsjail.",
                'mount { dst: "/proc" fstype: "proc" rw: false }',
            ]
        )

        # Phase-specific mounts
        if phase == "install":
            # Keep installer inputs read-only and expose only the package cache as
            # writable. This prevents the sandbox from replacing host-visible
            # paths that are inspected after the jail exits.
            lines.extend(
                [
                    "",
                    "# Install phase mounts - writable cache, read-only inputs",
                    f'mount {{ src: "{job_dir}/cache" dst: "/cache" is_bind: true rw: true }}',
                    f'mount {{ src: "{job_dir}" dst: "/work" is_bind: true rw: false }}',
                ]
            )
        else:
            # Execute phase mounts
            lines.extend(
                [
                    "",
                    "# Execute phase mounts - read-only packages, writable work dir",
                ]
            )
            if cache_key:
                cache_path = self.package_cache / cache_key / "site-packages"
                if cache_path.exists():
                    lines.append(
                        f'mount {{ src: "{cache_path}" dst: "/packages" is_bind: true rw: false }}'
                    )
            for i, python_path_dir in enumerate(config.python_path_dirs):
                if not python_path_dir.exists():
                    continue
                lines.append(
                    f'mount {{ src: "{python_path_dir}" dst: "{python_path_mount(i)}" is_bind: true rw: false }}'
                )
            lines.append(
                f'mount {{ src: "{job_dir}" dst: "/work" is_bind: true rw: true }}'
            )
            if config.action_gateway_socket is not None:
                lines.extend(
                    [
                        "",
                        "# Action Gateway socket for internal Tracecat SDK calls",
                        f'mount {{ src: "{config.action_gateway_socket}" '
                        f'dst: "{RUN_PYTHON_ACTION_GATEWAY_SOCKET}" '
                        "is_bind: true rw: false }",
                    ]
                )

        for bind_mount in config.bind_mounts:
            lines.append(
                f'mount {{ src: "{bind_mount.source}" '
                f'dst: "{bind_mount.destination}" is_bind: true '
                f"rw: {str(bind_mount.writable).lower()} }}"
            )

        # Resource limits
        lines.extend(
            [
                "",
                "# Resource limits",
                nsjail_rlimit_as(
                    config.resources.address_space_limit_mb(
                        cgroup_memory_limit=self.cgroup_mount is not None
                    )
                ),
                f"rlimit_cpu: {config.resources.cpu_seconds}",
                f"rlimit_fsize: {config.resources.max_file_size_mb}",
                f"rlimit_nofile: {config.resources.max_open_files}",
                f"rlimit_nproc: {config.resources.max_processes}",
                f"time_limit: {config.resources.timeout_seconds}",
            ]
        )
        if self.cgroup_mount is not None:
            lines.extend(
                [
                    "use_cgroupv2: true",
                    f'cgroupv2_mount: "{self.cgroup_mount}"',
                    f"cgroup_mem_max: {config.resources.memory_mb * 1024 * 1024}",
                    "cgroup_mem_swap_max: 0",
                ]
            )

        # Launch through the native C++ proof shim baked into the read-only
        # sandbox rootfs when available, falling back to the isolated Python
        # launcher (-I -S -B -u) if the rootfs predates the native binary.
        script_path = f"/work/{script_name}"
        lines.extend(
            [
                "",
                "# Execution",
                'cwd: "/work"',
                self._launcher_exec_line(script_path),
            ]
        )

        return "\n".join(lines)

    def _build_env_map(
        self,
        config: SandboxConfig,
        phase: Literal["install", "execute"],
        cache_key: str | None = None,
    ) -> dict[str, str]:
        """Construct a sanitized environment for the nsjail process."""
        env_map: dict[str, str] = {**SANDBOX_BASE_ENV}
        user_pythonpath = config.env_vars.get("PYTHONPATH")

        # Enforce the process cap inside the jail: nsjail cannot apply
        # rlimit_nproc under clone_newuser, so the trusted phase entrypoint
        # (wrapper for execute, install script for install) applies it via
        # this injected value before untrusted code runs. The install phase
        # needs this too: uv executes the arbitrary build backends of
        # user-selected source dependencies.
        env_map["TRACECAT__SANDBOX_RLIMIT_NPROC"] = str(config.resources.max_processes)

        if phase == "install":
            # Keep uv's mutable cache inside this job's private bind mount. A
            # global writable cache would let one sandbox tamper with another.
            env_map["UV_CACHE_DIR"] = "/cache/uv-cache"
            # Pass PyPI index URLs to uv for package installation
            env_map["UV_INDEX_URL"] = TRACECAT__SANDBOX_PYPI_INDEX_URL
            if TRACECAT__SANDBOX_PYPI_EXTRA_INDEX_URLS:
                env_map["UV_EXTRA_INDEX_URL"] = ",".join(
                    TRACECAT__SANDBOX_PYPI_EXTRA_INDEX_URLS
                )
        else:
            pythonpath_parts = []
            if cache_key:
                cache_path = self.package_cache / cache_key / "site-packages"
                if cache_path.exists():
                    pythonpath_parts.append("/packages")
            for i, python_path_dir in enumerate(config.python_path_dirs):
                if python_path_dir.exists():
                    pythonpath_parts.append(python_path_mount(i))
            if user_pythonpath:
                pythonpath_parts.append(user_pythonpath)
            if pythonpath_parts:
                env_map["PYTHONPATH"] = ":".join(pythonpath_parts)

        for key, value in config.env_vars.items():
            if key == "PYTHONPATH":
                continue
            _validate_env_key(key)
            if is_loader_env_var(key):
                raise SandboxValidationError(LOADER_ENV_VAR_ERROR)
            if key in SANDBOX_PROTECTED_ENV_VARS:
                raise SandboxValidationError(
                    f"Cannot override protected sandbox env var: {key}"
                )
            env_map[key] = value

        return env_map

    async def execute(
        self,
        job_dir: Path,
        config: SandboxConfig,
        cache_key: str | None = None,
        script_name: str = "wrapper.py",
        *,
        log_raw_crash_stderr: bool = False,
    ) -> SandboxResult:
        """Execute a Python script inside the nsjail sandbox.

        Args:
            job_dir: Directory containing the job files (script.py, inputs.json, wrapper.py).
            config: Sandbox configuration.
            cache_key: Cache key for package lookup.
            script_name: Name of the script to execute (default: wrapper.py).
            log_raw_crash_stderr: Enable only for registry discovery, which does
                not receive user secrets or executor credentials.

        Returns:
            SandboxResult with execution outcome.
        """
        start_time = time.time()

        # Generate nsjail config with script name embedded
        nsjail_config = self._build_config(
            job_dir, "execute", config, cache_key, script_name
        )
        env_map = self._build_env_map(config, "execute", cache_key)

        logger.debug(
            "Executing nsjail command",
            job_dir=str(job_dir),
            cache_key=cache_key,
        )
        launcher_name, launcher_script = self._launcher_invocation_files()
        completed = await invoke_nsjail(
            nsjail_path=self.nsjail_path,
            job_dir=job_dir,
            config_text=nsjail_config,
            env=env_map,
            timeout_seconds=config.resources.timeout_seconds + 10,
            timeout_message=(
                f"Execution timed out after {config.resources.timeout_seconds}s"
            ),
            workload_launcher_name=launcher_name,
            workload_launcher_script=launcher_script,
            workload_started_marker=_WORKLOAD_STARTED_MARKER,
        )
        returncode = completed.returncode

        execution_time_ms = (time.time() - start_time) * 1000

        # Try to decode result.json through the typed envelope. A valid
        # envelope returns directly; the absence of a result file falls
        # through to main's workload-classification fallbacks below.
        result_path = job_dir / "result.json"
        workload_started = completed.workload_started

        def _read_script_result() -> tuple[
            str, str, bool, ResultEnvelopeOutcome | None
        ]:
            decoded_stdout = completed.stdout.decode("utf-8", errors="replace")
            decoded_stderr = completed.stderr.decode("utf-8", errors="replace")
            exists = result_path.exists()
            decoded_outcome = decode_result_envelope(
                job_dir,
                output_key="output",
                stdout=decoded_stdout,
                stderr=decoded_stderr,
                stderr_limit=500,
                invalid_result_error="Sandbox produced an invalid result file",
                log_label="sandbox",
                exit_code=returncode,
                execution_time_ms=execution_time_ms,
                max_bytes=TRACECAT__EXECUTOR_PAYLOAD_MAX_SIZE_BYTES,
                stream_source="envelope",
                include_error_code=True,
            )
            return decoded_stdout, decoded_stderr, exists, decoded_outcome

        (
            stdout,
            stderr,
            result_file_exists,
            outcome,
        ) = await run_blocking_rejoin_on_cancel(
            _read_script_result,
            executor=get_blocking_io_executor(),
        )
        if (result := _usable_result(outcome, completed)) is not None:
            return result

        # Script workloads have no result-file contract: a clean zero exit is a
        # success even without result.json. NsJail reports its own launch
        # failures as 0xFF, so a zero exit already proves the workload ran.
        # Only the action path (execute_action) requires a result file.
        if returncode == 0:
            return SandboxResult(
                success=True,
                output=None,
                stdout=stdout,
                stderr=stderr,
                exit_code=returncode,
                execution_time_ms=execution_time_ms,
            )

        error_code = _classify_missing_nsjail_result(
            returncode,
            result_file_exists=result_file_exists,
            workload_started=workload_started,
            nsjail_signaled=completed.nsjail_signaled,
        )
        error_msg = _missing_nsjail_result_message(error_code, completed)
        # nsjail startup output can fill the prefix before Python emits a fatal
        # error. Keep a bounded tail as well so crash diagnostics survive.
        stderr_tail = stderr[-_FAILURE_STDERR_TAIL_CHARS:]
        # Scripts can print injected credentials or user secrets. Only registry
        # discovery opts into raw crash diagnostics.
        raw_stderr_fields: dict[str, str] = {}
        if log_raw_crash_stderr:
            raw_stderr_fields = {"stderr": stderr[:500], "stderr_tail": stderr_tail}
        logger.error(
            "Sandbox execution did not produce a usable result",
            error_code=error_code,
            returncode=returncode,
            **raw_stderr_fields,
            stderr_chars=len(stderr),
            stderr_tail_truncated=len(stderr) > _FAILURE_STDERR_TAIL_CHARS,
            workload_started=workload_started,
            result_file_exists=result_file_exists,
            nsjail_signaled=completed.nsjail_signaled,
            nsjail_log=_nsjail_log_tail(completed),
            execution_time_ms=execution_time_ms,
            memory_mb=config.resources.memory_mb,
            max_processes=config.resources.max_processes,
        )
        return SandboxResult(
            success=False,
            error=error_msg,
            error_code=error_code,
            stdout=stdout,
            stderr=stderr_tail,
            exit_code=returncode,
            execution_time_ms=execution_time_ms,
        )

    async def execute_install(
        self,
        job_dir: Path,
        cache_key: str,
        timeout_seconds: int = 300,
    ) -> SandboxResult:
        """Execute package installation inside the nsjail sandbox.

        Args:
            job_dir: Directory containing the install script.
            cache_key: Cache key for the packages being installed.
            timeout_seconds: Maximum time for installation.

        Returns:
            SandboxResult with installation outcome.
        """
        # Package installation always uses the deployment-owned install policy.
        config = SandboxConfig(
            network=SandboxNetworkRequest(SandboxNetworkPurpose.INSTALL),
            resources=ResourceLimits(
                timeout_seconds=timeout_seconds,
                memory_mb=TRACECAT__SANDBOX_DEFAULT_MEMORY_MB,
                address_space_mb=TRACECAT__SANDBOX_ADDRESS_SPACE_MB,
            ),
        )

        # Generate nsjail config for install phase with install.py script
        nsjail_config = self._build_config(
            job_dir, "install", config, cache_key, script_name="install.py"
        )

        env_map = self._build_env_map(config, "install", cache_key)
        start_time = time.time()

        logger.debug(
            "Executing package installation",
            job_dir=str(job_dir),
            cache_key=cache_key,
        )
        launcher_name, launcher_script = self._launcher_invocation_files()
        completed = await invoke_nsjail(
            nsjail_path=self.nsjail_path,
            job_dir=job_dir,
            config_text=nsjail_config,
            env=env_map,
            timeout_seconds=timeout_seconds + 30,
            timeout_message=(
                f"Package installation timed out after {timeout_seconds}s"
            ),
            workload_launcher_name=launcher_name,
            workload_launcher_script=launcher_script,
            workload_started_marker=_WORKLOAD_STARTED_MARKER,
        )
        returncode = completed.returncode

        execution_time_ms = (time.time() - start_time) * 1000
        stdout = completed.stdout.decode("utf-8", errors="replace")
        # Install errors surface stderr, so keep NsJail's private log with it.
        stderr = (completed.nsjail_log + completed.stderr).decode(
            "utf-8", errors="replace"
        )

        success = returncode == 0
        error_code: SandboxErrorCode | None = None

        if not success:
            error_code = _classify_missing_nsjail_result(
                returncode,
                result_file_exists=False,
                workload_started=completed.workload_started,
                nsjail_signaled=completed.nsjail_signaled,
            )
            hint = _nsjail_failure_hint(completed)
            if hint:
                stderr = f"{stderr.rstrip()}\n\nnsjail hint: {hint}\n"
            logger.error(
                "Package installation failed",
                returncode=returncode,
                stderr=stderr[:1000],
            )

        return SandboxResult(
            success=success,
            stdout=stdout,
            stderr=stderr,
            error=stderr if not success else None,
            error_code=error_code,
            exit_code=returncode,
            execution_time_ms=execution_time_ms,
        )

    def _build_action_config(
        self,
        job_dir: Path,
        config: ActionSandboxConfig,
    ) -> str:
        """Build nsjail protobuf config for action execution.

        Args:
            job_dir: Directory containing input.json (mounted at /work).
            config: Action sandbox configuration.

        Returns:
            nsjail protobuf configuration as a string.

        Raises:
            SandboxValidationError: If any input contains dangerous characters.
        """
        # Validate inputs to prevent injection into protobuf config
        _validate_path(job_dir, "job_dir")
        _validate_path(self.rootfs, "rootfs")
        if self.cgroup_mount is not None:
            _validate_path(self.cgroup_mount, "cgroup_mount")
        for i, registry_path in enumerate(config.registry_paths):
            _validate_path(registry_path, f"registry_path_{i}")
        _validate_path(config.tracecat_app_dir, "tracecat_app_dir")
        if config.site_packages_dir:
            _validate_path(config.site_packages_dir, "site_packages_dir")
        if config.action_gateway_socket is not None:
            _validate_path(config.action_gateway_socket, "action_gateway_socket")
            _validate_path(
                config.action_gateway_socket_mount_path,
                "action_gateway_socket_mount_path",
            )

        network_plan = resolve_sandbox_network_plan(job_dir, config.network)

        lines = [
            'name: "action_sandbox"',
            "mode: ONCE",
            'hostname: "sandbox"',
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
            "# UID/GID mapping - map container user to current user",
            f'uidmap {{ inside_id: "1000" outside_id: "{os.getuid()}" count: 1 }}',
            f'gidmap {{ inside_id: "1000" outside_id: "{os.getgid()}" count: 1 }}',
            "",
            "# Syscall filtering",
            f'seccomp_string: "{build_untrusted_seccomp_policy()}"',
            "",
            "# Rootfs mounts - read-only base system",
            f'mount {{ src: "{self.rootfs}/usr" dst: "/usr" is_bind: true rw: false }}',
            f'mount {{ src: "{self.rootfs}/lib" dst: "/lib" is_bind: true rw: false }}',
            f'mount {{ src: "{self.rootfs}/bin" dst: "/bin" is_bind: true rw: false }}',
            f'mount {{ src: "{self.rootfs}/etc" dst: "/etc" is_bind: true rw: false }}',
        ]

        lines.extend(network_plan.user_net_lines)

        # Optional mounts - only include if the directories exist in rootfs
        lib64_path = self.rootfs / "lib64"
        if lib64_path.exists():
            lines.append(
                f'mount {{ src: "{lib64_path}" dst: "/lib64" is_bind: true rw: false }}'
            )

        sbin_path = self.rootfs / "sbin"
        if sbin_path.exists():
            lines.append(
                f'mount {{ src: "{sbin_path}" dst: "/sbin" is_bind: true rw: false }}'
            )

        lines.extend(network_plan.dns_mount_lines)

        # NOTE: bind mounts expose their host-side source paths (rootfs,
        # registry packages, and job directories) via /proc/self/mountinfo
        # inside the jail. This is inherent to bind-mount sandboxes and is
        # accepted: mount sources reveal filesystem layout but grant no
        # access beyond the read-only rootfs and explicitly mounted
        # directories.
        lines.extend(
            [
                "",
                "# /dev essentials",
                'mount { src: "/dev/null" dst: "/dev/null" is_bind: true rw: true }',
                'mount { src: "/dev/urandom" dst: "/dev/urandom" is_bind: true rw: false }',
                'mount { src: "/dev/random" dst: "/dev/random" is_bind: true rw: false }',
                'mount { src: "/dev/zero" dst: "/dev/zero" is_bind: true rw: false }',
                "",
                "# Temporary filesystems",
                'mount { dst: "/tmp" fstype: "tmpfs" rw: true options: "size=256M" }',
                "# Fresh procfs requires Docker systempaths=unconfined for nested nsjail.",
                'mount { dst: "/proc" fstype: "proc" rw: false }',
                "",
                "# Action execution mounts",
                f'mount {{ src: "{job_dir}" dst: "/work" is_bind: true rw: true }}',
            ]
        )

        # Mount each registry path at /packages/0, /packages/1, etc.
        for i, registry_path in enumerate(config.registry_paths):
            if registry_path.exists():
                lines.append(
                    f'mount {{ src: "{registry_path}" dst: "/packages/{i}" is_bind: true rw: false }}'
                )

        if config.action_gateway_socket is not None:
            lines.extend(
                [
                    "",
                    "# Action Gateway socket for SDK calls",
                    f'mount {{ src: "{config.action_gateway_socket}" dst: "{config.action_gateway_socket_mount_path}" is_bind: true rw: false }}',
                ]
            )

        # NOTE: /app and /site-packages are NOT mounted in untrusted mode
        # Untrusted mode uses minimal_runner.py copied to /work, no tracecat imports

        # Resource limits
        lines.extend(
            [
                "",
                "# Resource limits",
                nsjail_rlimit_as(
                    config.resources.address_space_limit_mb(
                        cgroup_memory_limit=self.cgroup_mount is not None
                    )
                ),
                f"rlimit_cpu: {config.resources.cpu_seconds}",
                f"rlimit_fsize: {config.resources.max_file_size_mb}",
                f"rlimit_nofile: {config.resources.max_open_files}",
                f"rlimit_nproc: {config.resources.max_processes}",
                f"time_limit: {int(config.timeout_seconds)}",
            ]
        )

        if self.cgroup_mount is not None:
            lines.extend(
                [
                    "use_cgroupv2: true",
                    f'cgroupv2_mount: "{self.cgroup_mount}"',
                    f"cgroup_mem_max: {config.resources.memory_mb * 1024 * 1024}",
                    "cgroup_mem_swap_max: 0",
                ]
            )

        # Launch through the same proof shim used by script and install phases,
        # running the baked read-only minimal_runner.pyc when verified against
        # the host source, or the per-job /work/minimal_runner.py copy otherwise.
        runner_script_path = (
            _BAKED_MINIMAL_RUNNER_JAIL_PATH
            if config.use_baked_runner
            else "/work/minimal_runner.py"
        )
        lines.extend(
            [
                "",
                "# Execution",
                'cwd: "/work"',
                self._launcher_exec_line(runner_script_path),
            ]
        )

        return "\n".join(lines)

    def _build_action_env_map(
        self,
        config: ActionSandboxConfig,
    ) -> dict[str, str]:
        """Construct environment for action sandbox execution (untrusted mode)."""
        env_map: dict[str, str] = {**SANDBOX_BASE_ENV}

        # Set PYTHONPATH with multiple registry paths: /packages/0:/packages/1:...
        # NOTE: /app and /site-packages are NOT mounted in untrusted mode
        pythonpath_parts = []
        for i, registry_path in enumerate(config.registry_paths):
            if registry_path.exists():
                pythonpath_parts.append(f"/packages/{i}")

        if pythonpath_parts:
            env_map["PYTHONPATH"] = ":".join(pythonpath_parts)

        # Add user-provided env vars (SDK context, NOT DB credentials)
        for key, value in config.env_vars.items():
            _validate_env_key(key)
            if is_loader_env_var(key):
                raise SandboxValidationError(LOADER_ENV_VAR_ERROR)
            if key in SANDBOX_PROTECTED_ENV_VARS:
                raise SandboxValidationError(
                    f"Cannot override protected sandbox env var: {key}"
                )
            env_map[key] = value

        # Enforce the process cap inside the jail: nsjail cannot apply
        # rlimit_nproc under clone_newuser, so the trusted minimal runner
        # applies this injected value before untrusted code runs.
        env_map["TRACECAT__SANDBOX_RLIMIT_NPROC"] = str(config.resources.max_processes)
        # In-jail runtimes cannot see the jail's memory cgroup (/sys is not
        # mounted), so pass the budget for DuckDB to size its memory limit.
        env_map["TRACECAT__SANDBOX_MEMORY_MB"] = str(config.resources.memory_mb)

        return env_map

    async def execute_action(
        self,
        job_dir: Path,
        config: ActionSandboxConfig,
    ) -> SandboxResult:
        """Execute a registry action inside the nsjail sandbox.

        Args:
            job_dir: Directory containing input.json (will be mounted at /work).
            config: Action sandbox configuration.

        Returns:
            SandboxResult with execution outcome.
            The result.json file in job_dir contains the action result.
        """
        start_time = time.time()

        # Generate nsjail config for action execution
        nsjail_config = self._build_action_config(job_dir, config)
        env_map = self._build_action_env_map(config)

        logger.debug(
            "Executing action in nsjail sandbox",
            job_dir=str(job_dir),
            registry_paths=config.registry_paths,
            tracecat_app=str(config.tracecat_app_dir),
        )
        launcher_name, launcher_script = self._launcher_invocation_files()
        with platform_span("tracecat.action.sandbox.process") as process_span:
            completed = await invoke_nsjail(
                nsjail_path=self.nsjail_path,
                job_dir=job_dir,
                config_text=nsjail_config,
                env=env_map,
                timeout_seconds=config.timeout_seconds + 10,
                timeout_message=(
                    f"Action execution timed out after {config.timeout_seconds}s"
                ),
                workload_launcher_name=launcher_name,
                workload_launcher_script=launcher_script,
                workload_started_marker=_WORKLOAD_STARTED_MARKER,
            )
        returncode = completed.returncode

        execution_time_ms = (time.time() - start_time) * 1000

        # Try to decode result.json through the typed envelope. A valid
        # envelope returns directly; the absence of a result file falls
        # through to the workload-classification fallbacks below.
        result_path = job_dir / "result.json"
        workload_started = completed.workload_started

        def _read_action_result() -> tuple[
            str, str, bool, ResultEnvelopeOutcome | None
        ]:
            decoded_stdout = completed.stdout.decode("utf-8", errors="replace")
            decoded_stderr = completed.stderr.decode("utf-8", errors="replace")
            exists = result_path.exists()
            decoded_outcome = decode_result_envelope(
                job_dir,
                output_key="result",
                stdout=decoded_stdout,
                stderr=decoded_stderr,
                stderr_limit=2000,
                invalid_result_error="Action sandbox produced an invalid result file",
                log_label="action",
                exit_code=returncode,
                execution_time_ms=execution_time_ms,
                max_bytes=TRACECAT__EXECUTOR_PAYLOAD_MAX_SIZE_BYTES,
                stream_source="process",
                include_error_code=True,
            )
            return decoded_stdout, decoded_stderr, exists, decoded_outcome

        with platform_span("tracecat.action.sandbox.read_result"):
            (
                stdout,
                stderr,
                result_file_exists,
                outcome,
            ) = await run_blocking_rejoin_on_cancel(
                _read_action_result,
                executor=get_blocking_io_executor(),
            )
        if outcome is not None:
            _record_runner_phase_spans(
                process_span, outcome.result.phase_marks, completed
            )
        if (result := _usable_result(outcome, completed)) is not None:
            # NsJail logs to its private fd once its config parses, so this is
            # workload output only.
            if outcome is not None and outcome.valid_envelope and stderr.strip():
                logger.info("Subprocess output", output=stderr[:2000])
            return result

        error_code = _classify_missing_nsjail_result(
            returncode,
            result_file_exists=result_file_exists,
            workload_started=workload_started,
            nsjail_signaled=completed.nsjail_signaled,
        )
        error_msg = _missing_nsjail_result_message(error_code, completed)
        logger.error(
            "Action sandbox execution did not produce a usable result",
            error_code=error_code,
            returncode=returncode,
            nsjail_signaled=completed.nsjail_signaled,
            stderr=stderr[-2000:],
            nsjail_log=_nsjail_log_tail(completed),
        )
        return SandboxResult(
            success=False,
            error=error_msg,
            error_code=error_code,
            stdout=stdout,
            stderr=workload_stderr_tail(stderr, limit=_FAILURE_STDERR_TAIL_CHARS),
            exit_code=returncode,
            execution_time_ms=execution_time_ms,
        )
