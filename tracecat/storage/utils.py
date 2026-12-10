"""Storage utilities for serialization and hashing."""

from __future__ import annotations

import asyncio
import hashlib
import math
import ssl
import threading
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import orjson
from aiohttp import (
    ClientConnectionError,
    ClientPayloadError,
    ClientSSLError,
    ServerFingerprintMismatch,
)
from botocore.exceptions import (
    ClientError,
    HTTPClientError,
    IncompleteReadError,
    SSLError,
)
from botocore.exceptions import ConnectionError as BotoConnectionError
from cachetools import TTLCache

from tracecat.logger import logger
from tracecat.storage import blob

if TYPE_CHECKING:
    from tracecat.storage.object import InlineObject, StoredObject

# Cache configuration
MAX_CACHEABLE_BLOB_SIZE = 50 * 1024 * 1024  # 50 MB per item
BLOB_CACHE_MAX_BYTES = 500 * 1024 * 1024  # 500 MB total pool
BLOB_CACHE_TTL = 300.0  # 5 minutes
STORAGE_TRANSPORT_RETRY_ATTEMPTS = 3
STORAGE_TRANSPORT_RETRY_BASE_DELAY_SECONDS = 0.25

_TRANSIENT_S3_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_S3_ERROR_CODES = frozenset(
    {
        "InternalError",
        "PriorRequestNotComplete",
        "RequestTimeout",
        "RequestTimeoutException",
        "ServiceUnavailable",
        "SlowDown",
        "TooManyRequests",
        "TooManyRequestsException",
    }
)
_NON_RETRYABLE_TLS_ERRORS = (
    SSLError,
    ClientSSLError,
    ServerFingerprintMismatch,
    ssl.SSLError,
)


def _is_transient_s3_client_error(exc: ClientError) -> bool:
    """Return true for transient S3/MinIO 5xx, timeout, or throttling errors."""
    match exc.response:
        case {"ResponseMetadata": {"HTTPStatusCode": int(status_code)}} if (
            status_code in _TRANSIENT_S3_STATUS_CODES
        ):
            return True
        case {"ResponseMetadata": {"HTTPStatusCode": 501}}:
            return False
        case {"Error": {"Code": str(code)}} if code in _TRANSIENT_S3_ERROR_CODES:
            return True
        case _:
            return False


def _is_retryable_exception_node(exc: BaseException) -> bool:
    if isinstance(
        exc,
        HTTPClientError
        | BotoConnectionError
        | IncompleteReadError
        | ClientPayloadError
        | ClientConnectionError,
    ):
        return True
    return isinstance(exc, ClientError) and _is_transient_s3_client_error(exc)


def _is_retryable_storage_error_chain(
    exc: BaseException,
    active_groups: frozenset[int] = frozenset(),
) -> bool:
    seen: set[int] = set()
    stack: list[BaseException | None] = [exc]
    groups: list[BaseExceptionGroup[BaseException]] = []
    matched_retryable = False

    while stack:
        current = stack.pop()
        if current is None:
            continue
        current_id = id(current)
        if current_id in seen:
            continue
        seen.add(current_id)
        if isinstance(current, _NON_RETRYABLE_TLS_ERRORS):
            return False
        if isinstance(current, BaseExceptionGroup):
            if current_id not in active_groups:
                groups.append(current)
        elif _is_retryable_exception_node(current):
            matched_retryable = True
        stack.append(current.__cause__)
        stack.append(current.__context__)

    if matched_retryable:
        return True

    for group in groups:
        next_active = active_groups | {id(group)}
        if any(
            _is_retryable_storage_error_chain(child, next_active)
            for child in group.exceptions
        ):
            return True
    return False


