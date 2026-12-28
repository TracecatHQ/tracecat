"""Python executor for environments without nsjail.

This executor uses process-level isolation and runs user scripts in a dedicated
PID namespace when available. It is intended for environments where nsjail
cannot run (for example, without SYS_ADMIN).
"""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tracecat.config import (
    TRACECAT__EXECUTOR_PAYLOAD_MAX_SIZE_BYTES,
    TRACECAT__SANDBOX_CACHE_DIR,
    TRACECAT__SANDBOX_DEFAULT_TIMEOUT,
    TRACECAT__SANDBOX_PYPI_EXTRA_INDEX_URLS,
    TRACECAT__SANDBOX_PYPI_INDEX_URL,
)
from tracecat.logger import logger
from tracecat.sandbox.dependencies import compile_dependencies
from tracecat.sandbox.exceptions import (
    PackageInstallError,
    SandboxExecutionError,
    SandboxTimeoutError,
    SandboxValidationError,
)
from tracecat.sandbox.result_envelope import decode_result_envelope
from tracecat.sandbox.subprocess_loop import (
    run_on_subprocess_loop,
    spawn_rejoin_on_cancel,
)
from tracecat.sandbox.types import SandboxResult
from tracecat.sandbox.utils import (
    communicate_process_group,
    pid_namespace_available,
    pid_namespace_probe_error,
    terminate_process_group,
    terminate_supervised_process,
)

module_logger = logging.getLogger(__name__)

