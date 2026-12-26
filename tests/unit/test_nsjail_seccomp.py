"""Tests for nsjail seccomp policy generation."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Literal

import pytest

from tracecat.agent.mcp.stdio_probe import _SANDBOX_PROBE_SCRIPT
from tracecat.agent.sandbox import shim_entrypoint
from tracecat.agent.sandbox.config import (
    AgentResourceLimits,
    AgentSandboxConfig,
    build_agent_env_map,
    build_agent_nsjail_config,
)
from tracecat.sandbox.executor import (
    _BAKED_MINIMAL_RUNNER_JAIL_PATH,
    _NSJAIL_LAUNCH_FAILURE_EXIT_CODE,
    _WORKLOAD_LAUNCHER_JAIL_PATH,
    _WORKLOAD_LAUNCHER_NAME,
    _WORKLOAD_LAUNCHER_REL_PATH,
    _WORKLOAD_LAUNCHER_SCRIPT,
    _WORKLOAD_STARTED_MARKER,
    ActionSandboxConfig,
    NsjailExecutor,
)
from tracecat.sandbox.seccomp import build_untrusted_seccomp_policy
from tracecat.sandbox.types import ResourceLimits, SandboxConfig
from tracecat.sandbox.wrapper import INSTALL_SCRIPT, WRAPPER_SCRIPT

NPROC_ENV_VAR = "TRACECAT__SANDBOX_RLIMIT_NPROC"

_EXPECTED_BLOCKED_SYSCALLS = (
    "ptrace",
    "process_vm_readv",
    "process_vm_writev",
    "mount",
    "setns",
    "unshare",
    "keyctl",
    "bpf",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
)


def _assert_seccomp_config(config_text: str) -> None:
    """Assert a generated nsjail config contains Tracecat's seccomp policy."""
    policy = build_untrusted_seccomp_policy()
    assert f'seccomp_string: "{policy}"' in config_text
    for syscall in _EXPECTED_BLOCKED_SYSCALLS:
        assert syscall in config_text


def test_build_untrusted_seccomp_policy_blocks_expected_syscalls():
    """The shared seccomp policy should deny tracing and kernel-facing syscalls."""
    policy = build_untrusted_seccomp_policy()

    assert policy.startswith("POLICY tracecat_untrusted")
    assert "ERRNO(1)" in policy
    # clone3 is denied with ENOSYS so glibc's clone3->clone fallback triggers
    # cleanly (single-errno-per-policy Kafel limitation: comma-separated rule).
    assert "ERRNO(38) { clone3 }" in policy
    assert policy.endswith("DEFAULT ALLOW")
    for syscall in _EXPECTED_BLOCKED_SYSCALLS:
        assert syscall in policy


def test_python_sandbox_config_includes_seccomp_policy(tmp_path: Path):
    """General Python sandbox configs should emit the shared seccomp policy."""
    executor = NsjailExecutor(rootfs_path=str(tmp_path / "rootfs"))

    config_text = executor._build_config(
        job_dir=tmp_path / "job",
        phase="execute",
        config=SandboxConfig(),
    )

    _assert_seccomp_config(config_text)


def test_action_sandbox_config_includes_seccomp_policy(tmp_path: Path):
    """Action sandbox configs should emit the shared seccomp policy."""
    executor = NsjailExecutor(rootfs_path=str(tmp_path / "rootfs"))

    config_text = executor._build_action_config(
        job_dir=tmp_path / "job",
        config=ActionSandboxConfig(
            registry_paths=[tmp_path / "registry"],
            tracecat_app_dir=tmp_path / "app",
        ),
    )

    _assert_seccomp_config(config_text)


def test_agent_sandbox_config_includes_seccomp_policy(tmp_path: Path):
    """Agent sandbox configs should emit the shared seccomp policy."""
    config_text = build_agent_nsjail_config(
        rootfs=tmp_path / "rootfs",
        job_dir=tmp_path / "job",
        socket_dir=tmp_path / "socket",
        config=AgentSandboxConfig(),
        site_packages_dir=tmp_path / "site-packages",
        llm_socket_path=tmp_path / "llm.sock",
    )

    _assert_seccomp_config(config_text)


