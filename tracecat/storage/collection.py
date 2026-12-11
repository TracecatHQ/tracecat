"""Collection storage for huge fanout results.

This module provides chunked storage for large collections, keeping Temporal
workflow history small by storing only a manifest reference.

Usage:
    from tracecat.storage.collection import store_collection, materialize_collection_values

    # Store a large collection
    collection = await store_collection(
        prefix="wf-123/stream-0/action-1/col-abc",
        items=large_list,
        element_kind="value",
    )

    # Later, materialize back to list
    values = await materialize_collection_values(collection)
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel
from temporalio import activity

from tracecat import config
from tracecat.concurrency import map_bounded
from tracecat.logger import logger
from tracecat.storage import blob
from tracecat.storage.object import (
    CollectionObject,
    ExternalObject,
    ObjectRef,
    StoredObject,
    StoredObjectValidator,
    content_addressed_key,
    retrieve_stored_object,
)
from tracecat.storage.utils import (
    cached_blob_download,
    compute_sha256_async,
    deserialize_object,
    serialize_object,
)

if TYPE_CHECKING:
    pass


# Cap concurrent S3 GET/PUT operations per collection call. The shared S3
# client pool holds 100 connections across all concurrent activities on the
# worker (`blob._STORAGE_CLIENT_MAX_POOL_CONNECTIONS`), so 16 lets a single
# large scatter/gather or subflow sync achieve ~12-16x speedup while leaving
# headroom for concurrent activities and bounding peak in-flight memory.
# Nested CollectionObject materialization can issue up to 16x16 concurrent
# requests, which queue on the 100-connection pool.
COLLECTION_IO_MAX_CONCURRENCY = 16
COLLECTION_IO_YIELD_EVERY = 64


# === Manifest Schemas === #


class CollectionManifestV1(BaseModel):
    """Manifest stored at {prefix}/manifest.{sha256}.json.

    Contains references to all chunk blobs and collection metadata.
    """

    kind: Literal["tracecat.collection_manifest"] = "tracecat.collection_manifest"
    """Type identifier for manifest blobs."""

    version: int = 1
    """Schema version for forward compatibility."""

    count: int
    """Total number of elements in the collection."""

    chunk_size: int
    """Number of items per chunk."""

    element_kind: Literal["value", "stored_object"]
    """Whether elements are raw values or StoredObject handles."""

    chunks: list[ObjectRef]
    """References to chunk blobs in order."""


class CollectionChunkV1(BaseModel):
    """Chunk stored at {prefix}/chunks/{index}.{sha256}.json.

    Contains a slice of items from the collection.
    """

    kind: Literal["tracecat.collection_chunk"] = "tracecat.collection_chunk"
    """Type identifier for chunk blobs."""

    version: int = 1
    """Schema version for forward compatibility."""

    start: int
    """Global start index for this chunk (0-indexed)."""

    items: list[Any]
    """Items in this chunk. Type depends on manifest's element_kind."""


# === Storage Functions === #