def is_retryable_storage_transport_error(exc: BaseException) -> bool:
    """Return true for transient blob-storage transport or 5xx service failures.

    Matches aiobotocore/botocore connection and HTTP client transport errors
    (EndpointConnectionError, ConnectTimeoutError, ReadTimeoutError,
    ConnectionClosedError, ProxyConnectionError, IncompleteReadError),
    aiohttp connection and payload errors (excluding TLS/fingerprint errors),
    and transient S3 5xx/timeout/throttling ClientErrors. Excludes TLS errors
    (SSLError, ClientSSLError, ServerFingerprintMismatch, ssl.SSLError)
    anywhere in an exception's cause/context chain, permanent 4xx/501
    ClientErrors (AccessDenied, NoSuchKey, NoSuchBucket, NotImplemented),
    integrity failures, and validation/data errors. Walk the exception chain so
    a wrapped transport error is still detected, and evaluate exception group
    members independently.
    """
    return _is_retryable_storage_error_chain(exc)


async def retry_storage_transport_error[T](
    operation: str,
    fn: Callable[[], Awaitable[T]],
    **log_context: Any,
) -> T:
    """Retry a storage operation only for transient transport or 5xx failures."""
    max_attempts = max(1, STORAGE_TRANSPORT_RETRY_ATTEMPTS)
    for attempt in range(1, max_attempts + 1):
        try:
            return await fn()
        except Exception as e:
            if attempt >= max_attempts or not is_retryable_storage_transport_error(e):
                raise
            delay = STORAGE_TRANSPORT_RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1))
            logger.warning(
                "Retrying blob storage transport operation",
                operation=operation,
                attempt=attempt,
                max_attempts=max_attempts,
                delay_seconds=delay,
                error=str(e),
                **log_context,
            )
            await asyncio.sleep(delay)
    raise RuntimeError("unreachable")


class SizedMemoryCache:
    """Thread-safe byte-aware memory cache with TTL and LRU eviction."""

    def __init__(self, max_bytes: int, ttl: float = 300.0):
        self._cache: TTLCache[str, bytes] = TTLCache(  # ty: ignore[invalid-type-form]
            maxsize=max_bytes,
            ttl=ttl if ttl > 0 else math.inf,
            timer=time.monotonic,
            getsizeof=len,
        )
        self._max_bytes = max_bytes
        # Temporal can execute async activities on multiple event loops in a
        # thread pool. asyncio locks are bound to one loop under contention, and
        # cachetools caches are not thread-safe without external synchronization.
        self._lock = threading.RLock()

    async def get(self, key: str) -> bytes | None:
        with self._lock:
            self._cache.expire()
            return self._cache.get(key)

    async def set(self, key: str, value: bytes) -> None:
        size = len(value)
        with self._lock:
            self._cache.expire()
            if size > self._max_bytes:
                logger.debug(
                    "Cache entry too large to store",
                    key=key,
                    size_bytes=size,
                    max_bytes=self._max_bytes,
                )
                return

            try:
                self._cache[key] = value
            except ValueError:
                logger.debug(
                    "Cache entry too large to store",
                    key=key,
                    size_bytes=size,
                    max_bytes=self._max_bytes,
                )

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return int(self._cache.currsize)

    @property
    def item_count(self) -> int:
        with self._lock:
            return len(self._cache)


# Module-level cache for blob downloads and S3 Select results
_blob_cache = SizedMemoryCache(max_bytes=BLOB_CACHE_MAX_BYTES, ttl=BLOB_CACHE_TTL)


def serialize_object(data: Any) -> bytes:
    """Serialize data to JSON bytes using orjson.

    Args:
        data: Any JSON-serializable data

    Returns:
        UTF-8 encoded JSON bytes
    """
    return orjson.dumps(data, default=str)


def deserialize_object(content: bytes) -> Any:
    """Deserialize JSON bytes to Python object using orjson.

    Args:
        content: UTF-8 encoded JSON bytes

    Returns:
        Deserialized Python object
    """
    return orjson.loads(content)