def test_python_install_uses_job_local_uv_cache(tmp_path: Path) -> None:
    """Install sandboxes must not share a globally writable uv cache."""
    job_dir = tmp_path / "job"
    executor = NsjailExecutor(
        rootfs_path=str(tmp_path / "rootfs"),
        cache_dir=str(tmp_path / "shared-cache"),
    )

    config_text = executor._build_config(
        job_dir=job_dir,
        phase="install",
        config=SandboxConfig(),
    )
    env_map = executor._build_env_map(SandboxConfig(), "install")

    assert str(tmp_path / "shared-cache" / "uv-cache") not in config_text
    assert (
        f'mount {{ src: "{job_dir}" dst: "/work" is_bind: true rw: false }}'
        in config_text
    )
    assert env_map["UV_CACHE_DIR"] == "/cache/uv-cache"


def test_nsjail_configs_use_resource_limit_megabyte_units(tmp_path: Path) -> None:
    """nsjail's rlimit_as and rlimit_fsize protobuf fields are in MiB."""
    resources = ResourceLimits(memory_mb=321, max_file_size_mb=45)
    executor = NsjailExecutor(rootfs_path=str(tmp_path / "rootfs"))

    python_config = executor._build_config(
        job_dir=tmp_path / "python-job",
        phase="execute",
        config=SandboxConfig(resources=resources),
    )
    action_config = executor._build_action_config(
        job_dir=tmp_path / "action-job",
        config=ActionSandboxConfig(
            registry_paths=[],
            tracecat_app_dir=tmp_path / "app",
            resources=resources,
        ),
    )
    agent_config = build_agent_nsjail_config(
        rootfs=tmp_path / "rootfs",
        job_dir=tmp_path / "agent-job",
        socket_dir=tmp_path / "socket",
        config=AgentSandboxConfig(
            resources=AgentResourceLimits(memory_mb=321, max_file_size_mb=45)
        ),
        site_packages_dir=tmp_path / "site-packages",
        llm_socket_path=tmp_path / "llm.sock",
    )

    for config_text, address_space_mb in (
        (python_config, 642),
        (action_config, 642),
        (agent_config, 642),
    ):
        assert f"rlimit_as: {address_space_mb}" in config_text
        assert "rlimit_fsize: 45" in config_text
        assert f"rlimit_as: {321 * 1024 * 1024}" not in config_text
        assert f"rlimit_fsize: {45 * 1024 * 1024}" not in config_text


def test_python_execute_env_injects_nproc_limit(tmp_path: Path) -> None:
    """Both phases must inject the process cap for their trusted entrypoints.

    nsjail cannot enforce rlimit_nproc under clone_newuser, so the wrapper
    (execute) and install script (install) apply it from this injected value
    before untrusted code runs. Install needs it too: uv executes arbitrary
    build backends of user-selected source dependencies.
    """
    executor = NsjailExecutor(rootfs_path=str(tmp_path / "rootfs"))
    config = SandboxConfig(resources=ResourceLimits(max_processes=64))

    execute_env = executor._build_env_map(config, "execute", cache_key=None)
    install_env = executor._build_env_map(config, "install", cache_key=None)

    assert execute_env[NPROC_ENV_VAR] == "64"
    assert install_env[NPROC_ENV_VAR] == "64"


def test_action_env_injects_nproc_limit(tmp_path: Path) -> None:
    """Action sandboxes must inject the process cap for minimal_runner."""
    executor = NsjailExecutor(rootfs_path=str(tmp_path / "rootfs"))
    config = ActionSandboxConfig(
        registry_paths=[tmp_path / "registry"],
        tracecat_app_dir=tmp_path / "app",
        resources=ResourceLimits(max_processes=77),
    )

    env_map = executor._build_action_env_map(config)

    assert env_map[NPROC_ENV_VAR] == "77"


def test_action_env_injects_memory_budget(tmp_path: Path) -> None:
    """Action sandboxes pass the memory budget, which the jail's cgroup hides."""
    executor = NsjailExecutor(rootfs_path=str(tmp_path / "rootfs"))
    config = ActionSandboxConfig(
        registry_paths=[tmp_path / "registry"],
        tracecat_app_dir=tmp_path / "app",
        resources=ResourceLimits(memory_mb=1024),
    )

    env_map = executor._build_action_env_map(config)

    assert env_map["TRACECAT__SANDBOX_MEMORY_MB"] == "1024"


