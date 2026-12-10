"""Tests for SizedMemoryCache."""

import asyncio
import multiprocessing
import ssl
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.connection import Connection
from typing import Any, cast

import pytest
from aiobotocore.response import AioReadTimeoutError
from aiohttp import (
    ClientConnectionError,
    ClientConnectorDNSError,
    ClientConnectorError,
    ClientPayloadError,
    ClientSSLError,
    ServerDisconnectedError,
    ServerFingerprintMismatch,
    ServerTimeoutError,
    SocketTimeoutError,
)
from aiohttp.client_reqrep import ConnectionKey
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    HTTPClientError,
    IncompleteReadError,
    ProxyConnectionError,
    ReadTimeoutError,
    ResponseStreamingError,
    SSLError,
)

from tracecat.storage.utils import (
    SizedMemoryCache,
    cached_blob_download,
    is_retryable_storage_transport_error,
)

_S3_ENDPOINT = "https://s3.us-east-1.amazonaws.com"
_CONN_KEY = ConnectionKey(
    "s3.us-east-1.amazonaws.com", 443, True, True, None, None, None
)


def _s3_client_error(
    *,
    status_code: int | None = None,
    code: str | None = None,
    response_metadata: object = ...,
) -> ClientError:
    response: dict[str, Any] = {}
    if status_code is not None:
        response["ResponseMetadata"] = {
            "RequestId": "test-request-id",
            "HostId": "test-host-id",
            "HTTPStatusCode": status_code,
            "HTTPHeaders": {},
            "RetryAttempts": 0,
        }
    if code is not None:
        response["Error"] = {"Code": code}
    err = ClientError(error_response=cast(Any, response), operation_name="GetObject")
    if response_metadata is not ...:
        cast(dict[str, Any], err.response)["ResponseMetadata"] = response_metadata
    return err


def _ssl_error_with_aiohttp_context() -> SSLError:
    try:
        try:
            raise ClientSSLError(_CONN_KEY, OSError("certificate verify failed"))
        except ClientSSLError as cause:
            raise SSLError(endpoint_url=_S3_ENDPOINT, error=cause)  # noqa: B904
    except SSLError as exc:
        return exc


def _endpoint_error_wrapping_fingerprint_mismatch() -> EndpointConnectionError:
    """Build the aiobotocore chain when ServerFingerprintMismatch hits ClientConnectionError."""
    try:
        try:
            raise ServerFingerprintMismatch(
                b"expected", b"got", "s3.us-east-1.amazonaws.com", 443
            )
        except ServerFingerprintMismatch as cause:
            raise EndpointConnectionError(endpoint_url=_S3_ENDPOINT) from cause
    except EndpointConnectionError as exc:
        return exc


def _streaming_error_wrapping_client_ssl() -> ResponseStreamingError:
    """Build the aiobotocore chain when ClientSSLError occurs mid-stream."""
    try:
        try:
            raise ClientSSLError(_CONN_KEY, OSError("tls renegotiation failed"))
        except ClientSSLError as cause:
            raise ResponseStreamingError(error=cause)  # noqa: B904
    except ResponseStreamingError as exc:
        return exc


def _http_client_error_wrapping_stdlib_ssl() -> HTTPClientError:
    try:
        try:
            raise ssl.SSLError("TLSV1_ALERT_UNKNOWN_CA")
        except ssl.SSLError as cause:
            raise HTTPClientError(error=cause)  # noqa: B904
    except HTTPClientError as exc:
        return exc