SAFE_WRAPPER_SCRIPT = '''
import asyncio
import dataclasses
import datetime
import decimal
import enum
import importlib
import inspect
import json
import math
import os
import random
import sys
import traceback
import uuid
from pathlib import Path

_TENANT_BUSY_ERROR_CODE = "tenant_db_busy"
_TENANT_BUSY_MIN_RETRY_AFTER_SECONDS = 1.0
_TENANT_BUSY_MAX_RETRY_AFTER_SECONDS = 10.0


def _is_tenant_busy(response):
    # The Action Gateway's pre-route capacity refusal; safe to retry.
    if response.status_code != 503:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    detail = body.get("detail") if isinstance(body, dict) else None
    return isinstance(detail, dict) and detail.get("code") == _TENANT_BUSY_ERROR_CODE


def _tenant_busy_delay(response, retries):
    # Jittered backoff from Retry-After (capped at 10 s) up, as the SDK does.
    try:
        floor = float(response.headers.get("Retry-After", "1"))
    except ValueError:
        floor = 1.0
    if not math.isfinite(floor):
        floor = 1.0
    floor = min(
        max(floor, _TENANT_BUSY_MIN_RETRY_AFTER_SECONDS),
        _TENANT_BUSY_MAX_RETRY_AFTER_SECONDS,
    )
    ceiling = min(floor * 2 ** min(retries, 10), _TENANT_BUSY_MAX_RETRY_AFTER_SECONDS)
    return random.uniform(floor, max(floor, ceiling))


def _install_action_gateway_sdk_transport():
    socket_path = os.environ.get("TRACECAT__ACTION_GATEWAY_SOCKET")
    if not socket_path:
        return

    try:
        import httpx

        sdk_client = importlib.import_module("tracecat_registry.sdk.client")
    except ImportError:
        return

    tracecat_client_cls = getattr(sdk_client, "TracecatClient", None)
    if tracecat_client_cls is None:
        return

    has_tenant_busy = getattr(sdk_client, "TENANT_BUSY_ERROR_CODE", None) is not None
    has_error_owner = getattr(sdk_client, "ERROR_OWNER_HEADER", None) is not None
    if has_tenant_busy and has_error_owner:
        # This SDK handles gateway capacity retries and platform errors itself.
        return

    if getattr(tracecat_client_cls, "_tracecat_action_gateway_transport", False):
        return

    if has_tenant_busy:
        original_request = tracecat_client_cls.request
        original_handle_error = getattr(
            tracecat_client_cls, "_handle_error_response", None
        )

        async def wrapped_request(self, *args, **kwargs):
            try:
                return await original_request(self, *args, **kwargs)
            except httpx.TransportError as exc:
                setattr(exc, "_tracecat_gateway_unavailable", True)
                raise

        tracecat_client_cls.request = wrapped_request
        if original_handle_error is not None:

            def wrapped_handle_error(self, response):
                try:
                    return original_handle_error(self, response)
                except Exception as exc:
                    if (
                        response.status_code >= 500
                        and response.headers.get("x-tracecat-error-owner", "")
                        .strip()
                        .lower()
                        == "platform"
                    ):
                        setattr(exc, "_tracecat_gateway_unavailable", True)
                    raise

            tracecat_client_cls._handle_error_response = wrapped_handle_error
        tracecat_client_cls._tracecat_action_gateway_transport = True
        return

    has_native_transport = hasattr(tracecat_client_cls, "_request_url_and_transport")

    async def request(
        self,
        method,
        path,
        *,
        params=None,
        json=None,
        headers=None,
    ):
        if has_native_transport:
            url, transport = self._request_url_and_transport(path)
        else:
            url = "http://tracecat-action-gateway/internal" + path
            transport = httpx.AsyncHTTPTransport(uds=socket_path)
        request_headers = self._get_headers()
        if headers:
            request_headers.update(headers)

        async with httpx.AsyncClient(
            transport=transport,
            timeout=getattr(self, "_timeout", 120.0),
        ) as client:
            # Retry only the pre-route capacity refusal, with no count limit;
            # the action's own timeout ends the wait.
            retries = 0
            while True:
                try:
                    response = await client.request(
                        method,
                        url,
                        params=params,
                        json=json,
                        headers=request_headers,
                    )
                except httpx.TransportError as exc:
                    setattr(exc, "_tracecat_gateway_unavailable", True)
                    raise
                if not _is_tenant_busy(response):
                    break
                delay = _tenant_busy_delay(response, retries)
                retries += 1
                await asyncio.sleep(delay)

        if not response.is_success:
            try:
                self._handle_error_response(response)
            except Exception as exc:
                if (
                    response.status_code >= 500
                    and response.headers.get("x-tracecat-error-owner", "")
                    .strip()
                    .lower()
                    == "platform"
                ):
                    setattr(exc, "_tracecat_gateway_unavailable", True)
                raise

        if not response.content:
            return None

        return response.json()

    tracecat_client_cls.request = request
    tracecat_client_cls._tracecat_action_gateway_transport = True

def _init_tracecat_context():
    _install_action_gateway_sdk_transport()
    try:
        from tracecat_registry.context import init_context_from_env
    except ImportError:
        return
    try:
        init_context_from_env()
    except ValueError:
        return

def _resolve_output(value):
    if not inspect.isawaitable(value):
        return value

    async def await_value():
        return await value

    return asyncio.run(await_value())

def to_json_safe(value):
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, set | frozenset):
        try:
            return sorted(value)
        except TypeError:
            return sorted(value, key=repr)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            return dataclasses.asdict(value)
        except RecursionError as e:
            raise TypeError("Recursive dataclass values are not JSON-serializable") from e
    if isinstance(value, datetime.datetime | datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return value.total_seconds()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, enum.Enum):
        return to_json_safe(value.value)
    if isinstance(value, uuid.UUID | Path):
        return str(value)
    if isinstance(value, bytes | bytearray):
        return value.decode("utf-8", errors="replace")
    return repr(value)

def _is_gateway_unavailable_error(error):
    sdk_exceptions = sys.modules.get("tracecat_registry.sdk.exceptions")
    gateway_error_cls = (
        getattr(sdk_exceptions, "TracecatGatewayUnavailableError", None)
        if sdk_exceptions is not None
        else None
    )
    has_gateway_cls = isinstance(gateway_error_cls, type)
    seen = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "_tracecat_gateway_unavailable", False) is True:
            return True
        if has_gateway_cls and isinstance(current, gateway_error_cls):
            return True
        for following in (current.__cause__, current.__context__):
            if following is not None:
                pending.append(following)
    return False


def main():
    """Execute user script and capture results."""
    work_dir = "{work_dir}"

    # Read inputs from file
    inputs_path = Path(work_dir) / "inputs.json"
    if inputs_path.exists():
        inputs = json.loads(inputs_path.read_text())
    else:
        inputs = {{}}

    result = {{
        "success": False,
        "output": None,
        "error": None,
        "traceback": None,
        "stdout": "",
        "stderr": "",
    }}

    # Capture stdout/stderr
    import io
    old_stdout = sys.stdout
    old_stderr = sys.stderr
    sys.stdout = io.StringIO()
    sys.stderr = io.StringIO()

    try:
        # Read and execute the user script
        script_path = Path(work_dir) / "script.py"
        script_code = script_path.read_text()
        _init_tracecat_context()
        script_globals = {{"__name__": "__main__", "__file__": str(script_path)}}
        exec(script_code, script_globals)

        # Find the callable function
        main_func = script_globals.get("main")
        if main_func is None:
            for name, obj in script_globals.items():
                if inspect.isfunction(obj) and not name.startswith("_"):
                    main_func = obj
                    break

        if main_func is None:
            raise ValueError("No callable function found in script")

        # Call the function with inputs
        if inputs:
            call = main_func(**inputs)
        else:
            call = main_func()
        output = _resolve_output(call)

        result["success"] = True
        result["output"] = output

    except Exception as e:
        result["error"] = f"{{type(e).__name__}}: {{e}}"
        result["traceback"] = traceback.format_exc()
        if _is_gateway_unavailable_error(e):
            result["error_code"] = "platform_gateway_unavailable"

    finally:
        result["stdout"] = sys.stdout.getvalue()
        result["stderr"] = sys.stderr.getvalue()
        sys.stdout = old_stdout
        sys.stderr = old_stderr

    # Write result to file
    result_path = Path(work_dir) / "result.json"
    try:
        result_path.write_text(json.dumps(result, default=to_json_safe))
    except (TypeError, ValueError, RecursionError) as e:
        result["output"] = repr(result["output"])
        result["error"] = f"Output not JSON-serializable: {{type(e).__name__}}: {{e}}"
        result["success"] = False
        result_path.write_text(json.dumps(result))

    sys.exit(0 if result["success"] else 1)

if __name__ == "__main__":
    main()
'''