async def store_collection(
    prefix: str,
    items: list[Any],
    element_kind: Literal["value", "stored_object"] = "value",
    chunk_size: int | None = None,
    bucket: str | None = None,
) -> CollectionObject:
    """Store a collection as chunked manifest in blob storage.

    Splits items into chunks, uploads each chunk, then uploads a manifest
    referencing all chunks. Returns a small CollectionObject handle.

    Args:
        prefix: Storage key prefix (e.g., "wf-123/stream-0/action-1/col-abc").
        items: List of items to store.
        element_kind: Whether items are raw values or StoredObject handles.
        chunk_size: Items per chunk (defaults to config).
        bucket: S3/MinIO bucket (defaults to config).

    Returns:
        CollectionObject handle suitable for workflow history.
    """

    chunk_size = chunk_size or config.TRACECAT__COLLECTION_CHUNK_SIZE
    bucket = bucket or config.TRACECAT__BLOB_STORAGE_BUCKET_WORKFLOW

    count = len(items)
    num_chunks = math.ceil(count / chunk_size) if count > 0 else 1

    logger.debug(
        "Storing collection",
        prefix=prefix,
        count=count,
        chunk_size=chunk_size,
        num_chunks=num_chunks,
    )

    await blob.ensure_bucket_exists_once(bucket)

    # Upload chunks with bounded parallelism, storing refs by fixed chunk index.
    async def _upload_chunk(chunk_idx: int) -> ObjectRef:
        start = chunk_idx * chunk_size
        end = min(start + chunk_size, count)
        chunk_items = items[start:end]

        chunk = CollectionChunkV1(
            start=start,
            items=chunk_items,
        )
        chunk_bytes = serialize_object(chunk.model_dump())
        chunk_sha256 = await compute_sha256_async(chunk_bytes)
        chunk_key = content_addressed_key(
            f"{prefix}/chunks/{chunk_idx}.json", chunk_sha256
        )

        await blob.upload_file(
            content=chunk_bytes,
            key=chunk_key,
            bucket=bucket,
            content_type="application/json",
        )

        return ObjectRef(
            backend="s3",
            bucket=bucket,
            key=chunk_key,
            size_bytes=len(chunk_bytes),
            sha256=chunk_sha256,
            content_type="application/json",
            encoding="json",
        )

    chunk_refs = await map_bounded(
        range(num_chunks),
        _upload_chunk,
        max_concurrency=COLLECTION_IO_MAX_CONCURRENCY,
        yield_every=COLLECTION_IO_YIELD_EVERY,
    )

    # Upload manifest
    manifest = CollectionManifestV1(
        count=count,
        chunk_size=chunk_size,
        element_kind=element_kind,
        chunks=chunk_refs,
    )
    # created_at differs per attempt; hashing it would give identical retries new keys.
    manifest_bytes = serialize_object(
        manifest.model_dump(exclude={"chunks": {"__all__": {"created_at"}}})
    )
    manifest_sha256 = await compute_sha256_async(manifest_bytes)
    manifest_key = content_addressed_key(f"{prefix}/manifest.json", manifest_sha256)

    await blob.upload_file(
        content=manifest_bytes,
        key=manifest_key,
        bucket=bucket,
        content_type="application/json",
    )

    manifest_ref = ObjectRef(
        backend="s3",
        bucket=bucket,
        key=manifest_key,
        size_bytes=len(manifest_bytes),
        sha256=manifest_sha256,
        content_type="application/json",
        encoding="json",
    )

    logger.info(
        "Stored collection manifest",
        prefix=prefix,
        count=count,
        num_chunks=len(chunk_refs),
    )

    return CollectionObject(
        manifest_ref=manifest_ref,
        count=count,
        chunk_size=chunk_size,
        element_kind=element_kind,
        typename="list",
    )


async def _fetch_manifest(collection: CollectionObject) -> CollectionManifestV1:
    """Fetch and parse the manifest for a collection."""
    content = await cached_blob_download(
        sha256=collection.manifest_ref.sha256,
        bucket=collection.manifest_ref.bucket,
        key=collection.manifest_ref.key,
    )

    actual_sha256 = await compute_sha256_async(content)
    if actual_sha256 != collection.manifest_ref.sha256:
        raise ValueError(
            f"Manifest integrity check failed: expected {collection.manifest_ref.sha256}, "
            f"got {actual_sha256}"
        )

    data = deserialize_object(content)
    return CollectionManifestV1.model_validate(data)


async def _fetch_chunk(
    ref: ObjectRef,
    *,
    on_bytes: Callable[[int], None] | None = None,
) -> CollectionChunkV1:
    """Fetch and parse a single chunk."""
    content = await cached_blob_download(
        sha256=ref.sha256,
        bucket=ref.bucket,
        key=ref.key,
    )
    if on_bytes is not None:
        # Callers charge ref.size_bytes before download; charge any excess if
        # actual downloaded bytes exceed the manifest metadata.
        extra_bytes = len(content) - max(0, ref.size_bytes)
        if extra_bytes > 0:
            on_bytes(extra_bytes)

    actual_sha256 = await compute_sha256_async(content)
    if actual_sha256 != ref.sha256:
        raise ValueError(
            f"Chunk integrity check failed: expected {ref.sha256}, got {actual_sha256}"
        )

    data = deserialize_object(content)
    return CollectionChunkV1.model_validate(data)


