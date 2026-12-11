"""HTTP clients for caller-controlled destinations on the trusted backend.

Resolve and validate at the socket boundary, then dial the validated numeric IP.
HTTPcore retains the original origin for connection pooling, Host and TLS SNI.
These clients must not be used for trusted internal API or gateway traffic.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import ssl
import threading
import time
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

import anyio
import httpcore
import httpcore2
import httpx
import httpx2
from httpcore._backends.anyio import AnyIOBackend
from httpcore2 import AnyIOBackend as HTTPCore2AnyIOBackend

from tracecat import config
from tracecat.network import DisallowedUrlError, is_disallowed_address

type SocketOption = (
    tuple[int, int, int]
    | tuple[int, int, bytes | bytearray]
    | tuple[int, int, None, int]
)


class OutboundRequestDenied(DisallowedUrlError):
    """A deterministic policy rejection, not a retryable upstream failure."""

    # LiteLLM's HTTP handler preserves this status when wrapping exceptions.
    status_code = 403


class OutboundNetworkBackend(httpcore.AsyncNetworkBackend):
    """Validate every DNS answer and connect without resolving the host again."""

    # The pool maps only its own httpcore generation's exceptions.
    _connect_error: type[Exception] = httpcore.ConnectError
    _connect_timeout: type[Exception] = httpcore.ConnectTimeout

    def __init__(self) -> None:
        self._backend: Any = AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            # DNS and all address attempts share the connection timeout budget.
            async with asyncio.timeout(timeout):
                addresses = await resolve_outbound_addresses(host, port)
                return await self._connect_addresses(
                    addresses,
                    port,
                    timeout,
                    local_address,
                    tuple(socket_options) if socket_options is not None else None,
                )
        except TimeoutError as exc:
            raise self._connect_timeout("Outbound connection timed out") from exc

    async def _connect_addresses(
        self,
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address],
        port: int,
        timeout: float | None,
        local_address: str | None,
        socket_options: tuple[SocketOption, ...] | None,
    ) -> httpcore.AsyncNetworkStream:
        connected: httpcore.AsyncNetworkStream | None = None
        errors: list[Exception] = []
        caller = asyncio.current_task()
        cancellation_count = caller.cancelling() if caller is not None else 0

        async def attempt(address: str, done: anyio.Event) -> None:
            nonlocal connected
            try:
                stream = await self._backend.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (self._connect_error, self._connect_timeout) as exc:
                errors.append(exc)
            else:
                if connected is None:
                    connected = stream
                    group.cancel_scope.cancel()
                else:
                    # A competing connection may complete as cancellation arrives.
                    with anyio.CancelScope(shield=True):
                        await stream.aclose()
            finally:
                done.set()

        try:
            async with anyio.create_task_group() as group:
                for address in addresses:
                    done = anyio.Event()
                    group.start_soon(attempt, str(address), done)
                    # Preserve failover without repeating DNS resolution. A
                    # failed attempt starts the next immediately; a stalled one
                    # gets a short head start, all within the caller's deadline.
                    with anyio.move_on_after(0.25):
                        await done.wait()
            # Our winner cancels the task group's scope. Preserve a concurrent
            # external cancellation even if that scope consumed its exception.
            if caller is not None and caller.cancelling() > cancellation_count:
                raise asyncio.CancelledError
        except BaseException:
            if connected is not None:
                with anyio.CancelScope(shield=True):
                    await connected.aclose()
            raise

        if connected is not None:
            return connected
        raise errors[-1]

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class OutboundHTTPX2NetworkBackend(OutboundNetworkBackend):
    """The same egress policy for httpx2 pools, used by MCP SDK clients."""

    _connect_error = httpcore2.ConnectError
    _connect_timeout = httpcore2.ConnectTimeout

    def __init__(self) -> None:
        self._backend = HTTPCore2AnyIOBackend()


async def resolve_outbound_addresses(
    host: str, port: int
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve a host and reject the whole result if any address is prohibited."""
    if "%" in host:
        raise OutboundRequestDenied("Scoped addresses are not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
            )
            addresses = list(
                dict.fromkeys(ipaddress.ip_address(i[4][0]) for i in infos)
            )
        except (OSError, UnicodeError, ValueError) as exc:
            raise OutboundRequestDenied("Host could not be resolved") from exc
    else:
        addresses = [literal]
    if not addresses:
        raise OutboundRequestDenied("Host could not be resolved")
    for address in addresses:
        # Classify mapped IPv4 identically to its native IPv4 representation.
        effective = (
            address.ipv4_mapped or address
            if isinstance(address, ipaddress.IPv6Address)
            else address
        )
        allowed = any(
            effective in network
            for network in config.TRACECAT__OUTBOUND_ALLOWED_PRIVATE_CIDRS
        )
        if is_disallowed_address(effective) and not allowed:
            raise OutboundRequestDenied("Host is not allowed")
    return addresses