@dataclass(frozen=True, slots=True)
class _ExecutionCommand:
    """Command metadata for one unsafe executor subprocess."""

    argv: list[str]
    supervised: bool


class UnsafePidExecutor:
    """Executor for Python scripts without nsjail, using subprocess isolation."""

    def __init__(
        self,
        cache_dir: str = TRACECAT__SANDBOX_CACHE_DIR,
    ):
        self.cache_dir = Path(cache_dir)
        self.package_cache = self.cache_dir / "unsafe-pid-packages"
        self.uv_cache = self.cache_dir / "uv-cache"
        self._pid_isolation_warning_emitted = False
        self._network_isolation_warning_emitted = False

        self.package_cache.mkdir(parents=True, exist_ok=True)
        self.uv_cache.mkdir(parents=True, exist_ok=True)

    def _compute_cache_key(
        self,
        dependencies: list[str],
        workspace_id: str | None = None,
    ) -> str:
        compiled = compile_dependencies(dependencies)
        normalized = sorted(entry.cache_key_entry() for entry in compiled.entries)
        if workspace_id:
            hash_input = f"{workspace_id}\n" + "\n".join(normalized)
        else:
            hash_input = "\n".join(normalized)
        return hashlib.sha256(hash_input.encode()).hexdigest()[:16]

    @staticmethod
    def _venv_site_packages(venv_path: Path) -> Path | None:
        for candidate in sorted((venv_path / "lib").glob("python*/site-packages")):
            if candidate.exists():
                return candidate
        return None

    def _with_venv_site_packages_pythonpath(
        self,
        env_vars: dict[str, str] | None,
        venv_path: Path,
    ) -> dict[str, str]:
        merged = dict(env_vars or {})
        site_packages = self._venv_site_packages(venv_path)
        if site_packages is None:
            return merged

        pythonpath_parts = [str(site_packages)]
        if existing_pythonpath := merged.get("PYTHONPATH"):
            pythonpath_parts.append(existing_pythonpath)
        merged["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
        return merged

    def _with_python_paths(
        self,
        env_vars: dict[str, str] | None,
        python_path_dirs: list[Path],
    ) -> dict[str, str]:
        merged = dict(env_vars or {})
        pythonpath_parts = [str(path) for path in python_path_dirs if path.exists()]
        if not pythonpath_parts:
            return merged
        if existing_pythonpath := merged.get("PYTHONPATH"):
            pythonpath_parts.append(existing_pythonpath)
        merged["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
        return merged

    async def _build_execution_cmd(
        self, python_path: str, wrapper_path: Path
    ) -> _ExecutionCommand:
        base_cmd = [python_path, str(wrapper_path)]
        if await pid_namespace_available():
            return _ExecutionCommand(
                argv=["unshare", "--pid", "--fork", "--kill-child", *base_cmd],
                supervised=False,
            )

        if not self._pid_isolation_warning_emitted:
            message = "PID namespace isolation unavailable; running script without PID isolation"
            logger.warning(message, reason=pid_namespace_probe_error())
            module_logger.warning(message)
            self._pid_isolation_warning_emitted = True

        supervisor_path = (
            Path(__file__).resolve().parents[1] / "executor" / "process_supervisor.py"
        )
        return _ExecutionCommand(
            argv=[sys.executable, "-I", str(supervisor_path), *base_cmd],
            supervised=True,
        )

    async def _create_venv(self, venv_path: Path) -> None:
        create_cmd = ["uv", "venv", str(venv_path), "--python", "3.12"]

        async def _run_create_venv() -> tuple[int | None, bytes]:
            process = await spawn_rejoin_on_cancel(
                lambda: asyncio.create_subprocess_exec(
                    *create_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env={
                        "PATH": os.environ.get("PATH", ""),
                        "HOME": os.environ.get("HOME", "/tmp"),
                        "UV_CACHE_DIR": str(self.uv_cache),
                    },
                    start_new_session=True,
                )
            )
            _, proc_stderr = await communicate_process_group(process, timeout=60)
            return process.returncode, proc_stderr

        try:
            returncode, stderr = await run_on_subprocess_loop(_run_create_venv)
        except TimeoutError as e:
            raise PackageInstallError("Virtual environment creation timed out") from e
        if returncode != 0:
            raise PackageInstallError(
                f"Failed to create virtual environment: {stderr.decode()}"
            )

    async def _install_packages(
        self,
        venv_path: Path,
        dependencies: list[str],
        timeout_seconds: int = 300,
    ) -> None:
        compiled = compile_dependencies(dependencies)
        if not compiled.entries:
            return

        with tempfile.TemporaryDirectory(prefix="unsafe-pid-reqs-") as reqs_dir:
            reqs_path = Path(reqs_dir) / "requirements.txt"
            reqs_path.write_text(compiled.render_requirements_txt(), encoding="utf-8")
            reqs_path.chmod(0o600)

            pip_cmd = [
                "uv",
                "pip",
                "install",
                "--python",
                str(venv_path / "bin" / "python"),
            ]

            if TRACECAT__SANDBOX_PYPI_INDEX_URL:
                pip_cmd.extend(["--index-url", TRACECAT__SANDBOX_PYPI_INDEX_URL])
            for extra_url in TRACECAT__SANDBOX_PYPI_EXTRA_INDEX_URLS:
                pip_cmd.extend(["--extra-index-url", extra_url])
            if compiled.require_hashes:
                pip_cmd.append("--require-hashes")
            pip_cmd.extend(["-r", str(reqs_path)])

            async def _run_install() -> tuple[int | None, bytes]:
                process = await spawn_rejoin_on_cancel(
                    lambda: asyncio.create_subprocess_exec(
                        *pip_cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env={
                            "PATH": os.environ.get("PATH", ""),
                            "HOME": os.environ.get("HOME", "/tmp"),
                            "UV_CACHE_DIR": str(self.uv_cache),
                        },
                        start_new_session=True,
                    )
                )
                _, proc_stderr = await communicate_process_group(
                    process,
                    timeout=timeout_seconds,
                )
                return process.returncode, proc_stderr

            try:
                returncode, stderr = await run_on_subprocess_loop(_run_install)
            except TimeoutError as e:
                raise PackageInstallError(
                    f"Package installation timed out after {timeout_seconds}s"
                ) from e

            if returncode != 0:
                raise PackageInstallError(
                    f"Failed to install packages: {stderr.decode()}"
                )

    async def execute(
        self,
        script: str,
        inputs: dict[str, Any] | None = None,
        dependencies: list[str] | None = None,
        timeout_seconds: int | None = None,
        allow_network: bool = False,
        env_vars: dict[str, str] | None = None,
        python_path_dirs: list[Path] | None = None,
        workspace_id: str | None = None,
    ) -> SandboxResult:
        if timeout_seconds is None:
            timeout_seconds = TRACECAT__SANDBOX_DEFAULT_TIMEOUT

        start_time = time.time()
        if not allow_network and not self._network_isolation_warning_emitted:
            message = "Network isolation is not enforced without nsjail; scripts may still access network"
            logger.warning(message)
            module_logger.warning(message)
            self._network_isolation_warning_emitted = True

        work_dir = Path(tempfile.mkdtemp(prefix="unsafe-pid-sandbox-"))

        try:
            python_path = shutil.which("python3") or "python3"
            execution_env_vars = self._with_python_paths(
                env_vars,
                python_path_dirs or [],
            )
            if dependencies:
                cache_key = self._compute_cache_key(dependencies, workspace_id)
                cached_venv = self.package_cache / cache_key
                if not (
                    cached_venv.exists() and (cached_venv / "bin" / "python").exists()
                ):
                    temp_venv = self.package_cache / f"{cache_key}.{os.getpid()}.tmp"
                    try:
                        if temp_venv.exists():
                            shutil.rmtree(temp_venv, ignore_errors=True)
                        await self._create_venv(temp_venv)
                        await self._install_packages(
                            temp_venv,
                            dependencies,
                            timeout_seconds=timeout_seconds,
                        )
                        try:
                            os.rename(temp_venv, cached_venv)
                        except OSError:
                            logger.debug(
                                "Venv cache race: using existing venv",
                                cache_key=cache_key,
                            )
                    finally:
                        if temp_venv.exists():
                            shutil.rmtree(temp_venv, ignore_errors=True)

                python_path = str(cached_venv / "bin" / "python")
                execution_env_vars = self._with_venv_site_packages_pythonpath(
                    execution_env_vars,
                    cached_venv,
                )

            (work_dir / "script.py").write_text(script)
            (work_dir / "inputs.json").write_text(json.dumps(inputs or {}))
            wrapper_path = work_dir / "wrapper.py"
            wrapper_path.write_text(SAFE_WRAPPER_SCRIPT.format(work_dir=str(work_dir)))

            exec_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", "/tmp"),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUNBUFFERED": "1",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
            }
            if execution_env_vars:
                exec_env.update(execution_env_vars)

            execution_command = await self._build_execution_cmd(
                python_path,
                wrapper_path,
            )

            async def _run_script() -> tuple[int | None, bytes, bytes]:
                terminator = (
                    terminate_supervised_process
                    if execution_command.supervised
                    else terminate_process_group
                )
                process = await spawn_rejoin_on_cancel(
                    lambda: asyncio.create_subprocess_exec(
                        *execution_command.argv,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=str(work_dir),
                        env=exec_env,
                        start_new_session=True,
                    ),
                    terminate=terminator,
                )
                out_bytes, err_bytes = await communicate_process_group(
                    process,
                    timeout=timeout_seconds,
                    terminate=(
                        terminate_supervised_process
                        if execution_command.supervised
                        else None
                    ),
                )
                return process.returncode, out_bytes, err_bytes

            try:
                returncode, stdout_bytes, stderr_bytes = await run_on_subprocess_loop(
                    _run_script
                )
            except TimeoutError as e:
                raise SandboxTimeoutError(
                    f"Script execution timed out after {timeout_seconds}s"
                ) from e
            execution_time_ms = (time.time() - start_time) * 1000
            stdout = stdout_bytes.decode("utf-8", errors="replace")
            stderr = stderr_bytes.decode("utf-8", errors="replace")

            outcome = decode_result_envelope(
                work_dir,
                output_key="output",
                stdout=stdout,
                stderr=stderr,
                stderr_limit=500,
                invalid_result_error="Execution produced an invalid result file",
                log_label="PID executor",
                exit_code=returncode,
                execution_time_ms=execution_time_ms,
                max_bytes=TRACECAT__EXECUTOR_PAYLOAD_MAX_SIZE_BYTES,
                stream_source="envelope",
                include_error_code=True,
            )
            if outcome is not None:
                return outcome.result

            return SandboxResult(
                success=False,
                error=f"Execution failed: {stderr[:500] if stderr else 'Unknown error'}",
                stdout=stdout,
                stderr=stderr[:500] if stderr else "",
                exit_code=returncode,
                execution_time_ms=execution_time_ms,
            )

        except (SandboxTimeoutError, SandboxValidationError, PackageInstallError):
            raise
        except Exception as e:
            logger.error(
                "Unexpected error in unsafe PID executor",
                error_type=type(e).__name__,
            )
            raise SandboxExecutionError(
                f"Unexpected error: {type(e).__name__}: {e}"
            ) from e
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