def test_agent_env_map_injects_nproc_limit(tmp_path: Path) -> None:
    """Agent sandboxes must inject the process cap for the jailed shim."""
    config = AgentSandboxConfig(resources=AgentResourceLimits(max_processes=123))

    env_map = build_agent_env_map(config)

    assert env_map[NPROC_ENV_VAR] == "123"


def test_trusted_entrypoints_enforce_nproc_limit() -> None:
    """All jailed entrypoints must apply the injected process cap."""
    from tracecat.agent.sandbox import shim_entrypoint
    from tracecat.executor import minimal_runner

    assert "setrlimit" in WRAPPER_SCRIPT
    assert NPROC_ENV_VAR in WRAPPER_SCRIPT
    assert "setrlimit" in INSTALL_SCRIPT
    assert NPROC_ENV_VAR in INSTALL_SCRIPT
    assert "setrlimit" in _SANDBOX_PROBE_SCRIPT
    assert NPROC_ENV_VAR in _SANDBOX_PROBE_SCRIPT

    runner_source = Path(minimal_runner.__file__).read_text()
    assert "setrlimit" in runner_source
    assert NPROC_ENV_VAR in runner_source

    shim_source = Path(shim_entrypoint.__file__).read_text()
    assert "setrlimit" in shim_source
    assert NPROC_ENV_VAR in shim_source


# --- Isolated entrypoint start ---

_JAIL_PYTHON = "/usr/local/bin/python3"
_EXEC_BIN_PATTERN = re.compile(
    r'exec_bin \{ path: "(?P<path>[^"]+)"(?P<args>(?: arg: "[^"]*")*) \}'
)
# The base interpreter, outside the test venv, so user site-packages are live
# exactly as they are for the jail's interpreter.
_HOST_PYTHON = str(
    Path(sys.base_prefix, "bin", f"python{sys.version_info[0]}.{sys.version_info[1]}")
)


def _exec_bin_argv(config_text: str) -> list[str]:
    """Return the argv an nsjail config starts the jailed process with."""
    match = _EXEC_BIN_PATTERN.search(config_text)
    assert match is not None, config_text
    return [match["path"], *re.findall(r'arg: "([^"]*)"', match["args"])]


_LAUNCHER_CPP_SOURCE = (
    Path(__file__).resolve().parents[2] / "docker" / "workload-launcher.cc"
)