def _run_shared_cache_lock_contention_probe(result_connection: Connection) -> None:
    try:
        worker_count = 3
        cache = SizedMemoryCache(max_bytes=2048, ttl=300.0)
        lock_acquired = threading.Event()
        release_lock = threading.Event()
        start_barrier = threading.Barrier(worker_count + 1)
        workers_attempting_cache_access = threading.Semaphore(0)

        def hold_cache_lock() -> None:
            # This intentionally touches the lock internals: the regression is
            # reintroducing an event-loop-bound lock on this process-global cache.
            with cache._lock:
                lock_acquired.set()
                assert release_lock.wait(timeout=5)

        async def exercise_cache(worker_id: int) -> None:
            start_barrier.wait(timeout=5)
            workers_attempting_cache_access.release()

            key = f"key-{worker_id}"
            value = f"value-{worker_id}".encode()
            await cache.set(key, value)
            assert await cache.get(key) == value

        def run_in_new_loop(worker_id: int) -> None:
            asyncio.run(exercise_cache(worker_id))

        executor = ThreadPoolExecutor(max_workers=worker_count + 1)
        try:
            holder_future = executor.submit(hold_cache_lock)
            if not lock_acquired.wait(timeout=5):
                if holder_future.done():
                    holder_future.result()
                raise AssertionError("Cache lock was not acquired")

            futures = [
                executor.submit(run_in_new_loop, worker_id)
                for worker_id in range(worker_count)
            ]
            start_barrier.wait(timeout=5)
            for _ in range(worker_count):
                assert workers_attempting_cache_access.acquire(timeout=5)

            release_lock.set()
            for future in futures:
                future.result(timeout=5)
            holder_future.result(timeout=5)
        finally:
            release_lock.set()
            executor.shutdown(wait=False, cancel_futures=True)
    except BaseException:
        result_connection.send(("error", traceback.format_exc()))
    else:
        result_connection.send(("ok", ""))
    finally:
        result_connection.close()