def _validate_url(url: httpx.URL | httpx2.URL) -> None:
    if url.scheme not in {"http", "https"} or not url.host:
        raise OutboundRequestDenied("URL must use HTTP or HTTPS and include a host")
    if url.userinfo or "%" in url.host:
        raise OutboundRequestDenied(
            "URL credentials and scoped addresses are not allowed"
        )


def _origin(url: httpx.URL | httpx2.URL) -> tuple[str, str, int]:
    return url.scheme, url.host, url.port or (443 if url.scheme == "https" else 80)


TUNNEL_PROXY_ENV = "TRACECAT__TUNNEL_PROXY_URL"
"""Set by the executor only for tunneled actions; never read from user input."""


def tunnel_proxy_url() -> str | None:
    """Return the tunnel gateway proxy URL when running a tunneled action."""
    return os.environ.get(TUNNEL_PROXY_ENV) or None


type _CAPathSignature = (
    tuple[int, int, int] | tuple[tuple[str, int, int, int], ...] | None
)

_CA_DIR_SIGNATURE_TTL_SECONDS = 5.0
_CA_DIR_SIGNATURE_CACHE_MAX_SIZE = 16
_ca_dir_signature_cache: dict[str, tuple[float, _CAPathSignature]] = {}


def _ca_signature_clock() -> float:
    return time.monotonic()


def _ca_path_signature(path: str) -> _CAPathSignature:
    """Return a filesystem stat signature so in-place CA rotations miss the cache.

    For ``SSL_CERT_FILE``, returns ``(ino, mtime_ns, size)``. For ``SSL_CERT_DIR``,
    fingerprints every entry (following symlinks) because overwriting a hashed CA
    file in place does not change the parent directory's own mtime or size, and
    bounds rescans to ``_CA_DIR_SIGNATURE_TTL_SECONDS`` so hot async paths do not
    re-scan CA directories on every transport construction.
    """
    if not path:
        return None
    now = _ca_signature_clock()
    cached = _ca_dir_signature_cache.get(path)
    if cached is not None and now < cached[0]:
        return cached[1]
    try:
        st = os.stat(path)
    except OSError:
        _ca_dir_signature_cache.pop(path, None)
        return None
    if os.path.isdir(path):
        entries: list[tuple[str, int, int, int]] = []
        try:
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        entry_st = entry.stat(follow_symlinks=True)
                    except OSError:
                        continue
                    entries.append(
                        (
                            entry.name,
                            entry_st.st_ino,
                            entry_st.st_mtime_ns,
                            entry_st.st_size,
                        )
                    )
        except OSError:
            _ca_dir_signature_cache.pop(path, None)
            return None
        entries.sort()
        sig: _CAPathSignature = tuple(entries)
        if len(_ca_dir_signature_cache) >= _CA_DIR_SIGNATURE_CACHE_MAX_SIZE:
            _ca_dir_signature_cache.clear()
        _ca_dir_signature_cache[path] = (now + _CA_DIR_SIGNATURE_TTL_SECONDS, sig)
        return sig
    return (st.st_ino, st.st_mtime_ns, st.st_size)