# Offload GIL-releasing SHA-256 above this size so multi-megabyte hashes do not
# block a shared event loop. Stays below the 128 KB default externalization threshold.
_SHA256_OFFLOAD_THRESHOLD_BYTES = 64 * 1024


def compute_sha256(content: bytes) -> str:
    """Compute SHA-256 hash of content.

    Args:
        content: Bytes to hash

    Returns:
        Hex-encoded SHA-256 hash
    """
    return hashlib.sha256(content).hexdigest()


async def compute_sha256_async(content: bytes) -> str:
    """Compute SHA-256, offloading large payloads to a worker thread."""
    if len(content) >= _SHA256_OFFLOAD_THRESHOLD_BYTES:
        return await asyncio.to_thread(compute_sha256, content)
    return compute_sha256(content)


async def cached_blob_download(sha256: str, bucket: str, key: str) -> bytes:
    """Download blob with caching by SHA-256 hash.

    Uses content-addressed caching: the SHA-256 hash is the cache key since
    objects are immutable. Cache hits avoid S3 round-trips.

    Blobs larger than MAX_CACHEABLE_BLOB_SIZE (50 MB) are not cached to
    prevent memory bloat.

    Args:
        sha256: SHA-256 hash of the content (cache key).
        bucket: S3/MinIO bucket name.
        key: Object key within the bucket.

    Returns:
        Downloaded blob content as bytes.
    """
    cached = await _blob_cache.get(sha256)
    if cached is not None:
        logger.debug("Blob cache hit", sha256=sha256[:16])
        # Yield once on cache hits so multi-blob gathers do not parse bursts back-to-back.
        await asyncio.sleep(0)
        return cached

    content = await retry_storage_transport_error(
        "blob_download",
        lambda: blob.download_file(key=key, bucket=bucket),
        key=key,
        bucket=bucket,
    )

    # Skip caching large blobs to prevent memory bloat
    if len(content) <= MAX_CACHEABLE_BLOB_SIZE:
        await _blob_cache.set(sha256, content)
        logger.debug("Cached blob", sha256=sha256[:16], size_bytes=len(content))
    else:
        logger.debug(
            "Blob too large to cache",
            sha256=sha256[:16],
            size_bytes=len(content),
            max_size=MAX_CACHEABLE_BLOB_SIZE,
        )

    return content


async def cached_select_item(
    sha256: str, bucket: str, key: str, local_index: int
) -> Any:
    """Select a single item from a chunk using S3 Select with caching.

    Uses (sha256, local_index) as the cache key since chunks are immutable.
    Cache hits avoid S3 Select round-trips. Shares the same cache pool as
    blob downloads for unified memory management.

    Args:
        sha256: SHA-256 hash of the chunk (used for cache key).
        bucket: S3/MinIO bucket name.
        key: Object key within the bucket.
        local_index: Index within the chunk's items array.

    Returns:
        The item at the given index.
    """
    cache_key = f"select:{sha256}:{local_index}"
    cached = await _blob_cache.get(cache_key)
    if cached is not None:
        logger.debug("Select cache hit", sha256=sha256[:16], index=local_index)
        return deserialize_object(cached)

    expression = f"SELECT s.items[{local_index}] FROM s3object s"
    result_bytes = await retry_storage_transport_error(
        "select_object_content",
        lambda: blob.select_object_content(
            key=key,
            bucket=bucket,
            expression=expression,
        ),
        key=key,
        bucket=bucket,
    )

    # S3 Select returns {"_1": <item>} for indexed array access
    data = deserialize_object(result_bytes)
    item = data.get("_1")

    # Serialize item for byte-aware cache
    item_bytes = serialize_object(item)
    if len(item_bytes) <= MAX_CACHEABLE_BLOB_SIZE:
        await _blob_cache.set(cache_key, item_bytes)
        logger.debug("Cached select item", sha256=sha256[:16], index=local_index)
    else:
        logger.debug(
            "Select item too large to cache",
            sha256=sha256[:16],
            index=local_index,
            size_bytes=len(item_bytes),
            max_size=MAX_CACHEABLE_BLOB_SIZE,
        )
    return item


