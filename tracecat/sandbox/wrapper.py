"""Wrapper script for executing user Python code in the sandbox.

The wrapper script is executed inside the nsjail sandbox and handles:
1. Reading inputs from a JSON file
2. Executing the user's script
3. Finding and calling the main function
4. Writing results back to a JSON file
"""

# The wrapper script content is embedded as a string constant
# to be written to the job directory before execution
WRAPPER_SCRIPT = '''
import asyncio
import dataclasses
import datetime
import decimal
import enum
import errno
import importlib
import inspect
import io
import json
import math
import os
import random
import resource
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

def _enforce_nproc_limit() -> None:
    """Cap the jail's process count via RLIMIT_NPROC.

    nsjail cannot enforce rlimit_nproc when it creates a user namespace
    (clone_newuser), so the host injects the configured limit via
    TRACECAT__SANDBOX_RLIMIT_NPROC and this trusted entrypoint applies it
    before any untrusted code runs. Lowering a hard rlimit is permitted for
    unprivileged processes, and the limit is enforced per real UID, which
    covers every process in the jail.

    Fails closed: if a cap was injected but cannot be enforced, refuse to
    run untrusted code rather than continuing uncapped. A missing cap
    (direct/dev mode) is not an enforcement failure.
    """
    raw = os.environ.get("TRACECAT__SANDBOX_RLIMIT_NPROC")
    if not raw:
        return
    try:
        limit = int(raw)
        if limit <= 0:
            raise ValueError(f"non-positive cap: {limit}")
        _soft, current_hard = resource.getrlimit(resource.RLIMIT_NPROC)
        finite = current_hard != resource.RLIM_INFINITY
        # Already capped when the inherited hard cap is at or below the
        # requested limit (including 0 = no child processes), or when a
        # stricter finite soft limit is in force: raising either would only
        # relax enforcement.
        already_capped = (
            0 <= current_hard <= limit
            if finite
            else 0 < _soft <= limit
        )
        if not already_capped:
            resource.setrlimit(resource.RLIMIT_NPROC, (limit, limit))
    except (ValueError, OSError, OverflowError) as exc:
        # Values are host-injected; a malformed value or an unenforceable
        # rlimit means the process cap is not in place. Exit instead of
        # running untrusted code without the enforced cap.
        raise SystemExit(
            f"_enforce_nproc_limit: could not enforce RLIMIT_NPROC={raw!r}: "
            f"{type(exc).__name__}"
        ) from exc


def _resource_limit_message(error):
    """Recognize Python allocator and syscall resource failures by type/errno."""
    if isinstance(error, MemoryError):
        return "Script exceeded the sandbox memory limit"
    if isinstance(error, OSError):
        if error.errno == errno.ENOMEM:
            return "Script exceeded the sandbox memory limit"
        if error.errno == errno.EFBIG:
            return "Script exceeded the sandbox file size limit"
    return None


def _release_exception_chain(error):
    """Drop the tracebacks, and the chain itself, of an exception and its causes.

    A traceback keeps its frames alive, and a frame's locals can be the very
    object that exhausted memory, so the fallback envelope would allocate
    against a cap that is still fully consumed.
    """
    seen = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        current.__traceback__ = None
        # Both links, not the first one that happens to be set: an exception
        # can carry a distinct cause and context, and either frame can be the
        # one holding what exhausted the cap.
        for following in (current.__cause__, current.__context__):
            if following is not None:
                pending.append(following)
        current.__cause__ = None
        current.__context__ = None


def _execute_script(inputs):
    """Keep workload locals in a frame that can unwind before recovery."""
    script_path = Path("/work/script.py")
    script_code = script_path.read_text()
    _init_tracecat_context()

    script_globals = {"__name__": "__main__", "__file__": str(script_path)}
    exec(script_code, script_globals)
    main_func = script_globals.get("main")
    if main_func is None:
        # Only user-defined functions qualify, not imported callable objects.
        for name, obj in script_globals.items():
            if inspect.isfunction(obj) and not name.startswith("_"):
                main_func = obj
                break
    if main_func is None:
        raise ValueError("No callable function found in script")

    call = main_func(**inputs) if inputs else main_func()
    return _resolve_output(call)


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


def _capture_result():
    """Read inputs, execute the script, and capture ordinary workload errors."""
    inputs_path = Path("/work/inputs.json")
    inputs = json.loads(inputs_path.read_text()) if inputs_path.exists() else {}
    result = {
        "success": False,
        "output": None,
        "error": None,
        "traceback": None,
        "stdout": "",
        "stderr": "",
    }
    old_stdout, old_stderr = sys.stdout, sys.stderr
    try:
        sys.stdout = io.StringIO()
        sys.stderr = io.StringIO()
        try:
            result["output"] = _execute_script(inputs)
            result["success"] = True
        except Exception as exc:
            if _resource_limit_message(exc) is not None:
                # The outer boundary must unwind workload frames and release
                # their allocations before building the resource envelope.
                raise
            result["error"] = f"{type(exc).__name__}: {exc}"
            result["traceback"] = traceback.format_exc()
            if _is_gateway_unavailable_error(exc):
                result["error_code"] = "platform_gateway_unavailable"

        # Extraction can allocate another copy of the capture buffers. Keep
        # it inside the outer recovery boundary, but always restore streams.
        result["stdout"] = sys.stdout.getvalue()
        result["stderr"] = sys.stderr.getvalue()
    finally:
        sys.stdout, sys.stderr = old_stdout, old_stderr
    return result


def _write_result():
    """Write normal results, including the existing non-JSON output fallback."""
    result = _capture_result()
    try:
        encoded = json.dumps(result, default=to_json_safe)
    except (TypeError, ValueError, RecursionError) as exc:
        result["error"] = f"Output not JSON-serializable: {type(exc).__name__}: {exc}"
        result["success"] = False
        result["output"] = repr(result["output"])
        encoded = json.dumps(result)
    Path("/work/result.json").write_text(encoded)
    return result["success"]


def main():
    """Recover resource failures across input, execution, capture, and output."""
    _enforce_nproc_limit()
    try:
        success = _write_result()
    except (MemoryError, OSError) as exc:
        message = _resource_limit_message(exc)
        if message is None:
            raise
        # All workload and serialization frames have unwound, and streams
        # are restored. Drop their tracebacks before allocating the fixed
        # envelope. Opening the result file anew also truncates a partial
        # write left by EFBIG.
        _release_exception_chain(exc)
        Path("/work/result.json").write_text(
            json.dumps(
                {
                    "success": False,
                    "output": None,
                    "error": message,
                    "traceback": None,
                    "stdout": "",
                    "stderr": "",
                    "error_code": "resource_limit_exceeded",
                }
            )
        )
        success = False
    sys.exit(0 if success else 1)

if __name__ == "__main__":
    main()
'''

