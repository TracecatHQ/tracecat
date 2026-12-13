"""Minimal action runner for sandboxed execution.

This module provides lightweight action execution for untrusted sandboxes.
It only imports tracecat_registry (NOT tracecat) to minimize cold start time.

Key design:
- No database access
- No SQLAlchemy, no heavy imports
- Action implementation metadata passed in via ResolvedContext
- Just import the module and call the function
"""

from __future__ import annotations

import contextlib
import errno
import importlib
import os
import resource
import signal
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Mapping
from types import ModuleType
from typing import TYPE_CHECKING, Any, Literal, cast

if TYPE_CHECKING:
    import re
    from collections.abc import Sequence
    from importlib.abc import Loader
    from importlib.machinery import ModuleSpec
    from pathlib import Path

# Only import what we absolutely need - no tracecat imports!
# Prefer orjson for performance (4-12x faster), fall back to stdlib json
try:
    import orjson

    def json_loads(data: bytes | str) -> dict:
        if isinstance(data, str):
            data = data.encode()
        return orjson.loads(data)

    def _orjson_default(obj: Any) -> Any:
        if hasattr(obj, "model_dump"):
            try:
                return obj.model_dump(mode="json")
            except Exception as exc:
                if resource_limit_from_error(exc):
                    # A resource limit, not an unserializable type. Let it
                    # out so serialize_result can degrade to the resource-limit
                    # envelope instead of reporting a TypeError.
                    raise
        raise TypeError(f"Type is not JSON serializable: {type(obj).__name__}")

    def json_dumps(obj: dict) -> bytes:
        return orjson.dumps(obj, default=_orjson_default)

    JSON_OUTPUT_IS_BYTES = True
except ImportError:
    import json

    def json_loads(data: bytes | str) -> dict:
        if isinstance(data, bytes):
            data = data.decode()
        return json.loads(data)

    def json_dumps(obj: dict) -> bytes:
        return json.dumps(obj).encode()

    JSON_OUTPUT_IS_BYTES = True


# Wall-clock marks for the host's trace spans, written to result.json in the
# sandbox. The jail shares the host's realtime clock, so the host can place
# them on its own timeline.
_phase_ns: dict[str, int] = {}

# Static config (read once at module load, immutable)
_API_URL = os.environ.get("TRACECAT__API_URL", "http://api:8000")
_ACTION_GATEWAY_SOCKET = os.environ.get("TRACECAT__ACTION_GATEWAY_SOCKET") or None
_CAPTURED_OUTPUT_CHAR_LIMIT = 8192
_SUPPRESSED_OUTPUT_PREVIEW_CHAR_LIMIT = 500

# The Action Gateway's pre-route capacity refusal
# (tracecat.executor.action_gateway.db_gate). Registry SDKs that predate it
# don't retry it, so the compatibility shim below adds the same retry.
_TENANT_BUSY_ERROR_CODE = "tenant_db_busy"
_TENANT_BUSY_MIN_RETRY_AFTER_SECONDS = 1.0
_TENANT_BUSY_MAX_RETRY_AFTER_SECONDS = 10.0
_SDK_CLIENT_MODULE = "tracecat_registry.sdk.client"


def _is_tenant_busy(response: Any) -> bool:
    """Whether a gateway response is the pre-route tenant-busy refusal."""
    if response.status_code != 503:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    match body:
        case {"detail": {"code": str(code)}}:
            return code == _TENANT_BUSY_ERROR_CODE
        case _:
            return False


def _tenant_busy_delay(response: Any, retries: int) -> float:
    """Jittered backoff from ``Retry-After`` (capped at 10 s) up, as the SDK does."""
    import math  # Lazy import: only needed on 429/503 retry backoff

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
    # Lazy import: random is only needed when retrying a legacy SDK's tenant-busy 503.
    import random

    ceiling = min(floor * 2 ** min(retries, 10), _TENANT_BUSY_MAX_RETRY_AFTER_SECONDS)
    return random.uniform(floor, max(floor, ceiling))


_GATEWAY_UNAVAILABLE_ATTR = "_tracecat_gateway_unavailable"