class TestBlobStorageTransportRetries:
    """Test narrow retries around blob storage transport failures."""

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "transport_error",
        [
            HTTPClientError(error=RuntimeError("Connection reset")),
            ClientPayloadError("Response payload is not completed"),
            EndpointConnectionError(endpoint_url=_S3_ENDPOINT),
            ConnectTimeoutError(endpoint_url=_S3_ENDPOINT),
            ReadTimeoutError(endpoint_url=_S3_ENDPOINT),
            SocketTimeoutError("Socket read timeout"),
            IncompleteReadError(actual_bytes=10, expected_bytes=100),
            _s3_client_error(status_code=503, code="ServiceUnavailable"),
        ],
        ids=[
            "http-client",
            "payload",
            "endpoint-connection",
            "connect-timeout",
            "read-timeout",
            "socket-timeout",
            "incomplete-read",
            "s3-503",
        ],
    )
    async def test_cached_blob_download_retries_transport_errors(
        self, monkeypatch: pytest.MonkeyPatch, transport_error: Exception
    ) -> None:
        attempts = 0

        async def fake_download_file(*, key: str, bucket: str) -> bytes:
            nonlocal attempts
            attempts += 1
            assert key == "key"
            assert bucket == "bucket"
            if attempts < 3:
                raise transport_error
            return b"payload"

        monkeypatch.setattr(
            "tracecat.storage.utils.STORAGE_TRANSPORT_RETRY_BASE_DELAY_SECONDS", 0
        )
        monkeypatch.setattr(
            "tracecat.storage.utils.blob.download_file",
            fake_download_file,
        )

        content = await cached_blob_download(
            sha256=f"retry-{type(transport_error).__name__}-sha",
            bucket="bucket",
            key="key",
        )

        assert content == b"payload"
        assert attempts == 3

    @pytest.mark.anyio
    async def test_cached_blob_download_stops_after_payload_retry_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        attempts = 0
        error = ClientPayloadError("Response payload is not completed")

        async def fake_download_file(*, key: str, bucket: str) -> bytes:
            nonlocal attempts
            attempts += 1
            raise error

        monkeypatch.setattr(
            "tracecat.storage.utils.STORAGE_TRANSPORT_RETRY_BASE_DELAY_SECONDS", 0
        )
        monkeypatch.setattr(
            "tracecat.storage.utils.blob.download_file", fake_download_file
        )

        with pytest.raises(ClientPayloadError) as exc_info:
            await cached_blob_download(
                sha256="exhausted-payload-error-sha", bucket="bucket", key="key"
            )

        assert exc_info.value is error
        assert attempts == 3

    @pytest.mark.anyio
    async def test_cached_blob_download_does_not_retry_service_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        attempts = 0

        async def fake_download_file(*, key: str, bucket: str) -> bytes:  # noqa: ARG001
            nonlocal attempts
            attempts += 1
            raise ClientError(
                error_response={"Error": {"Code": "NoSuchKey"}},
                operation_name="GetObject",
            )

        monkeypatch.setattr(
            "tracecat.storage.utils.STORAGE_TRANSPORT_RETRY_BASE_DELAY_SECONDS", 0
        )
        monkeypatch.setattr(
            "tracecat.storage.utils.blob.download_file",
            fake_download_file,
        )

        with pytest.raises(ClientError):
            await cached_blob_download(
                sha256="non-retry-service-error-sha",
                bucket="bucket",
                key="key",
            )

        assert attempts == 1

    def test_retryable_transport_detection_checks_all_wrapped_branches(self) -> None:
        context = HTTPClientError(error=RuntimeError("Connection reset"))
        wrapper = RuntimeError("wrapper")
        wrapper.__cause__ = ValueError("non-retryable cause")
        wrapper.__context__ = context

        assert is_retryable_storage_transport_error(wrapper) is True

    def test_retryable_transport_detection_includes_aiohttp_payload_errors(
        self,
    ) -> None:
        truncated_body = ClientPayloadError("Response payload is not completed")
        wrapper = RuntimeError("wrapper")
        wrapper.__context__ = truncated_body

        assert is_retryable_storage_transport_error(truncated_body) is True
        assert is_retryable_storage_transport_error(wrapper) is True
        assert is_retryable_storage_transport_error(ValueError("bad data")) is False

    def test_retryable_transport_detection_checks_exception_groups(self) -> None:
        group = ExceptionGroup(
            "group",
            [
                ValueError("not retryable"),
                HTTPClientError(error=RuntimeError("Connection reset")),
            ],
        )

        assert is_retryable_storage_transport_error(group) is True

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                EndpointConnectionError(endpoint_url=_S3_ENDPOINT),
                id="endpoint-connection",
            ),
            pytest.param(
                ConnectTimeoutError(endpoint_url=_S3_ENDPOINT),
                id="connect-timeout",
            ),
            pytest.param(
                ProxyConnectionError(proxy_url="http://proxy.example.com:8080"),
                id="proxy-connection",
            ),
            pytest.param(
                ReadTimeoutError(endpoint_url=_S3_ENDPOINT),
                id="read-timeout",
            ),
            pytest.param(
                AioReadTimeoutError(
                    endpoint_url=_S3_ENDPOINT, error=TimeoutError("read timed out")
                ),
                id="aio-read-timeout",
            ),
            pytest.param(
                ConnectionClosedError(endpoint_url=_S3_ENDPOINT),
                id="connection-closed",
            ),
            pytest.param(
                ResponseStreamingError(error=RuntimeError("stream reset")),
                id="response-streaming",
            ),
            pytest.param(
                IncompleteReadError(actual_bytes=16, expected_bytes=128),
                id="incomplete-read",
            ),
            pytest.param(
                ClientConnectionError("connection dropped"),
                id="aiohttp-client-connection",
            ),
            pytest.param(
                ClientConnectorError(_CONN_KEY, OSError("connection refused")),
                id="aiohttp-client-connector",
            ),
            pytest.param(
                ClientConnectorDNSError(_CONN_KEY, OSError("dns lookup failed")),
                id="aiohttp-dns",
            ),
            pytest.param(
                ServerDisconnectedError("server disconnected"),
                id="aiohttp-server-disconnected",
            ),
            pytest.param(
                ServerTimeoutError("read timeout"),
                id="aiohttp-server-timeout",
            ),
            pytest.param(
                SocketTimeoutError("socket read timeout"),
                id="aiohttp-socket-timeout",
            ),
            pytest.param(
                _s3_client_error(status_code=500, code="InternalError"),
                id="s3-500-internal-error",
            ),
            pytest.param(
                _s3_client_error(status_code=502),
                id="s3-502-bad-gateway",
            ),
            pytest.param(
                _s3_client_error(status_code=503, code="ServiceUnavailable"),
                id="s3-503-service-unavailable",
            ),
            pytest.param(
                _s3_client_error(status_code=504),
                id="s3-504-gateway-timeout",
            ),
            pytest.param(
                _s3_client_error(status_code=429, code="SlowDown"),
                id="s3-429-slowdown",
            ),
            pytest.param(
                _s3_client_error(status_code=408),
                id="s3-408-request-timeout",
            ),
            pytest.param(
                _s3_client_error(status_code=400, code="RequestTimeout"),
                id="s3-400-request-timeout-code",
            ),
            pytest.param(
                _s3_client_error(code="SlowDown"),
                id="s3-slowdown-code-only",
            ),
            pytest.param(
                _s3_client_error(code="PriorRequestNotComplete"),
                id="s3-prior-request-not-complete",
            ),
            pytest.param(
                _s3_client_error(response_metadata=None, code="ServiceUnavailable"),
                id="s3-none-response-metadata",
            ),
        ],
    )
    def test_retryable_storage_transport_errors_match(self, error: Exception) -> None:
        assert is_retryable_storage_transport_error(error) is True

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                SSLError(
                    endpoint_url=_S3_ENDPOINT, error=RuntimeError("cert verify failed")
                ),
                id="botocore-ssl-error",
            ),
            pytest.param(
                _ssl_error_with_aiohttp_context(),
                id="botocore-ssl-error-with-aiohttp-context",
            ),
            pytest.param(
                _endpoint_error_wrapping_fingerprint_mismatch(),
                id="endpoint-error-wrapping-fingerprint-mismatch",
            ),
            pytest.param(
                _streaming_error_wrapping_client_ssl(),
                id="streaming-error-wrapping-client-ssl",
            ),
            pytest.param(
                _http_client_error_wrapping_stdlib_ssl(),
                id="http-client-error-wrapping-stdlib-ssl",
            ),
            pytest.param(
                ClientSSLError(_CONN_KEY, OSError("cert verify failed")),
                id="aiohttp-client-ssl-error",
            ),
            pytest.param(
                ServerFingerprintMismatch(
                    b"a", b"b", "s3.us-east-1.amazonaws.com", 443
                ),
                id="aiohttp-fingerprint-mismatch",
            ),
            pytest.param(
                _s3_client_error(status_code=403, code="AccessDenied"),
                id="s3-403-access-denied",
            ),
            pytest.param(
                _s3_client_error(status_code=404, code="NoSuchKey"),
                id="s3-404-no-such-key",
            ),
            pytest.param(
                _s3_client_error(status_code=404, code="NoSuchBucket"),
                id="s3-404-no-such-bucket",
            ),
            pytest.param(
                _s3_client_error(status_code=400, code="InvalidRequest"),
                id="s3-400-invalid-request",
            ),
            pytest.param(
                _s3_client_error(status_code=501, code="NotImplemented"),
                id="s3-501-not-implemented",
            ),
            pytest.param(
                _s3_client_error(status_code=501, code="InternalError"),
                id="s3-501-overrides-transient-code",
            ),
            pytest.param(
                _s3_client_error(),
                id="s3-empty-client-error",
            ),
            pytest.param(
                TimeoutError("activity deadline exceeded"),
                id="bare-timeout-error",
            ),
            pytest.param(
                FileNotFoundError("missing object"),
                id="file-not-found",
            ),
        ],
    )
    def test_non_retryable_storage_errors_do_not_match(self, error: Exception) -> None:
        assert is_retryable_storage_transport_error(error) is False

    def test_exception_group_with_ssl_and_retryable_sibling_still_retries(self) -> None:
        group = ExceptionGroup(
            "group",
            [
                _ssl_error_with_aiohttp_context(),
                EndpointConnectionError(endpoint_url=_S3_ENDPOINT),
            ],
        )
        assert is_retryable_storage_transport_error(group) is True

    def test_exception_group_with_only_non_retryable_errors_does_not_retry(
        self,
    ) -> None:
        group = ExceptionGroup(
            "group",
            [
                _ssl_error_with_aiohttp_context(),
                _s3_client_error(status_code=403, code="AccessDenied"),
            ],
        )
        assert is_retryable_storage_transport_error(group) is False