async def resolve_to_inline(stored: StoredObject) -> InlineObject:
    """Resolve any StoredObject to InlineObject by fetching external data.

    This provides uniformity when comparing or returning results - all
    StoredObjects become InlineObjects with the actual data.

    Args:
        stored: Any StoredObject variant (InlineObject, ExternalObject, CollectionObject)

    Returns:
        InlineObject containing the resolved data
    """
    from tracecat.storage.object import (
        CollectionObject,
        ExternalObject,
        InlineObject,
        retrieve_stored_object,
    )

    match stored:
        case InlineObject():
            return stored
        case ExternalObject() | CollectionObject():
            data = await retrieve_stored_object(stored)
            return InlineObject(data=data)
        case _:
            raise TypeError(f"Expected StoredObject, got {type(stored).__name__}")


async def resolve_execution_context(ctx: dict[str, Any]) -> dict[str, Any]:
    """Resolve all StoredObjects in an ExecutionContext dict to InlineObjects.

    This normalizes a serialized ExecutionContext by converting any ExternalObject
    references to InlineObjects, making externalization transparent for comparison
    or display purposes.

    The function resolves recursively:
    - TRIGGER: StoredObject -> InlineObject
    - ACTIONS[ref].result: StoredObject -> InlineObject
    - Nested ExecutionContext structures (e.g., child workflow results)

    Args:
        ctx: Serialized ExecutionContext dict

    Returns:
        ExecutionContext dict with all StoredObjects resolved to InlineObjects
    """
    from pydantic import TypeAdapter, ValidationError

    from tracecat.dsl.schemas import ExecutionContext, TaskResult
    from tracecat.storage.object import InlineObject, StoredObject

    ExecutionContextTA = TypeAdapter(ExecutionContext)
    StoredObjectTA = TypeAdapter(StoredObject)

    def is_execution_context(data: Any) -> bool:
        """Check if data validates as an ExecutionContext."""
        if not isinstance(data, dict):
            return False
        try:
            ExecutionContextTA.validate_python(data)
            return True
        except ValidationError as e:
            logger.debug(
                "Not an ExecutionContext",
                data_keys=list(data.keys()) if isinstance(data, dict) else None,
                error=str(e),
            )
            return False

    # Validate input structure
    validated = ExecutionContextTA.validate_python(ctx)
    result: dict[str, Any] = dict(validated)

    # Resolve TRIGGER if present
    if result.get("TRIGGER") is not None:
        trigger_stored = StoredObjectTA.validate_python(result["TRIGGER"])
        trigger_inline = await resolve_to_inline(trigger_stored)
        result["TRIGGER"] = trigger_inline

    # Resolve each action result
    if "ACTIONS" in result:
        resolved_actions: dict[str, TaskResult] = {}
        for ref, task_data in result["ACTIONS"].items():
            task_result = TaskResult.model_validate(task_data)
            result_inline = await resolve_to_inline(task_result.result)

            # Recursively resolve if the result data is a nested ExecutionContext
            resolved_data = result_inline.data
            if is_execution_context(resolved_data):
                resolved_data = await resolve_execution_context(resolved_data)

            # Apply collection_index to extract the actual item for scatter results
            collection_index = task_result.collection_index
            if collection_index is not None and isinstance(resolved_data, list):
                resolved_data = resolved_data[collection_index]

            # Create updated TaskResult with resolved InlineObject
            resolved_task = task_result.model_copy(
                update={
                    "result": InlineObject(data=resolved_data),
                    "result_typename": type(resolved_data).__name__,
                    "collection_index": None,  # Clear since we've extracted the item
                }
            )
            resolved_actions[ref] = resolved_task
        result["ACTIONS"] = resolved_actions

    return result