def _patch_action_gateway_sdk_client(sdk_client: ModuleType) -> None:
    """Patch a loaded legacy ``tracecat_registry.sdk.client`` module in place.

    Legacy clients get the gateway socket transport. Clients that predate the
    tenant-busy retry (locked registry artifacts keep their SDK) get it too:
    the gateway's pre-route capacity refusal is retried until the action ends.
    Current SDKs, which define ``TENANT_BUSY_ERROR_CODE``, are left alone.
    """
    if _ACTION_GATEWAY_SOCKET is None:
        return
    socket_path = _ACTION_GATEWAY_SOCKET

    # Dynamic inspection is required because locked registry artifacts may ship
    # older SDK module shapes without modern attributes.
    tracecat_client_cls = getattr(sdk_client, "TracecatClient", None)
    if tracecat_client_cls is None:
        return

    has_tenant_busy = getattr(sdk_client, "TENANT_BUSY_ERROR_CODE", None) is not None
    has_error_owner = getattr(sdk_client, "ERROR_OWNER_HEADER", None) is not None
    if has_tenant_busy and has_error_owner:
        return

    if getattr(tracecat_client_cls, "_tracecat_action_gateway_transport", False):
        return

    try:
        # Lazy imports: httpx and asyncio are only needed when patching a legacy SDK.
        import asyncio

        import httpx
    except ImportError:
        return

    if has_tenant_busy:
        # Preceding SDK already handles UDS transport, tenant-busy retries, and
        # GET db_connection_lost retries; preserve native request() and only
        # tag gateway transport / platform-5xx exceptions.
        original_request = tracecat_client_cls.request
        original_handle_error = getattr(
            tracecat_client_cls, "_handle_error_response", None
        )

        async def wrapped_request(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return await original_request(self, *args, **kwargs)
            except httpx.TransportError as exc:
                setattr(exc, _GATEWAY_UNAVAILABLE_ATTR, True)
                raise

        tracecat_client_cls.request = wrapped_request
        if original_handle_error is not None:

            def wrapped_handle_error(self: Any, response: Any) -> Any:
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
                        setattr(exc, _GATEWAY_UNAVAILABLE_ATTR, True)
                    raise

            tracecat_client_cls._handle_error_response = wrapped_handle_error
        tracecat_client_cls._tracecat_action_gateway_transport = True
        return

    has_native_transport = hasattr(tracecat_client_cls, "_request_url_and_transport")

    async def request(
        self: Any,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        if has_native_transport:
            url, transport = self._request_url_and_transport(path)
        else:
            url = f"http://tracecat-action-gateway/internal{path}"
            transport = httpx.AsyncHTTPTransport(uds=socket_path)
        request_headers = self._get_headers()
        if headers:
            request_headers.update(headers)

        async with httpx.AsyncClient(
            transport=transport,
            timeout=getattr(self, "_timeout", 120.0),
        ) as client:
            # Retry only the pre-route refusal, with no count limit; the
            # action's own timeout ends the wait.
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
                    setattr(exc, _GATEWAY_UNAVAILABLE_ATTR, True)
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
                    setattr(exc, _GATEWAY_UNAVAILABLE_ATTR, True)
                raise

        if not response.content:
            return None

        return response.json()

    tracecat_client_cls.request = request
    tracecat_client_cls._tracecat_action_gateway_transport = True


class _ActionGatewaySdkPatchingLoader:
    """Loader wrapper that applies the legacy SDK gateway shim after module exec."""

    def __init__(self, loader: Loader) -> None:
        self._loader = loader

    def create_module(self, spec: ModuleSpec) -> ModuleType | None:
        # Delegate optional PEP 451 loader hook dynamically when present.
        create = getattr(self._loader, "create_module", None)
        if create is not None:
            return create(spec)
        return None

    def exec_module(self, module: ModuleType) -> None:
        self._loader.exec_module(module)
        _patch_action_gateway_sdk_client(module)

    def __getattr__(self, name: str) -> Any:
        # Forward optional loader attributes (get_code, get_source, etc.).
        return getattr(self._loader, name)


class _ActionGatewaySdkImportHook:
    """Lazy ``sys.meta_path`` finder that patches legacy SDK clients only if imported."""

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        if fullname != _SDK_CLIENT_MODULE or _ACTION_GATEWAY_SOCKET is None:
            return None
        # Lazy import: importlib.machinery is only loaded when an action imports the SDK.
        import importlib.machinery

        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if (
            spec is not None
            and spec.loader is not None
            and hasattr(spec.loader, "exec_module")
        ):
            # Structural PEP 451 loader wrapper: avoids importing importlib.abc
            # at sandbox subprocess startup just to subclass Loader.
            spec.loader = cast("Loader", _ActionGatewaySdkPatchingLoader(spec.loader))
        return spec


def _install_process_action_gateway_sdk_import_hook() -> None:
    """Install the lazy SDK import hook for the lifetime of the runner subprocess.

    Keeping the hook installed until interpreter exit ensures background
    non-daemon threads that import ``tracecat_registry.sdk.client`` after the
    action function returns still receive the legacy gateway shim.
    """
    if _ACTION_GATEWAY_SOCKET is None:
        return
    if (loaded := sys.modules.get(_SDK_CLIENT_MODULE)) is not None:
        _patch_action_gateway_sdk_client(loaded)
        return
    if not any(
        isinstance(finder, _ActionGatewaySdkImportHook) for finder in sys.meta_path
    ):
        sys.meta_path.insert(0, _ActionGatewaySdkImportHook())


class ActionTimeoutError(TimeoutError):
    """The action function call exceeded the action's timeout."""


def _timeout_message(timeout_seconds: float) -> str:
    return f"Action execution timed out after {timeout_seconds:g}s"


async def _await_with_timeout(
    coro: Coroutine[Any, Any, Any], timeout_seconds: float | None
) -> Any:
    # Lazy import: only async actions pay the asyncio import cost.
    import asyncio

    scope = asyncio.timeout(timeout_seconds)
    try:
        async with scope:
            result = await coro
    except TimeoutError:
        # Only our own deadline is an action timeout; a TimeoutError raised by
        # the action itself propagates unchanged.
        if timeout_seconds is not None and scope.expired():
            raise ActionTimeoutError(_timeout_message(timeout_seconds)) from None
        raise
    # Blocking code in the coroutine can starve the event loop so the deadline
    # never fires. A result that arrives late is still a timeout.
    deadline = scope.when()
    late = deadline is not None and asyncio.get_running_loop().time() >= deadline
    if timeout_seconds is not None and late:
        raise ActionTimeoutError(_timeout_message(timeout_seconds))
    return result


def _call_sync_with_timeout(
    fn: Callable[..., Any], args: Mapping[str, Any], timeout_seconds: float | None
) -> Any:
    # SIGALRM interrupts blocking sync code but can only be armed from the main
    # thread; elsewhere the host's subprocess deadline is the backstop.
    if timeout_seconds is None or threading.current_thread() is not (
        threading.main_thread()
    ):
        return fn(**args)

    def _on_alarm(_signum: int, _frame: Any) -> None:
        raise ActionTimeoutError(_timeout_message(timeout_seconds))

    deadline = time.monotonic() + timeout_seconds
    previous = signal.signal(signal.SIGALRM, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, timeout_seconds)
    try:
        result = fn(**args)
    finally:
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
        finally:
            signal.signal(signal.SIGALRM, previous)
    # The action can catch the alarm's exception and carry on. A result that
    # arrives late is still a timeout.
    if time.monotonic() >= deadline:
        raise ActionTimeoutError(_timeout_message(timeout_seconds))
    return result


class _CappedTextBuffer:
    """Lightweight text buffer with a hard character cap."""

    def __init__(self, limit: int) -> None:
        self._limit = max(limit, 0)
        self._size = 0
        self._parts: list[str] = []
        self.truncated = False

    def write(self, text: str) -> int:
        if not text:
            return 0

        text_len = len(text)
        remaining = self._limit - self._size
        if remaining > 0:
            chunk = text[:remaining]
            self._parts.append(chunk)
            self._size += len(chunk)

        if text_len > remaining:
            self.truncated = True

        return text_len

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        return "".join(self._parts)


def _emit_suppressed_output_notice(
    *, stream_name: str, output: str, truncated: bool
) -> None:
    truncation_text = " (truncated)" if truncated else ""
    message = (
        f"Action emitted {stream_name} output that was suppressed"
        f"{truncation_text}: {output[:_SUPPRESSED_OUTPUT_PREVIEW_CHAR_LIMIT]}"
    )

    try:
        warnings_mod = globals().get("warnings") or importlib.import_module("warnings")

        warnings_mod.warn(message, RuntimeWarning, stacklevel=2)
    except Exception:
        try:
            sys.stderr.write(f"{message}\n")
            sys.stderr.flush()
        except Exception:
            return None


def run_action_minimal(
    action_impl: dict[str, Any],
    args: Mapping[str, Any],
    secret_env: dict[str, str],
    *,
    timeout_seconds: float | None = None,
) -> Any:
    """Run an action with minimal imports (sync, for subprocess execution).

    This is the core execution function for untrusted sandboxes.
    It does NOT import tracecat - only tracecat_registry.

    Args:
        action_impl: Action implementation metadata with:
            - type: 'udf' or 'template'
            - module: Module path for UDF (e.g., 'tracecat_registry.integrations.core.transform')
            - name: Function name for UDF (e.g., 'reshape')
            - template_definition: Template definition for template actions
        args: Pre-evaluated arguments to pass to the action
        secret_env: Flat env-ready secret mapping
        timeout_seconds: Deadline for the function call alone. Imports and
            context setup do not count toward it.

    Returns:
        The action result

    Raises:
        ValueError: If action_impl is missing required fields
        NotImplementedError: If action type is not supported
        ActionTimeoutError: If the function call exceeds timeout_seconds
    """
    impl_type = action_impl.get("type")

    if impl_type == "udf":
        return _run_udf(action_impl, args, secret_env, timeout_seconds=timeout_seconds)
    elif impl_type == "template":
        raise NotImplementedError(
            "Template actions must be orchestrated at the service layer. "
            "The minimal runner should only receive UDF invocations."
        )
    else:
        raise ValueError(f"Unknown action type: {impl_type}")


def _run_udf(
    action_impl: dict[str, Any],
    args: Mapping[str, Any],
    secret_env: dict[str, str],
    *,
    timeout_seconds: float | None = None,
) -> Any:
    """Run a UDF action by importing and calling the function."""
    module_path = action_impl.get("module")
    function_name = action_impl.get("name")

    if not module_path or not function_name:
        raise ValueError(
            f"UDF action missing module or name: module={module_path}, name={function_name}"
        )

    # Set up registry context from environment variables
    try:
        from tracecat_registry.context import RegistryContext, set_context

        registry_ctx = RegistryContext(
            workspace_id=os.environ.get("TRACECAT__WORKSPACE_ID", ""),
            workflow_id=os.environ.get("TRACECAT__WORKFLOW_ID", ""),
            run_id=os.environ.get("TRACECAT__RUN_ID", ""),
            environment=os.environ.get("TRACECAT__ENVIRONMENT", "default"),
            api_url=_API_URL,
            token=os.environ.get("TRACECAT__EXECUTOR_TOKEN", ""),
        )
        set_context(registry_ctx)
    except ImportError:
        pass  # Registry context not available

    # Set secrets in registry secrets context (required for SDK-based actions)
    secrets_token = None
    registry_secrets: ModuleType | None = None
    try:
        from tracecat_registry._internal import secrets as registry_secrets

        secrets_token = registry_secrets.set_context(
            _normalize_secret_context(secret_env)
        )
    except ImportError:
        import warnings  # Lazy import: only needed when registry secrets module is missing

        warnings.warn(
            "Could not import tracecat_registry._internal.secrets - "
            "secrets may not be available to actions",
            RuntimeWarning,
            stacklevel=2,
        )

    # Also set env vars for backwards compatibility with actions that read env directly
    _set_env_secrets(secret_env)

    try:
        # Import the module from tracecat_registry
        mod = importlib.import_module(module_path)
        fn = getattr(mod, function_name)
        _phase_ns["imported"] = time.time_ns()

        # Check if async without importing inspect (dis/opcode/tokenize) for
        # plain functions; fall back to inspect for wrapped/partial callables.
        if _is_coroutine_function(fn):
            import asyncio  # Lazy import: only needed for async UDFs

            return asyncio.run(_await_with_timeout(fn(**args), timeout_seconds))
        else:
            return _call_sync_with_timeout(fn, args, timeout_seconds)
    finally:
        _phase_ns["called"] = time.time_ns()
        # Reset secrets context
        if registry_secrets is not None and secrets_token is not None:
            registry_secrets.reset_context(secrets_token)
        # Clean up environment variables
        _clear_env_secrets(secret_env)


_CO_COROUTINE = 0x80


def _is_coroutine_function(fn: Any) -> bool:
    """Detect async UDFs (including marked/partial callables) without eager inspect."""
    if hasattr(fn, "_is_coroutine_marker"):
        return True
    # getattr: arbitrary callables (partials, callable objects) may not expose __code__.
    code = getattr(fn, "__code__", None)
    if code is not None and not hasattr(fn, "__wrapped__"):
        return bool(code.co_flags & _CO_COROUTINE)
    import inspect  # Lazy import: fallback for wrapped or partial callables

    return inspect.iscoroutinefunction(fn)


def _stringify_secret_env_value(key: str, value: Any) -> str | None:
    """Return a string env value or fail closed with key/type context."""
    if value is None:
        return None
    try:
        return str(value)
    except Exception as exc:
        raise TypeError(
            f"Failed to stringify secret env value for {key!r} ({type(value).__name__})"
        ) from exc


def _normalize_secret_context(secret_env: Mapping[str, Any]) -> dict[str, str]:
    """Normalize secrets for registry ContextVar consumers that expect strings."""
    normalized: dict[str, str] = {}
    for key, value in secret_env.items():
        if (secret_str := _stringify_secret_env_value(key, value)) is not None:
            normalized[key] = secret_str
    return normalized


def _set_env_secrets(secret_env: Mapping[str, Any]) -> None:
    """Set secret environment variables."""
    for key, value in secret_env.items():
        if (secret_str := _stringify_secret_env_value(key, value)) is not None:
            os.environ[key] = secret_str


def _clear_env_secrets(secret_env: Mapping[str, Any]) -> None:
    """Remove secret environment variables."""
    for key in secret_env:
        os.environ.pop(key, None)


def _collect_secret_mask_values(secret_env: Mapping[str, Any]) -> set[str]:
    """Normalize env values into mask candidates, failing closed on bad __str__."""
    mask_values: set[str] = set()
    if not secret_env:
        return mask_values
    import json  # Lazy import: only needed when secrets must be JSON-escaped for masking

    for key, value in secret_env.items():
        if not (secret_str := _stringify_secret_env_value(key, value)):
            continue
        # Exceptions and JSON escape secrets; mask the unquoted interiors too.
        mask_values.update(
            (
                secret_str,
                repr(secret_str)[1:-1],
                ascii(secret_str)[1:-1],
                json.dumps(secret_str)[1:-1],
                json.dumps(secret_str, ensure_ascii=False)[1:-1],
            )
        )
    return mask_values


def main_minimal(input_data: dict[str, Any]) -> dict[str, Any]:
    """Main entry point for minimal runner.

    Args:
        input_data: Dict containing:
            - resolved_context: ResolvedContext with action_impl and evaluated_args
            - secret_env: Flat env-ready secret mapping
            - secret_mask_values: Observed secret-derived diagnostic representations
            - input: RunActionInput (for metadata only)
            - timeout_seconds: Optional deadline for the action function call

    Returns:
        Dict with 'success', 'result', and optionally 'error'
    """
    action_impl: dict[str, Any] | None = None
    secret_env: dict[str, str] = input_data.get("secret_env", {})
    mask_values: set[str] = set()
    mask_pattern: re.Pattern[str] | None = None

    def redact(text: str) -> str:
        nonlocal mask_pattern
        if not text or not mask_values:
            return text
        if mask_pattern is None:
            re_mod = globals().get("re") or importlib.import_module("re")

            # Successful, quiet actions never need a diagnostic matcher.
            # Include the replacement token to keep short-mask passes idempotent.
            mask_pattern = re_mod.compile(
                "|".join(
                    re_mod.escape(value)
                    for value in sorted(mask_values | {"***"}, key=len, reverse=True)
                    if value
                )
            )
        return mask_pattern.sub("***", text)

    try:
        mask_values.update(input_data.get("secret_mask_values", ()))
        mask_values.update(_collect_secret_mask_values(secret_env))
        # Extract what we need from resolved_context
        resolved_context = input_data.get("resolved_context", {})
        action_impl = resolved_context.get("action_impl")
        evaluated_args = resolved_context.get("evaluated_args", {})

        if not action_impl:
            raise ValueError("Missing action_impl in resolved_context")

        if evaluated_args is None:
            raise ValueError("Missing evaluated_args in resolved_context")

        # Run the action with pre-evaluated args.
        # Capture action-level stdout/stderr to prevent protocol corruption.
        # The direct executor parses this process stdout as JSON bytes.
        action_stdout = _CappedTextBuffer(_CAPTURED_OUTPUT_CHAR_LIMIT)
        action_stderr = _CappedTextBuffer(_CAPTURED_OUTPUT_CHAR_LIMIT)
        with (
            contextlib.redirect_stdout(action_stdout),
            contextlib.redirect_stderr(action_stderr),
        ):
            result = run_action_minimal(
                action_impl,
                evaluated_args,
                secret_env,
                timeout_seconds=input_data.get("timeout_seconds"),
            )

        # Mask secret values in captured output to prevent leaking credentials
        if captured_stdout := action_stdout.getvalue().strip():
            _emit_suppressed_output_notice(
                stream_name="stdout",
                output=redact(captured_stdout),
                truncated=action_stdout.truncated,
            )
        if captured_stderr := action_stderr.getvalue().strip():
            _emit_suppressed_output_notice(
                stream_name="stderr",
                output=redact(captured_stderr),
                truncated=action_stderr.truncated,
            )

        return {"success": True, "result": result}

    except Exception as e:
        if (limit := resource_limit_from_error(e)) is not None:
            # Skip the traceback walk, which needs memory the process may not
            # have, and report a structured code so the host classifies the
            # failure without inspecting error text. Release the frames first:
            # the action's own locals are what exhausted the cap.
            release_exception_chain(e)
            return _resource_limit_envelope(
                limit,
                action_name=_action_display_name(action_impl),
            )

        import traceback

        # Extract traceback info for ExecutorActionErrorInfo compatibility
        tb = traceback.extract_tb(e.__traceback__)
        last_frame = tb[-1] if tb else None

        try:
            message = redact(str(e))
        except Exception as masking_error:
            # Lazy compilation can exhaust memory while handling an action
            # failure. Preserve the runner's structured resource-limit response.
            if (limit := resource_limit_from_error(masking_error)) is None:
                raise
            release_exception_chain(masking_error)
            return _resource_limit_envelope(
                limit, action_name=_action_display_name(action_impl)
            )

        envelope: dict[str, Any] = {
            "success": False,
            "result": None,
            "error": {
                "type": type(e).__name__,
                "message": message,
                "action_name": _action_display_name(action_impl),
                "filename": last_frame.filename if last_frame else "<unknown>",
                "function": last_frame.name if last_frame else "<unknown>",
                "lineno": last_frame.lineno if last_frame else None,
            },
        }
        if _is_gateway_unavailable_error(e):
            envelope["error_code"] = "platform_gateway_unavailable"
        return envelope


def _is_gateway_unavailable_error(error: BaseException) -> bool:
    """Return whether ``error`` or its chain is a platform gateway error.

    Reads ``sys.modules`` instead of importing ``tracecat_registry`` so
    actions that never use the SDK pay no import cost. Also recognizes
    legacy-SDK transport/platform-5xx errors tagged by the compatibility shim.
    """
    sdk_exceptions = sys.modules.get("tracecat_registry.sdk.exceptions")
    # Dynamic lookup avoids importing the SDK on actions that never load it.
    gateway_error_cls = (
        getattr(sdk_exceptions, "TracecatGatewayUnavailableError", None)
        if sdk_exceptions is not None
        else None
    )
    has_gateway_cls = isinstance(gateway_error_cls, type)
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, _GATEWAY_UNAVAILABLE_ATTR, False) is True:
            return True
        if has_gateway_cls and isinstance(current, gateway_error_cls):
            return True
        for following in (current.__cause__, current.__context__):
            if following is not None:
                pending.append(following)
    return False


def resource_limit_from_error(
    error: BaseException,
) -> Literal["memory", "file_size"] | None:
    """Identify allocation or file-size failures through serializer wrappers.

    Python ignores SIGXFSZ by default, so RLIMIT_FSIZE surfaces as EFBIG
    rather than a signal exit. Pydantic and orjson can wrap these exceptions;
    inspect both cause links without relying on error-message text.
    """
    seen: set[int] = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, MemoryError):
            return "memory"
        if isinstance(current, OSError):
            if current.errno == errno.ENOMEM:
                return "memory"
            if current.errno == errno.EFBIG:
                return "file_size"
        for following in (current.__context__, current.__cause__):
            if following is not None:
                pending.append(following)
    return None