async def _fetch_chunk_item(
    ref: ObjectRef,
    local_index: int,
    *,
    on_bytes: Callable[[int], None] | None = None,
) -> Any:
    """Fetch a single item from a chunk.

    Args:
        ref: ObjectRef to the chunk.
        local_index: Index within the chunk's items array.
        on_bytes: Optional byte-budget callback charged for chunk/payload sizes.

    Returns:
        The item at the given index.
    """
    chunk = await _fetch_chunk(ref, on_bytes=on_bytes)
    if local_index < 0 or local_index >= len(chunk.items):
        raise IndexError(
            f"Chunk index {local_index} out of range for chunk with {len(chunk.items)} items"
        )
    return chunk.items[local_index]


async def get_collection_page(
    collection: CollectionObject,
    offset: int = 0,
    limit: int | None = None,
    *,
    on_bytes: Callable[[int], None] | None = None,
) -> list[Any]:
    """Get a page of items from a collection.

    Args:
        collection: CollectionObject handle.
        offset: Starting index (0-indexed).
        limit: Maximum items to return (None = all remaining).
        on_bytes: Optional byte-budget callback charged before downloading chunks.

    Returns:
        List of items (raw values or StoredObject dicts depending on element_kind).
    """
    if offset < 0:
        raise ValueError(f"offset must be >= 0, got {offset}")
    if offset >= collection.count:
        return []
    if limit == 0:
        return []

    # None means all remaining items; explicit 0 handled above
    if limit is None:
        limit = collection.count - offset
    end = min(offset + limit, collection.count)

    manifest = await _fetch_manifest(collection)

    # Calculate which chunks we need
    start_chunk = offset // collection.chunk_size
    end_chunk = (end - 1) // collection.chunk_size

    if on_bytes is not None:
        for chunk_idx in range(start_chunk, end_chunk + 1):
            on_bytes(manifest.chunks[chunk_idx].size_bytes)

    async def _fetch_chunk_slice(chunk_idx: int) -> list[Any]:
        chunk = (
            await _fetch_chunk(manifest.chunks[chunk_idx], on_bytes=on_bytes)
            if on_bytes is not None
            else await _fetch_chunk(manifest.chunks[chunk_idx])
        )

        # Calculate slice within this chunk
        chunk_start = chunk_idx * collection.chunk_size
        local_start = max(0, offset - chunk_start)
        local_end = min(len(chunk.items), end - chunk_start)

        return chunk.items[local_start:local_end]

    chunk_slices = await map_bounded(
        range(start_chunk, end_chunk + 1),
        _fetch_chunk_slice,
        max_concurrency=COLLECTION_IO_MAX_CONCURRENCY,
        yield_every=COLLECTION_IO_YIELD_EVERY,
    )

    items: list[Any] = []
    for chunk_slice in chunk_slices:
        items.extend(chunk_slice)

    return items


def _stored_object_ref_bytes(stored: StoredObject) -> int:
    match stored:
        case ExternalObject(ref=ref):
            return max(0, ref.size_bytes)
        case CollectionObject(manifest_ref=ref):
            return max(0, ref.size_bytes)
        case _:
            return 0


async def _retrieve_collection_stored_object(
    stored: StoredObject,
    *,
    on_bytes: Callable[[int], None] | None = None,
) -> Any:
    if isinstance(stored, CollectionObject):
        if stored.index is not None:
            return await get_collection_item(stored, stored.index, on_bytes=on_bytes)
        return await materialize_collection_values(stored, on_bytes=on_bytes)
    return await retrieve_stored_object(stored)