@lru_cache(maxsize=64)
def _cached_default_ssl_context(
    ssl_cert_file: str,
    ssl_cert_file_sig: _CAPathSignature,
    ssl_cert_dir: str,
    ssl_cert_dir_sig: _CAPathSignature,
    ssl_keylog_file: str,
    http2: bool,
    thread_id: int,
) -> ssl.SSLContext:
    """Return a per-thread, read-only default SSLContext matching verify=True, trust_env=True.

    Keyed on the operator CA and TLS keylog env vars, their filesystem stat
    signatures (so in-place ConfigMap/Secret rotations take effect without
    restarting pods), ``http2`` (because httpcore sets ALPN protocols per
    protocol mode), and ``thread_id`` (so concurrent threads cannot race
    ``set_alpn_protocols`` against ``SSL_new`` on a shared ``SSLContext``).

    Invariant: callers must never mutate the returned ``SSLContext`` (for
    example via ``load_cert_chain``, ``load_verify_locations``, or changing
    ``verify_mode``/``check_hostname``). Transports with ``cert=`` bypass this
    cache and construct a private context.
    """
    del (
        ssl_cert_file,
        ssl_cert_file_sig,
        ssl_cert_dir,
        ssl_cert_dir_sig,
        ssl_keylog_file,
        http2,
        thread_id,
    )
    return httpx.create_ssl_context(verify=True, trust_env=True)


def _resolve_default_verify(kwargs: dict[str, Any]) -> None:
    """Trust operator CA bundles without enabling env proxies.

    Explicit verify contexts/paths retain their normal precedence. Client certs
    skip the cache because the cert chain is loaded onto the context in place.
    """
    if kwargs.get("verify", True) is not True:
        return
    if kwargs.get("cert"):
        kwargs["verify"] = httpx.create_ssl_context(verify=True, trust_env=True)
        return
    ssl_cert_file = os.environ.get("SSL_CERT_FILE") or ""
    ssl_cert_dir = os.environ.get("SSL_CERT_DIR") or ""
    ssl_keylog_file = os.environ.get("SSLKEYLOGFILE") or ""
    kwargs["verify"] = _cached_default_ssl_context(
        ssl_cert_file,
        _ca_path_signature(ssl_cert_file),
        ssl_cert_dir,
        _ca_path_signature(ssl_cert_dir),
        ssl_keylog_file,
        bool(kwargs.get("http2", False)),
        threading.get_ident(),
    )


def _check_request_origin(
    url: httpx.URL | httpx2.URL, origin: tuple[str, str, int] | None
) -> None:
    _validate_url(url)
    if origin is not None and _origin(url) != origin:
        raise OutboundRequestDenied("Cross-origin outbound requests are not allowed")


def _check_redirect_target(
    request_url: httpx.URL | httpx2.URL, target: httpx.URL | httpx2.URL
) -> None:
    _validate_url(target)
    if _origin(target) != _origin(request_url):
        raise OutboundRequestDenied("Cross-origin outbound redirects are not allowed")


_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})


class OutboundHTTPTransport(httpx.AsyncHTTPTransport):
    """HTTPX transport with socket-level egress policy and optional origin binding.

    In a tunneled action every request goes to the tunnel gateway instead. The
    gateway's exact host/port allowlist decides which targets are reachable, so
    the local address check is skipped; URL and origin checks still apply.
    """

    def __init__(
        self,
        *,
        origin_url: str | None = None,
        tunnel_proxy: str | None = None,
        **kwargs: Any,
    ) -> None:
        # HTTPX exposes no public constructor-options type. The factory below
        # forwards only TLS, protocol and pool options, never proxy or UDS.
        _resolve_default_verify(kwargs)
        if tunnel_proxy is not None:
            kwargs["proxy"] = httpx.Proxy(tunnel_proxy)
        super().__init__(trust_env=False, **kwargs)
        self._origin = None
        if origin_url is not None:
            url = httpx.URL(origin_url)
            _validate_url(url)
            self._origin = _origin(url)
        # HTTPX 0.28.1 does not expose HTTPcore's network_backend argument.
        # Set it before any connection exists, keeping HTTPX's TLS setup,
        # streaming adapter and exception mapping. Covered by socket-level tests.
        if tunnel_proxy is None:
            self._pool._network_backend = OutboundNetworkBackend()  # ty: ignore[invalid-assignment]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        _check_request_origin(request.url, self._origin)
        response = await super().handle_async_request(request)
        if response.status_code in _REDIRECT_STATUS_CODES:
            location = response.headers.get("location")
            if location is not None:
                try:
                    _check_redirect_target(request.url, request.url.join(location))
                except (DisallowedUrlError, httpx.InvalidURL):
                    await response.aclose()
                    raise
        return response


