"""S3/MinIO storage backend with threshold-based externalization."""

from __future__ import annotations

import functools
from typing import Any

from tracecat.concurrency import (
    get_blocking_io_executor,
    run_blocking_rejoin_on_cancel,
)
from tracecat.logger import logger
from tracecat.storage import blob
from tracecat.storage.collection import (
    get_collection_item,
    materialize_collection_values,
)
from tracecat.storage.object import (
    CollectionObject,
    ExternalObject,
    InlineObject,
    ObjectRef,
    ObjectStorage,
    StoredObject,
    content_addressed_key,
)
from tracecat.storage.utils import (
    cached_blob_download,
    compute_sha256_async,
    deserialize_object,
    serialize_object,
)

# Offload JSON encode/decode above this size so multi-megabyte payloads do not
# stall the event loop. Matches _SHA256_OFFLOAD_THRESHOLD_BYTES in storage.utils.
_JSON_OFFLOAD_THRESHOLD_BYTES = 64 * 1024
_SMALL_CONTAINER_MAX_ITEMS = 64
_SMALL_CONTAINER_MAX_DEPTH = 2


def _conservative_scalar_json_bytes(value: Any) -> int | None:
    """Return a conservative upper bound on JSON bytes for a scalar, or None."""
    if value is None or isinstance(value, bool | int | float):
        return 32
    if isinstance(value, str):
        # Worst-case JSON expansion is 6 bytes per code point (\uXXXX), which
        # also conservatively bounds 4-byte UTF-8 sequences.
        return len(value) * 6 + 2
    if isinstance(value, bytes):
        # serialize_object falls back to str(value); worst-case repr is \xNN.
        return len(value) * 4 + 5
    return None


def _is_small_for_inline_json(data: Any) -> bool:
    """Return True when ``data`` is boundedly small enough to serialize inline.

    Bounds traversal to at most ``_SMALL_CONTAINER_MAX_ITEMS`` entries and depth
    ``_SMALL_CONTAINER_MAX_DEPTH`` so large or deeply nested containers offload
    immediately without walking them on the event loop, while tiny dicts/lists
    avoid thread-pool round-trip overhead.
    """
    budget_bytes = _JSON_OFFLOAD_THRESHOLD_BYTES
    remaining_items = _SMALL_CONTAINER_MAX_ITEMS
    stack: list[tuple[Any, int]] = [(data, 0)]

    while stack:
        current, depth = stack.pop()
        scalar_bytes = _conservative_scalar_json_bytes(current)
        if scalar_bytes is not None:
            budget_bytes -= scalar_bytes
            if budget_bytes <= 0:
                return False
            continue

        if depth >= _SMALL_CONTAINER_MAX_DEPTH:
            return False

        budget_bytes -= 2
        if budget_bytes <= 0:
            return False

        if isinstance(current, dict):
            if len(current) > remaining_items:
                return False
            remaining_items -= len(current)
            for key, val in current.items():
                key_bytes = _conservative_scalar_json_bytes(key)
                if key_bytes is None:
                    return False
                budget_bytes -= key_bytes
                if budget_bytes <= 0:
                    return False
                stack.append((val, depth + 1))
        elif isinstance(current, list | tuple):
            if len(current) > remaining_items:
                return False
            remaining_items -= len(current)
            for item in current:
                stack.append((item, depth + 1))
        else:
            return False

    return True


class S3ObjectStorage(ObjectStorage):
    """S3/MinIO storage with threshold-based externalization.

    Data below the threshold is kept inline. Data above the threshold
    is serialized to JSON and uploaded to S3/MinIO.
    """

    def __init__(
        self,
        bucket: str,
        threshold_bytes: int = 256 * 1024,  # 256 KB default
    ) -> None:
        """Initialize S3 storage backend.

        Args:
            bucket: S3/MinIO bucket name
            threshold_bytes: Externalize data larger than this (default 256 KB)
        """
        self.bucket = bucket
        self.threshold_bytes = threshold_bytes

    async def store(
        self,
        key: str,
        data: Any,
    ) -> StoredObject:
        """Store data, externalizing if over threshold."""
        if _is_small_for_inline_json(data):
            serialized = serialize_object(data)
        else:
            serialized = await run_blocking_rejoin_on_cancel(
                functools.partial(serialize_object, data),
                executor=get_blocking_io_executor(),
            )
        return await self.store_serialized(key, data, serialized)

    async def store_serialized(
        self,
        key: str,
        data: Any,
        serialized: bytes,
    ) -> StoredObject:
        """Store data using pre-serialized JSON bytes, externalizing if over threshold."""
        size_bytes = len(serialized)

        # Keep inline if under threshold
        if size_bytes <= self.threshold_bytes:
            logger.debug(
                "Keeping data inline",
                key=key,
                size_bytes=size_bytes,
                threshold_bytes=self.threshold_bytes,
            )
            return InlineObject(data=data)

        # Externalize to S3
        sha256 = await compute_sha256_async(serialized)
        key = content_addressed_key(key, sha256)

        await blob.ensure_bucket_exists_once(self.bucket)
        await blob.upload_file(
            content=serialized,
            key=key,
            bucket=self.bucket,
            content_type="application/json",
        )

        logger.info(
            "Externalized large object to S3",
            key=key,
            bucket=self.bucket,
            size_bytes=size_bytes,
            threshold_bytes=self.threshold_bytes,
        )

        ref = ObjectRef(
            backend="s3",
            bucket=self.bucket,
            key=key,
            size_bytes=size_bytes,
            sha256=sha256,
            content_type="application/json",
            encoding="json",
        )

        return ExternalObject(ref=ref, typename=type(data).__name__)

    async def retrieve(self, stored: StoredObject) -> Any:
        """Retrieve data from StoredObject (inline or from S3)."""
        match stored:
            case InlineObject(data=data):
                return data
            case ExternalObject(ref=ref):
                if ref.backend != "s3":
                    raise ValueError(
                        f"S3ObjectStorage cannot retrieve from backend: {ref.backend}"
                    )

                # Use cached download (cache key is SHA-256 hash)
                content = await cached_blob_download(
                    sha256=ref.sha256,
                    bucket=ref.bucket,
                    key=ref.key,
                )

                # Verify integrity (still needed - cache may return stale data on hash collision)
                actual_sha256 = await compute_sha256_async(content)
                if actual_sha256 != ref.sha256:
                    raise ValueError(
                        f"Integrity check failed for {ref.key}: "
                        f"expected {ref.sha256}, got {actual_sha256}"
                    )

                if len(content) >= _JSON_OFFLOAD_THRESHOLD_BYTES:
                    return await run_blocking_rejoin_on_cancel(
                        functools.partial(deserialize_object, content),
                        executor=get_blocking_io_executor(),
                    )
                return deserialize_object(content)
            case CollectionObject() as coll:
                if coll.index is not None:
                    # Retrieve specific item by index
                    return await get_collection_item(coll, coll.index)
                else:
                    # Retrieve and materialize entire collection
                    return await materialize_collection_values(coll)