async def get_collection_item(
    collection: CollectionObject,
    index: int,
    *,
    on_bytes: Callable[[int], None] | None = None,
) -> Any:
    """Get a single item from a collection by index.

    Args:
        collection: CollectionObject handle.
        index: Item index (0-indexed, supports negative indexing).
        on_bytes: Optional byte-budget callback charged before downloading data.

    Returns:
        The item at the given index.

    Raises:
        IndexError: If index is out of bounds.
    """
    # Handle negative indexing
    if index < 0:
        index = collection.count + index
    if index < 0 or index >= collection.count:
        raise IndexError(
            f"Collection index {index} out of range [0, {collection.count})"
        )

    manifest = await _fetch_manifest(collection)

    chunk_idx = index // collection.chunk_size
    local_idx = index % collection.chunk_size

    chunk_ref = manifest.chunks[chunk_idx]
    if on_bytes is not None:
        on_bytes(chunk_ref.size_bytes)

    item = (
        await _fetch_chunk_item(chunk_ref, local_idx, on_bytes=on_bytes)
        if on_bytes is not None
        else await _fetch_chunk_item(chunk_ref, local_idx)
    )

    if collection.element_kind == "value":
        return item

    stored = StoredObjectValidator.validate_python(item)
    if on_bytes is not None:
        on_bytes(_stored_object_ref_bytes(stored))
    return await _retrieve_collection_stored_object(stored, on_bytes=on_bytes)


async def materialize_collection_values(
    collection: CollectionObject,
    offset: int = 0,
    limit: int | None = None,
    *,
    on_bytes: Callable[[int], None] | None = None,
) -> list[Any]:
    """Materialize collection items to raw values.

    For element_kind="value", this is equivalent to get_collection_page.
    For element_kind="stored_object", this retrieves each StoredObject to its value.

    WARNING: This can be expensive for large collections. Use paging when possible.

    Args:
        collection: CollectionObject handle.
        offset: Starting index (0-indexed).
        limit: Maximum items to return (None = all remaining).
        on_bytes: Optional byte-budget callback charged across chunks and items.

    Returns:
        List of raw values.
    """
    items = (
        await get_collection_page(collection, offset, limit, on_bytes=on_bytes)
        if on_bytes is not None
        else await get_collection_page(collection, offset, limit)
    )

    if collection.element_kind == "value":
        return items

    validated_items = [StoredObjectValidator.validate_python(item) for item in items]
    if on_bytes is not None:
        for stored in validated_items:
            on_bytes(_stored_object_ref_bytes(stored))

    # element_kind == "stored_object": retrieve each handle with bounded
    # parallelism, storing by fixed index and yielding periodically so large
    # inline-handle collections cannot monopolize the shared I/O loop.
    async def _materialize_item(stored: StoredObject) -> Any:
        return await _retrieve_collection_stored_object(stored, on_bytes=on_bytes)

    return await map_bounded(
        validated_items,
        _materialize_item,
        max_concurrency=COLLECTION_IO_MAX_CONCURRENCY,
        yield_every=COLLECTION_IO_YIELD_EVERY,
    )


# === Temporal Activities === #


class CollectionActivities:
    """Container for collection-related Temporal activities."""

    def __new__(cls) -> None:
        raise RuntimeError("This class should not be instantiated")

    @classmethod
    def get_activities(cls) -> list[Callable[..., Any]]:
        """Load and return all activities in the class."""
        return [
            fn
            for method_name in dir(cls)
            if hasattr(
                fn := getattr(cls, method_name),
                "__temporal_activity_definition",
            )
        ]

    @staticmethod
    @activity.defn
    async def store_collection_activity(
        prefix: str,
        items: list[Any],
        element_kind: Literal["value", "stored_object"] = "value",
        chunk_size: int | None = None,
    ) -> CollectionObject:
        """Store a collection as chunked manifest.

        Temporal activity wrapper for store_collection().
        """
        return await store_collection(
            prefix=prefix,
            items=items,
            element_kind=element_kind,
            chunk_size=chunk_size,
        )

    @staticmethod
    @activity.defn
    async def get_collection_page_activity(
        collection: CollectionObject,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[Any]:
        """Get a page of items from a collection.

        Temporal activity wrapper for get_collection_page().
        """
        return await get_collection_page(collection, offset, limit)

    @staticmethod
    @activity.defn
    async def get_collection_item_activity(
        collection: CollectionObject,
        index: int,
    ) -> Any:
        """Get a single item from a collection by index.

        Temporal activity wrapper for get_collection_item().
        """
        return await get_collection_item(collection, index)

    @staticmethod
    @activity.defn
    async def materialize_collection_values_activity(
        collection: CollectionObject,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[Any]:
        """Materialize collection items to raw values.

        Temporal activity wrapper for materialize_collection_values().
        """
        return await materialize_collection_values(collection, offset, limit)