def release_exception_chain(error: BaseException) -> None:
    """Drop the tracebacks, and the chain itself, of ``error`` and its causes.

    A traceback keeps its frames alive, and a frame's locals can be the very
    object that exhausted memory. Clearing only the outermost one is not
    enough: orjson reports a failure inside its ``default`` hook as its own
    error, so the frame still holding the oversized object hangs off
    ``__cause__`` rather than off the exception that was caught.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [error]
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


def serialize_result(result: dict[str, Any], input_data: dict[str, Any]) -> bytes:
    """Serialize the runner result, recovering structured resource failures.

    An action whose return value fits under the address-space cap can still
    exhaust it while being serialized, and that ``MemoryError`` is raised after
    ``main_minimal`` has already returned. Without this the process would die
    before writing ``result.json`` and the failure would degrade to a generic
    workload error, losing the resource-limit code.
    """
    try:
        return json_dumps(result)
    except Exception as exc:
        if (limit := resource_limit_from_error(exc)) is None:
            raise
        # Drop the oversized result, and every frame still pinning it through
        # the serializer's locals, before allocating anything else.
        release_exception_chain(exc)
        result.clear()
        return json_dumps(
            _resource_limit_envelope(
                limit,
                action_name=_action_display_name(
                    input_data.get("resolved_context", {}).get("action_impl")
                ),
            )
        )


def _resource_limit_envelope(
    limit: Literal["memory", "file_size"], *, action_name: str
) -> dict[str, Any]:
    """Build a small structured envelope for an exhausted resource limit.

    Allocates only small, fixed-size values so it stays usable in a process
    that has already exhausted its address space.

    The message stays neutral about where the memory ran out. This runner also
    executes unjailed, under the default direct backend, where no address-space
    rlimit exists; the host names the cap only on the sandboxed path, from
    ``sandbox_resource_limit_message()``, and the direct path drops
    ``error_code`` and surfaces this message as an ordinary action failure.
    """
    return {
        "success": False,
        "result": None,
        "error": {
            "type": "MemoryError" if limit == "memory" else "OSError",
            "message": (
                "Action ran out of memory"
                if limit == "memory"
                else "Action exceeded the file size limit"
            ),
            "action_name": action_name,
            "filename": "<sandbox>",
            "function": "run_action_minimal",
            "lineno": None,
        },
        "error_code": "resource_limit_exceeded",
    }


def write_result_file(output_path: Path | str, result_bytes: bytes) -> None:
    """Replace a result that exceeds RLIMIT_FSIZE with a small error envelope."""

    def _write(data: bytes) -> None:
        if isinstance(output_path, str):
            with open(output_path, "wb") as handle:
                handle.write(data)
        else:
            output_path.write_bytes(data)

    try:
        _write(result_bytes)
    except OSError as exc:
        if exc.errno != errno.EFBIG:
            raise
        _write(
            json_dumps(_resource_limit_envelope("file_size", action_name="<unknown>"))
        )


def _action_display_name(action_impl: dict[str, Any] | None) -> str:
    """Build the action name reported in a structured runner error."""
    if not action_impl:
        return "<unknown>"
    module = action_impl.get("module", "")
    name = action_impl.get("name", "")
    if module and name:
        return f"{module}.{name}"
    if name:
        return name
    return "<unknown>"


def _enforce_nproc_limit() -> None:
    """Cap the sandbox's process count via RLIMIT_NPROC.

    nsjail cannot enforce rlimit_nproc when it creates a user namespace
    (clone_newuser), so the host injects the configured limit via
    TRACECAT__SANDBOX_RLIMIT_NPROC and this trusted runner applies it before
    any untrusted code runs. Lowering a hard rlimit is permitted for
    unprivileged processes, and the limit is enforced per real UID, which
    covers every process in the sandbox.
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
        already_capped = 0 <= current_hard <= limit if finite else 0 < _soft <= limit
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