# Install script for package installation phase
# SECURITY: Dependencies are read from host-validated files (0o600) to prevent
# code injection and CLI-flag injection. Never interpolate user input here.
INSTALL_SCRIPT = """
import json
import os
import resource
import subprocess
import sys
from pathlib import Path


def _enforce_nproc_limit() -> None:
    # Cap the jail's process count via RLIMIT_NPROC before uv runs.
    #
    # nsjail cannot enforce rlimit_nproc when it creates a user namespace
    # (clone_newuser), so the host injects the configured limit via
    # TRACECAT__SANDBOX_RLIMIT_NPROC and this trusted entrypoint applies it
    # before any untrusted build backend runs. uv inherits the rlimit and
    # passes it to build-backend child processes, containing fork bombs from
    # malicious or broken source packages to this install's process cap.
    raw = os.environ.get("TRACECAT__SANDBOX_RLIMIT_NPROC")
    if not raw:
        return
    try:
        limit = int(raw)
        if limit <= 0:
            raise ValueError(f"non-positive cap: {limit}")
        _soft, current_hard = resource.getrlimit(resource.RLIMIT_NPROC)
        finite = current_hard != resource.RLIM_INFINITY
        # Already capped when the inherited hard cap is at or below the
        # requested limit (including 0 = no child processes), or when a
        # stricter finite soft limit is in force: raising either would only
        # relax enforcement.
        already_capped = (
            0 <= current_hard <= limit
            if finite
            else 0 < _soft <= limit
        )
        if not already_capped:
            resource.setrlimit(resource.RLIMIT_NPROC, (limit, limit))
    except (ValueError, OSError, OverflowError) as exc:
        # Values are host-injected; a malformed value or an unenforceable
        # rlimit means the process cap is not in place. Exit instead of
        # running untrusted code without the enforced cap.
        raise SystemExit(
            f"_enforce_nproc_limit: could not enforce RLIMIT_NPROC={raw!r}: "
            f"{type(exc).__name__}"
        ) from exc


_enforce_nproc_limit()

# Build uv pip install command with PyPI index configuration
cmd = ["uv", "pip", "install", "--target", "/cache/site-packages", "--python", sys.executable]

# Add index URL if configured (supports private PyPI mirrors)
index_url = os.environ.get("UV_INDEX_URL")
if index_url:
    cmd.extend(["--index-url", index_url])

# Add extra index URLs if configured
extra_index_urls = os.environ.get("UV_EXTRA_INDEX_URL")
if extra_index_urls:
    for url in extra_index_urls.split(","):
        url = url.strip()
        if url:
            cmd.extend(["--extra-index-url", url])

reqs_path = Path("/work/requirements.txt")
deps_path = Path("/work/dependencies.json")

if reqs_path.exists():
    reqs_content = reqs_path.read_text(encoding="utf-8")
    if not reqs_content.strip():
        print("No dependencies to install")
        sys.exit(0)
    install_config_path = Path("/work/install_config.json")
    require_hashes = False
    if install_config_path.exists():
        install_config = json.loads(install_config_path.read_text(encoding="utf-8"))
        if not isinstance(install_config, dict):
            print("install_config.json must contain an object", file=sys.stderr)
            sys.exit(1)
        require_hashes = bool(install_config.get("require_hashes", False))
    if require_hashes:
        cmd.append("--require-hashes")
    cmd.extend(["-r", str(reqs_path)])
elif deps_path.exists():
    # Local-path install path used by trusted internal callers (e.g. registry sync).
    deps = json.loads(deps_path.read_text(encoding="utf-8"))
    if not isinstance(deps, list):
        print("dependencies.json must contain a list", file=sys.stderr)
        sys.exit(1)
    if not deps:
        print("No dependencies to install")
        sys.exit(0)
    cmd.append("--")
    cmd.extend(deps)
else:
    print("No requirements.txt or dependencies.json found", file=sys.stderr)
    sys.exit(1)

result = subprocess.run(
    cmd,
    capture_output=True,
    text=True,
)
if result.returncode != 0:
    print(result.stderr, file=sys.stderr)
    sys.exit(result.returncode)
print("Packages installed successfully")
"""
