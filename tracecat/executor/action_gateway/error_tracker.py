"""Host-side attestation for Action Gateway platform failures.

Jailed action code writes its own result envelope, so the host must never
promote a claimed ``platform_gateway_unavailable`` error to platform ownership
on the sandbox's word alone. The Action Gateway records a digest of the
caller's signed executor token whenever it emits a platform-owned 5xx response,
and the host corroborates claims against that record or a direct UDS probe.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import threading
from collections import OrderedDict
from pathlib import Path

ACTION_GATEWAY_ERROR_OWNER_HEADER = "X-Tracecat-Error-Owner"
ACTION_GATEWAY_PLATFORM_ERROR_OWNER = "platform"
GATEWAY_ADMISSION_REFUSED_SCOPE_KEY = "tracecat.gateway_admission_refused"

_MAX_TRACKED_TOKENS = 1024
_UDS_PROBE_TIMEOUT_SECONDS = 0.5

_lock = threading.Lock()
_recorded_token_digests: OrderedDict[str, None] = OrderedDict()


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def record_platform_gateway_error(token: str) -> None:
    """Record that the Action Gateway returned a platform 5xx for ``token``."""
    if not token:
        return
    digest = _token_digest(token)
    with _lock:
        _recorded_token_digests[digest] = None
        _recorded_token_digests.move_to_end(digest)
        while len(_recorded_token_digests) > _MAX_TRACKED_TOKENS:
            _recorded_token_digests.popitem(last=False)


def has_recorded_platform_gateway_error(token: str | None) -> bool:
    """Return whether the Action Gateway recorded a platform 5xx for ``token``."""
    if not token:
        return False
    digest = _token_digest(token)
    with _lock:
        return digest in _recorded_token_digests


def clear_recorded_platform_gateway_errors() -> None:
    """Clear recorded gateway errors (for test isolation)."""
    with _lock:
        _recorded_token_digests.clear()


async def is_gateway_socket_unavailable(socket_path: Path | None) -> bool:
    """Asynchronously probe the host-side Action Gateway Unix socket."""
    if socket_path is None:
        return False
    if not socket_path.exists():
        return True
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(socket_path)),
            timeout=_UDS_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, TimeoutError):
        return True
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return False


async def confirm_platform_gateway_unavailable(
    *,
    executor_token: str | None,
    socket_path: Path | None,
) -> bool:
    """Confirm a sandbox's Action Gateway failure claim on the host side.

    Returns True only when either this worker's Action Gateway actually
    returned a platform-owned 5xx for ``executor_token``, or the host-side
    Action Gateway socket itself is missing or unreachable.
    """
    if has_recorded_platform_gateway_error(executor_token):
        return True
    return await is_gateway_socket_unavailable(socket_path)