class OutboundHTTPX2Transport(httpx2.AsyncHTTPTransport):
    """``OutboundHTTPTransport`` for httpx2 clients, which the MCP SDK requires."""

    def __init__(
        self,
        *,
        origin_url: str | None = None,
        tunnel_proxy: str | None = None,
        **kwargs: Any,
    ) -> None:
        _resolve_default_verify(kwargs)
        if tunnel_proxy is not None:
            kwargs["proxy"] = httpx2.Proxy(tunnel_proxy)
        super().__init__(trust_env=False, **kwargs)
        self._origin = None
        if origin_url is not None:
            url = httpx2.URL(origin_url)
            _validate_url(url)
            self._origin = _origin(url)
        if tunnel_proxy is None:
            self._pool._network_backend = OutboundHTTPX2NetworkBackend()  # ty: ignore[invalid-assignment]

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        _check_request_origin(request.url, self._origin)
        response = await super().handle_async_request(request)
        if response.status_code in _REDIRECT_STATUS_CODES:
            location = response.headers.get("location")
            if location is not None:
                try:
                    _check_redirect_target(request.url, request.url.join(location))
                except (DisallowedUrlError, httpx2.InvalidURL):
                    await response.aclose()
                    raise
        return response


def _split_outbound_client_options(kwargs: dict[str, Any]) -> dict[str, Any]:
    if any(key in kwargs for key in ("transport", "mounts", "proxy")):
        raise ValueError("Outbound clients do not support transport or proxy overrides")
    if kwargs.pop("trust_env", False):
        raise ValueError("Outbound clients do not support environment proxies")
    return {
        key: kwargs.pop(key)
        for key in ("verify", "cert", "http1", "http2", "limits")
        if key in kwargs
    }


def create_outbound_http_client(
    *,
    origin_url: str | None = None,
    tunnel_proxy: str | None = None,
    **kwargs: Any,
) -> httpx.AsyncClient:
    """Create a direct HTTP client whose network policy cannot be overridden.

    ``origin_url`` binds all requests, including redirects and SSE message URLs,
    to one origin. Use it whenever the client carries credentials for one server.
    ``tunnel_proxy`` sends every request through a tunnel gateway. Shared
    services (api, agent-executor) must pass it per client; otherwise the
    executor's per-action tunnel environment applies.
    Extra HTTPX options use Any because HTTPX exposes no public constructor
    options type; transport/proxy overrides are deliberately rejected.
    """
    transport_options = _split_outbound_client_options(kwargs)
    return httpx.AsyncClient(
        transport=OutboundHTTPTransport(
            origin_url=origin_url,
            tunnel_proxy=tunnel_proxy or tunnel_proxy_url(),
            **transport_options,
        ),
        trust_env=False,
        **kwargs,
    )


def create_outbound_httpx2_client(
    *,
    origin_url: str | None = None,
    tunnel_proxy: str | None = None,
    **kwargs: Any,
) -> httpx2.AsyncClient:
    """``create_outbound_http_client`` for httpx2, with the same egress policy."""
    transport_options = _split_outbound_client_options(kwargs)
    return httpx2.AsyncClient(
        transport=OutboundHTTPX2Transport(
            origin_url=origin_url,
            tunnel_proxy=tunnel_proxy or tunnel_proxy_url(),
            **transport_options,
        ),
        trust_env=False,
        **kwargs,
    )