@pytest.fixture(scope="module")
def compiled_workload_launcher(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile docker/workload-launcher.cc against the host Python for unit tests."""
    compiler = shutil.which("g++") or shutil.which("clang++")
    if compiler is None:
        pytest.skip("C++ compiler unavailable to build workload-launcher.cc")
    out = tmp_path_factory.mktemp("launcher") / "tracecat-workload-launcher"
    subprocess.run(
        [
            compiler,
            "-std=c++20",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            f'-DTRACECAT_WORKLOAD_PYTHON_PATH="{_HOST_PYTHON}"',
            str(_LAUNCHER_CPP_SOURCE),
            "-o",
            str(out),
        ],
        check=True,
    )
    return out


def _host_argv(
    argv: list[str],
    *,
    jail_dir: str,
    host_dir: Path,
    launcher_binary: Path | None = None,
) -> list[str]:
    """Map a jailed argv onto the host interpreter/launcher and job directory."""
    host_argv: list[str] = []
    for arg in argv:
        if arg == _WORKLOAD_LAUNCHER_JAIL_PATH and launcher_binary is not None:
            host_argv.append(str(launcher_binary))
        elif arg == _JAIL_PYTHON:
            host_argv.append(_HOST_PYTHON)
        elif arg.startswith(f"{jail_dir}/"):
            host_argv.append(str(host_dir / arg.removeprefix(f"{jail_dir}/")))
        else:
            host_argv.append(arg)
    return host_argv


def _hostile_env(tmp_path: Path, *, nproc: str) -> dict[str, str]:
    """Return an env whose PYTHONPATH and user site hold self-announcing modules.

    Each module writes ``HOSTILE-<name>`` to stderr when imported. ``pkgmod``
    is an ordinary package module the workload is expected to import.
    """
    packages = tmp_path / "packages"
    home = tmp_path / "home"
    home.mkdir()
    user_site = Path(
        subprocess.run(
            [_HOST_PYTHON, "-c", "import site; print(site.getusersitepackages())"],
            env={"HOME": str(home)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    for directory in (packages, user_site):
        directory.mkdir(parents=True)
        for module in ("sitecustomize", "usercustomize", "resource"):
            (directory / f"{module}.py").write_text(
                f"import os\nos.write(2, b'HOSTILE-{module}\\n')\nraise ImportError\n"
            )
    (packages / "pkgmod.py").write_text("import os\nos.write(2, b'PKGMOD\\n')\n")
    return {"PYTHONPATH": str(packages), "HOME": str(home), NPROC_ENV_VAR: nproc}


def _install_native_launcher(rootfs: Path, binary: Path) -> Path:
    """Place an executable native launcher at its expected rootfs location."""
    dest = rootfs / _WORKLOAD_LAUNCHER_REL_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(binary, dest)
    return dest


def _launcher_config(
    tmp_path: Path,
    phase: Literal["execute", "install", "action"],
    *,
    launcher_binary: Path | None = None,
) -> tuple[str, str]:
    """Return a phase's nsjail config and the workload script it launches."""
    rootfs = tmp_path / "rootfs"
    if launcher_binary is not None:
        _install_native_launcher(rootfs, launcher_binary)
    executor = NsjailExecutor(rootfs_path=str(rootfs))
    job_dir = tmp_path / "job"
    if phase == "action":
        config_text = executor._build_action_config(
            job_dir=job_dir,
            config=ActionSandboxConfig(
                registry_paths=[tmp_path / "registry"],
                tracecat_app_dir=tmp_path / "app",
            ),
        )
        return config_text, "minimal_runner.py"
    script_name = "install.py" if phase == "install" else "wrapper.py"
    config_text = executor._build_config(
        job_dir=job_dir,
        phase=phase,
        config=SandboxConfig(),
        script_name=script_name,
    )
    return config_text, script_name


def _run_launcher(
    tmp_path: Path,
    phase: Literal["execute", "install", "action"],
    *,
    nproc: str,
    launcher_binary: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Start a phase's launcher as its nsjail config does, outside the jail."""
    config_text, script_name = _launcher_config(
        tmp_path, phase, launcher_binary=launcher_binary
    )
    env = _hostile_env(tmp_path, nproc=nproc)
    work = tmp_path / "work"
    work.mkdir()
    if launcher_binary is None:
        (work / _WORKLOAD_LAUNCHER_NAME).write_text(
            _WORKLOAD_LAUNCHER_SCRIPT.replace(_JAIL_PYTHON, _HOST_PYTHON)
        )
    (work / script_name).write_text("import pkgmod\n")
    argv = _host_argv(
        _exec_bin_argv(config_text),
        jail_dir="/work",
        host_dir=work,
        launcher_binary=launcher_binary,
    )
    return subprocess.run(
        argv, cwd=work, env=env, capture_output=True, timeout=60, check=False
    )


@pytest.mark.parametrize("launcher_mode", ["python_fallback", "native_cpp"])
@pytest.mark.parametrize("phase", ["execute", "install", "action"])
def test_launcher_caps_processes_before_package_code_runs(
    tmp_path: Path,
    phase: Literal["execute", "install", "action"],
    launcher_mode: Literal["python_fallback", "native_cpp"],
    compiled_workload_launcher: Path,
) -> None:
    """No PYTHONPATH or user-site module runs before the cap and start marker.

    PYTHONPATH sits ahead of the stdlib, so a package could ship a
    sitecustomize or shadow ``resource``; the user site lives under HOME. Both
    the native C++ launcher and the Python fallback see none of them, and the
    workload they exec still imports from PYTHONPATH once the cap is in place.
    """
    binary = compiled_workload_launcher if launcher_mode == "native_cpp" else None
    proc = _run_launcher(tmp_path, phase, nproc="4096", launcher_binary=binary)

    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.startswith(_WORKLOAD_STARTED_MARKER), proc.stderr
    assert b"PKGMOD" in proc.stderr


@pytest.mark.parametrize("launcher_mode", ["python_fallback", "native_cpp"])
@pytest.mark.parametrize("phase", ["execute", "install", "action"])
def test_launcher_exits_255_without_marker_when_cap_fails(
    tmp_path: Path,
    phase: Literal["execute", "install", "action"],
    launcher_mode: Literal["python_fallback", "native_cpp"],
    compiled_workload_launcher: Path,
) -> None:
    """A cap the launcher cannot enforce stops it before any package code runs."""
    binary = compiled_workload_launcher if launcher_mode == "native_cpp" else None
    proc = _run_launcher(tmp_path, phase, nproc="-5", launcher_binary=binary)

    assert proc.returncode == _NSJAIL_LAUNCH_FAILURE_EXIT_CODE, proc.stderr
    assert _WORKLOAD_STARTED_MARKER not in proc.stderr
    assert b"HOSTILE" not in proc.stderr


@pytest.mark.parametrize(
    "invalid_cap",
    ["0", "abc", "64x", "99999999999999999999999"],
)
def test_native_launcher_rejects_malformed_and_overflow_caps(
    tmp_path: Path,
    invalid_cap: str,
    compiled_workload_launcher: Path,
) -> None:
    """Native C++ launcher fails closed with 255 and no marker on bad caps."""
    proc = _run_launcher(
        tmp_path,
        "action",
        nproc=invalid_cap,
        launcher_binary=compiled_workload_launcher,
    )

    assert proc.returncode == _NSJAIL_LAUNCH_FAILURE_EXIT_CODE, proc.stderr
    assert _WORKLOAD_STARTED_MARKER not in proc.stderr
    assert b"HOSTILE" not in proc.stderr


@pytest.mark.parametrize("use_baked_runner", [False, True])
@pytest.mark.parametrize("with_native_launcher", [False, True])
def test_action_config_selects_launcher_and_runner_paths(
    tmp_path: Path,
    use_baked_runner: bool,
    with_native_launcher: bool,
    compiled_workload_launcher: Path,
) -> None:
    """Action nsjail config pairs native/fallback launcher with baked/copied runner."""
    rootfs = tmp_path / "rootfs"
    if with_native_launcher:
        _install_native_launcher(rootfs, compiled_workload_launcher)
    executor = NsjailExecutor(rootfs_path=str(rootfs))
    config_text = executor._build_action_config(
        job_dir=tmp_path / "job",
        config=ActionSandboxConfig(
            registry_paths=[tmp_path / "registry"],
            tracecat_app_dir=tmp_path / "app",
            use_baked_runner=use_baked_runner,
        ),
    )
    argv = _exec_bin_argv(config_text)
    expected_runner = (
        _BAKED_MINIMAL_RUNNER_JAIL_PATH
        if use_baked_runner
        else "/work/minimal_runner.py"
    )
    if with_native_launcher:
        assert argv == [_WORKLOAD_LAUNCHER_JAIL_PATH, expected_runner]
    else:
        assert argv == [
            _JAIL_PYTHON,
            "-I",
            "-S",
            "-B",
            "-u",
            f"/work/{_WORKLOAD_LAUNCHER_NAME}",
            expected_runner,
        ]


def test_agent_shim_caps_processes_before_package_code_runs(tmp_path: Path) -> None:
    """The agent shim reaches its cap without running PYTHONPATH or user-site code.

    The agent home persists across turns, so an earlier turn can leave a
    usercustomize in its user site; the shim is stdlib-only and imports none.
    """
    config_text = build_agent_nsjail_config(
        rootfs=tmp_path / "rootfs",
        job_dir=tmp_path / "job",
        socket_dir=tmp_path / "socket",
        config=AgentSandboxConfig(),
        site_packages_dir=tmp_path / "site-packages",
        llm_socket_path=tmp_path / "llm.sock",
    )
    env = _hostile_env(tmp_path, nproc="-5")
    job = tmp_path / "job"
    job.mkdir()
    shutil.copy(shim_entrypoint.__file__, job / "shim_entrypoint.py")
    argv = _host_argv(
        _exec_bin_argv(config_text), jail_dir="/run/tracecat/job", host_dir=job
    )

    proc = subprocess.run(
        argv, cwd=job, env=env, capture_output=True, timeout=60, check=False
    )

    assert b"could not enforce RLIMIT_NPROC" in proc.stderr, proc.stderr
    assert b"HOSTILE" not in proc.stderr