class TestSizedMemoryCache:
    """Test byte-aware memory cache with LRU eviction."""

    @pytest.mark.anyio
    async def test_get_set_basic(self):
        """Test basic get/set operations."""
        cache = SizedMemoryCache(max_bytes=1024, ttl=300.0)

        await cache.set("key1", b"hello")
        result = await cache.get("key1")

        assert result == b"hello"
        assert cache.total_bytes == 5
        assert cache.item_count == 1

    @pytest.mark.anyio
    async def test_get_missing_key_returns_none(self):
        """Test that get returns None for missing keys."""
        cache = SizedMemoryCache(max_bytes=1024, ttl=300.0)

        result = await cache.get("nonexistent")

        assert result is None

    @pytest.mark.anyio
    async def test_set_overwrites_existing_key(self):
        """Test that setting an existing key updates the value and size tracking."""
        cache = SizedMemoryCache(max_bytes=1024, ttl=300.0)

        await cache.set("key1", b"hello")  # 5 bytes
        assert cache.total_bytes == 5

        await cache.set("key1", b"hello world")  # 11 bytes
        assert cache.total_bytes == 11
        assert cache.item_count == 1

        result = await cache.get("key1")
        assert result == b"hello world"

    @pytest.mark.anyio
    async def test_lru_eviction_when_over_budget(self):
        """Test that LRU items are evicted when cache exceeds max_bytes."""
        cache = SizedMemoryCache(max_bytes=100, ttl=300.0)

        # Add items totaling 60 bytes
        await cache.set("key1", b"a" * 20)
        await cache.set("key2", b"b" * 20)
        await cache.set("key3", b"c" * 20)

        assert cache.total_bytes == 60
        assert cache.item_count == 3

        # Add item that pushes over budget - should evict key1 (LRU)
        await cache.set("key4", b"d" * 50)

        assert cache.total_bytes <= 100
        assert await cache.get("key1") is None  # Evicted
        assert await cache.get("key4") == b"d" * 50  # New item present

    @pytest.mark.anyio
    async def test_lru_eviction_evicts_multiple_items(self):
        """Test that multiple LRU items are evicted if needed."""
        cache = SizedMemoryCache(max_bytes=100, ttl=300.0)

        # Add 5 items of 20 bytes each = 100 bytes total
        for i in range(5):
            await cache.set(f"key{i}", b"x" * 20)

        assert cache.total_bytes == 100
        assert cache.item_count == 5

        # Add 60 byte item - must evict at least 3 items
        await cache.set("big", b"y" * 60)

        assert cache.total_bytes <= 100
        # At least key0, key1, key2 should be evicted
        assert await cache.get("key0") is None
        assert await cache.get("key1") is None
        assert await cache.get("key2") is None
        assert await cache.get("big") == b"y" * 60

    @pytest.mark.anyio
    async def test_lru_order_updated_on_get(self):
        """Test that accessing an item moves it to end of LRU order."""
        cache = SizedMemoryCache(max_bytes=100, ttl=300.0)

        await cache.set("key1", b"a" * 30)
        await cache.set("key2", b"b" * 30)
        await cache.set("key3", b"c" * 30)

        # Access key1 to make it recently used
        await cache.get("key1")

        # Add item that requires eviction - key2 should be evicted (now LRU)
        await cache.set("key4", b"d" * 50)

        assert await cache.get("key1") is not None  # Still present (was accessed)
        assert await cache.get("key2") is None  # Evicted (was LRU)

    @pytest.mark.anyio
    async def test_ttl_expiry_syncs_tracking(self, monkeypatch: pytest.MonkeyPatch):
        """Test that TTL expiry syncs size tracking on get."""
        now = 100.0
        monkeypatch.setattr("tracecat.storage.utils.time.monotonic", lambda: now)
        cache = SizedMemoryCache(max_bytes=1024, ttl=0.1)

        await cache.set("key1", b"hello")
        assert cache.total_bytes == 5

        now = 100.11
        result = await cache.get("key1")
        assert result is None
        assert cache.total_bytes == 0
        assert cache.item_count == 0

    @pytest.mark.anyio
    async def test_set_purges_expired_entries_without_read(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that writes purge expired entries before capacity accounting."""
        now = 100.0
        monkeypatch.setattr("tracecat.storage.utils.time.monotonic", lambda: now)
        cache = SizedMemoryCache(max_bytes=1024, ttl=0.1)

        await cache.set("expired", b"hello")
        assert cache.total_bytes == 5

        now = 100.11
        await cache.set("fresh", b"world")

        assert cache.total_bytes == 5
        assert cache.item_count == 1
        assert await cache.get("fresh") == b"world"

    @pytest.mark.anyio
    async def test_set_purges_expired_mru_before_lru_eviction(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that expired MRU entries do not cause fresh LRU eviction."""
        now = 100.0
        monkeypatch.setattr("tracecat.storage.utils.time.monotonic", lambda: now)
        cache = SizedMemoryCache(max_bytes=100, ttl=0.2)

        await cache.set("expires_first", b"a" * 50)
        now = 100.05
        await cache.set("fresh_lru", b"b" * 40)
        assert await cache.get("expires_first") == b"a" * 50

        now = 100.21
        await cache.set("new", b"c" * 40)

        assert await cache.get("expires_first") is None
        assert await cache.get("fresh_lru") == b"b" * 40
        assert await cache.get("new") == b"c" * 40
        assert cache.total_bytes == 80

    @pytest.mark.anyio
    async def test_oversized_set_purges_expired_entries(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that rejected writes still purge expired entries."""
        now = 100.0
        monkeypatch.setattr("tracecat.storage.utils.time.monotonic", lambda: now)
        cache = SizedMemoryCache(max_bytes=100, ttl=0.1)

        await cache.set("expired", b"a" * 50)
        assert cache.total_bytes == 50

        now = 100.11
        await cache.set("too_big", b"b" * 101)

        assert cache.total_bytes == 0
        assert cache.item_count == 0
        assert await cache.get("too_big") is None

    @pytest.mark.anyio
    async def test_non_positive_ttl_disables_expiry(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Test that non-positive TTL preserves existing no-expiry behavior."""
        now = 100.0
        monkeypatch.setattr("tracecat.storage.utils.time.monotonic", lambda: now)
        cache = SizedMemoryCache(max_bytes=1024, ttl=0.0)

        await cache.set("key1", b"hello")

        now = 10_000.0
        assert await cache.get("key1") == b"hello"
        assert cache.total_bytes == 5
        assert cache.item_count == 1

    @pytest.mark.anyio
    async def test_concurrent_access(self):
        """Test that concurrent access is safe."""
        cache = SizedMemoryCache(max_bytes=10000, ttl=300.0)

        async def writer(key: str, value: bytes):
            for _ in range(10):
                await cache.set(key, value)
                await asyncio.sleep(0.001)

        async def reader(key: str):
            for _ in range(10):
                await cache.get(key)
                await asyncio.sleep(0.001)

        # Run concurrent readers and writers
        tasks = [
            writer("key1", b"value1"),
            writer("key2", b"value2"),
            reader("key1"),
            reader("key2"),
        ]
        await asyncio.gather(*tasks)

        # Should complete without errors
        assert cache.item_count <= 2

    def test_concurrent_access_from_multiple_event_loops(self):
        """Test that one cache can be shared by separate event loops."""
        worker_count = 4
        iteration_count = 250
        cache = SizedMemoryCache(max_bytes=2048, ttl=300.0)
        barrier = threading.Barrier(worker_count)

        async def exercise_cache(worker_id: int) -> None:
            barrier.wait(timeout=5)
            for i in range(iteration_count):
                shared_key = f"shared-{i % 8}"
                worker_key = f"worker-{worker_id}-{i % 8}"

                await cache.set(shared_key, f"shared-value-{worker_id}-{i}".encode())
                await cache.get(shared_key)
                await cache.set(worker_key, f"worker-value-{worker_id}-{i}".encode())
                await cache.get(worker_key)
                await asyncio.sleep(0)

        def run_in_new_loop(worker_id: int) -> None:
            asyncio.run(exercise_cache(worker_id))

        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(run_in_new_loop, worker_id)
                for worker_id in range(worker_count)
            ]
            for future in futures:
                future.result()

        assert cache.total_bytes <= 2048

    def test_shared_cache_handles_cross_loop_lock_contention(self):
        """Test that cross-loop cache users can contend on the shared lock."""
        context = multiprocessing.get_context("spawn")
        parent_connection, child_connection = context.Pipe(duplex=False)
        process = context.Process(
            target=_run_shared_cache_lock_contention_probe,
            args=(child_connection,),
        )

        process.start()
        child_connection.close()
        process.join(timeout=10)
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()
            pytest.fail("Cache lock contention probe timed out")

        if parent_connection.poll():
            status, detail = parent_connection.recv()
            if status == "error":
                pytest.fail(detail)
        elif process.exitcode != 0:
            pytest.fail(f"Cache lock contention probe exited with {process.exitcode}")

    @pytest.mark.anyio
    async def test_empty_value(self):
        """Test caching empty bytes."""
        cache = SizedMemoryCache(max_bytes=1024, ttl=300.0)

        await cache.set("empty", b"")
        result = await cache.get("empty")

        assert result == b""
        assert cache.total_bytes == 0
        assert cache.item_count == 1

    @pytest.mark.anyio
    async def test_single_item_exceeds_budget(self):
        """Test adding single item that fills entire budget."""
        cache = SizedMemoryCache(max_bytes=100, ttl=300.0)

        await cache.set("key1", b"a" * 50)
        await cache.set("key2", b"b" * 100)  # Fills entire budget

        assert cache.total_bytes == 100
        assert await cache.get("key1") is None  # Evicted
        assert await cache.get("key2") == b"b" * 100