def __getattr__(name: str) -> Any:
    """Lazy module attributes for callers/tests expecting ``re`` or ``warnings``."""
    if name in ("re", "warnings"):
        mod = importlib.import_module(name)
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    """Standalone entry point for subprocess execution."""
    import sys

    _phase_ns["main"] = time.time_ns()

    # httpx imports its optional CLI (httpx._main -> rich, click, pygments)
    # whenever those packages are installed, ~40 ms per sandbox start. Actions
    # never use the CLI; a None entry makes that import raise ImportError, so
    # httpx falls back to its stub `main`. Set only here, never at module
    # import, because the executor process also imports this module.
    sys.modules.setdefault("httpx._main", cast(ModuleType, None))

    # Install once for the subprocess lifetime so background non-daemon threads
    # importing a legacy SDK after the action returns still get patched.
    _install_process_action_gateway_sdk_import_hook()

    _enforce_nproc_limit()

    # Determine input source: file (sandbox) or stdin (direct)
    input_path_str = "/work/input.json"
    output_path_str = "/work/result.json"

    # A large enough payload can exhaust the cap while it is being read or
    # decoded, before main_minimal's handlers exist. Dying here would leave no
    # result.json and report a generic workload failure for what really was
    # the memory limit.
    try:
        if os.path.exists(input_path_str):
            with open(input_path_str, "rb") as _f:
                input_data = json_loads(_f.read())
            use_file_io = True
        else:
            input_bytes = sys.stdin.buffer.read()
            input_data = json_loads(input_bytes)
            use_file_io = False
    except Exception as exc:
        if (limit := resource_limit_from_error(exc)) is None:
            raise
        release_exception_chain(exc)
        envelope = json_dumps(
            _resource_limit_envelope(
                limit,
                action_name="<unknown>",
            )
        )
        if os.path.exists(input_path_str):
            with open(output_path_str, "wb") as _f:
                _f.write(envelope)
        else:
            sys.stdout.buffer.write(envelope)
            sys.stdout.buffer.flush()
        raise SystemExit(1) from None

    _phase_ns["input_loaded"] = time.time_ns()

    # Run the action
    result = main_minimal(input_data)
    if use_file_io:
        # Only the sandbox host reads the marks; direct stdout stays unchanged.
        result["phase_ns"] = _phase_ns

    # Output result
    result_bytes = serialize_result(result, input_data)

    if use_file_io:
        write_result_file(output_path_str, result_bytes)
    else:
        sys.stdout.buffer.write(result_bytes)
        sys.stdout.buffer.flush()
