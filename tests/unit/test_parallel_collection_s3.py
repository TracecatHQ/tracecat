"""Tests for bounded parallel S3 I/O in collection storage, gather, and subflow sync."""

from __future__ import annotations

import asyncio
import json
import random
from typing import Any
from unittest.mock import patch

import pytest
from botocore.exceptions import HTTPClientError
from temporalio.exceptions import ApplicationError

from tracecat import config
from tracecat.dsl.action import (
    DSLActivities,
    FinalizeGatherActivityInput,
    SynchronizeCollectionObjectActivityInput,
    _partition_errors,
    _store_collection_as_refs,
)
from tracecat.dsl.enums import StreamErrorHandlingStrategy
from tracecat.dsl.types import ActionErrorInfo
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)
from tracecat.storage import blob
from tracecat.storage.backends import S3ObjectStorage
from tracecat.storage.collection import (
    COLLECTION_IO_MAX_CONCURRENCY,
    get_collection_page,
    materialize_collection_values,
    store_collection,
)
from tracecat.storage.object import (
    CollectionObject,
    ExternalObject,
    InlineObject,
    ObjectRef,
    StoredObject,
    reset_object_storage,
    set_object_storage,
)
from tracecat.storage.utils import _blob_cache, compute_sha256, serialize_object
from tracecat.temporal.errors import extract_error_classification


class _DelayedBlobStore:
    """In-memory blob storage with per-key async delays and concurrency tracking."""

    def __init__(
        self,
        *,
        put_delays: dict[str, float] | None = None,
        get_delays: dict[str, float] | None = None,
        default_delay: float = 0.006,
    ) -> None:
        self.blobs: dict[str, bytes] = {}
        self.put_delays = put_delays or {}
        self.get_delays = get_delays or {}
        self.default_delay = default_delay
        self.in_flight_puts = 0
        self.peak_puts = 0
        self.in_flight_gets = 0
        self.peak_gets = 0
        self.in_flight_total = 0
        self.peak_total = 0
        self.put_barrier_target: int | None = None
        self.put_barrier = asyncio.Event()
        self.get_barrier_target: int | None = None
        self.get_barrier = asyncio.Event()

    def _resolve_delay(self, key: str, overrides: dict[str, float]) -> float:
        for fragment, delay in overrides.items():
            if fragment in key:
                return delay
        return self.default_delay

    def reset_stats(self) -> None:
        self.in_flight_puts = 0
        self.peak_puts = 0
        self.in_flight_gets = 0
        self.peak_gets = 0
        self.in_flight_total = 0
        self.peak_total = 0
        self.put_barrier_target = None
        self.put_barrier = asyncio.Event()
        self.get_barrier_target = None
        self.get_barrier = asyncio.Event()

    def seed_external(self, *, bucket: str, key: str, value: Any) -> ExternalObject:
        raw = serialize_object(value)
        sha = compute_sha256(raw)
        self.blobs[f"{bucket}/{key}"] = raw
        return ExternalObject(
            ref=ObjectRef(bucket=bucket, key=key, size_bytes=len(raw), sha256=sha),
            typename=type(value).__name__,
        )

    def install(self, monkeypatch: pytest.MonkeyPatch, bucket: str) -> None:
        async def _ensure_bucket_exists(_bucket: str) -> None:
            return None

        async def _upload_file(
            content: bytes,
            key: str,
            bucket: str,
            content_type: str = "application/json",
        ) -> None:
            del content_type
            self.in_flight_puts += 1
            self.in_flight_total += 1
            self.peak_puts = max(self.peak_puts, self.in_flight_puts)
            self.peak_total = max(self.peak_total, self.in_flight_total)
            try:
                if (
                    self.put_barrier_target is not None
                    and "/items/" in key
                    and not self.put_barrier.is_set()
                ):
                    if self.in_flight_puts >= self.put_barrier_target:
                        self.put_barrier.set()
                    else:
                        await asyncio.wait_for(self.put_barrier.wait(), timeout=2.0)
                if delay := self._resolve_delay(key, self.put_delays):
                    await asyncio.sleep(delay)
                self.blobs[f"{bucket}/{key}"] = content
            finally:
                self.in_flight_puts -= 1
                self.in_flight_total -= 1

        async def _download_file(key: str, bucket: str) -> bytes:
            self.in_flight_gets += 1
            self.in_flight_total += 1
            self.peak_gets = max(self.peak_gets, self.in_flight_gets)
            self.peak_total = max(self.peak_total, self.in_flight_total)
            try:
                if (
                    self.get_barrier_target is not None
                    and "/items/" in key
                    and not self.get_barrier.is_set()
                ):
                    if self.in_flight_gets >= self.get_barrier_target:
                        self.get_barrier.set()
                    else:
                        await asyncio.wait_for(self.get_barrier.wait(), timeout=2.0)
                if delay := self._resolve_delay(key, self.get_delays):
                    await asyncio.sleep(delay)
                full_key = f"{bucket}/{key}"
                if full_key not in self.blobs:
                    raise FileNotFoundError(f"Blob not found: {full_key}")
                return self.blobs[full_key]
            finally:
                self.in_flight_gets -= 1
                self.in_flight_total -= 1

        monkeypatch.setattr(blob, "ensure_bucket_exists", _ensure_bucket_exists)
        monkeypatch.setattr(blob, "upload_file", _upload_file)
        monkeypatch.setattr(blob, "download_file", _download_file)
        monkeypatch.setattr(
            blob, "_verified_buckets", set(blob._verified_buckets) | {bucket}
        )


def _clear_blob_cache() -> None:
    with _blob_cache._lock:
        _blob_cache._cache.clear()


@pytest.fixture(autouse=True)
def reset_storage_state() -> Any:
    _clear_blob_cache()
    reset_object_storage()
    try:
        yield
    finally:
        _clear_blob_cache()
        reset_object_storage()


# === Collection chunk & value storage parallelism tests === #


@pytest.mark.anyio
async def test_store_collection_and_get_collection_page_parallel_bounded_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chunk uploads and paged downloads run with bounded parallelism and preserve order."""
    rng = random.Random(101)
    num_chunks = 32
    chunk_size = 5
    items = [{"idx": i, "label": f"row-{i}"} for i in range(num_chunks * chunk_size)]

    put_delays = {f"/chunks/{i}.": rng.uniform(0.002, 0.014) for i in range(num_chunks)}
    get_delays = {f"/chunks/{i}.": rng.uniform(0.002, 0.014) for i in range(num_chunks)}
    put_delays["/chunks/0."] = 0.025
    put_delays[f"/chunks/{num_chunks - 1}."] = 0.001
    get_delays["/chunks/0."] = 0.025
    get_delays[f"/chunks/{num_chunks - 1}."] = 0.001

    store = _DelayedBlobStore(
        put_delays=put_delays,
        get_delays=get_delays,
        default_delay=0.002,
    )
    store.install(monkeypatch, "test-bucket")

    collection = await store_collection(
        prefix="ws-1/wf-1/chunks-order",
        items=items,
        element_kind="value",
        chunk_size=chunk_size,
        bucket="test-bucket",
    )

    assert 1 < store.peak_puts <= COLLECTION_IO_MAX_CONCURRENCY
    manifest = json.loads(store.blobs[f"test-bucket/{collection.manifest_ref.key}"])
    for i, chunk_ref in enumerate(manifest["chunks"]):
        assert chunk_ref["key"].startswith(f"ws-1/wf-1/chunks-order/chunks/{i}.")

    _clear_blob_cache()
    store.reset_stats()
    assert await get_collection_page(collection) == items
    assert 1 < store.peak_gets <= COLLECTION_IO_MAX_CONCURRENCY

    _clear_blob_cache()
    store.reset_stats()
    assert await get_collection_page(collection, offset=13, limit=97) == items[13:110]
    assert 1 < store.peak_gets <= COLLECTION_IO_MAX_CONCURRENCY


@pytest.mark.anyio
async def test_store_collection_chunk_upload_failure_writes_no_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a chunk upload fails, store_collection raises and never writes a manifest."""
    store = _DelayedBlobStore(default_delay=0.002)
    store.install(monkeypatch, "test-bucket")
    original_upload = blob.upload_file

    async def _fail_chunk_5(
        content: bytes, key: str, bucket: str, content_type: str = "application/json"
    ) -> None:
        if "/chunks/5." in key:
            raise HTTPClientError(error=RuntimeError("chunk 5 upload reset"))
        await original_upload(
            content=content, key=key, bucket=bucket, content_type=content_type
        )

    monkeypatch.setattr(blob, "upload_file", _fail_chunk_5)

    with pytest.raises(HTTPClientError):
        await store_collection(
            prefix="ws-1/wf-1/chunk-fail",
            items=[{"idx": i} for i in range(100)],
            element_kind="value",
            chunk_size=5,
            bucket="test-bucket",
        )

    assert not any("/manifest." in k for k in store.blobs)


@pytest.mark.anyio
async def test_store_collection_as_refs_and_materialize_fill_concurrency_bound_and_keep_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_store_collection_as_refs and materialize_collection_values saturate the bound deterministically."""
    rng = random.Random(202)
    item_count = 64
    items = [{"idx": i, "payload": f"v-{i}"} for i in range(item_count)]
    item_delays = {f"/items/{i}.": rng.uniform(0.001, 0.010) for i in range(item_count)}

    store = _DelayedBlobStore(
        put_delays=item_delays,
        get_delays=item_delays,
        default_delay=0.001,
    )
    store.install(monkeypatch, "test-bucket")
    store.put_barrier_target = COLLECTION_IO_MAX_CONCURRENCY
    set_object_storage(S3ObjectStorage(bucket="test-bucket", threshold_bytes=0))

    collection = await _store_collection_as_refs("ws-1/wf-1/refs", items)
    assert store.peak_puts == COLLECTION_IO_MAX_CONCURRENCY

    _clear_blob_cache()
    store.reset_stats()
    store.get_barrier_target = COLLECTION_IO_MAX_CONCURRENCY

    assert await materialize_collection_values(collection) == items
    assert store.peak_gets == COLLECTION_IO_MAX_CONCURRENCY


# === Activity loops: synchronize_collection_object_activity & finalize_gather_activity === #


@pytest.mark.anyio
@pytest.mark.parametrize("externalized", [True, False], ids=["externalized", "inline"])
async def test_synchronize_collection_object_activity_parallel_order_and_streaming_bound(
    monkeypatch: pytest.MonkeyPatch,
    externalized: bool,
) -> None:
    """Subflow sync preserves exact index order and caps both S3 and in-flight memory."""
    monkeypatch.setattr(
        config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", externalized
    )
    rng = random.Random(303)
    item_count = 64
    store = _DelayedBlobStore(default_delay=0.006)
    store.install(monkeypatch, "test-bucket")

    inputs: list[StoredObject] = []
    expected: list[dict[str, Any]] = []
    for i in range(item_count):
        val = {"child": i, "status": "ok"}
        expected.append(val)
        inputs.append(
            store.seed_external(
                bucket="test-bucket",
                key=f"ws-1/wf-1/child/{i}.json",
                value=val,
            )
        )
        store.get_delays[f"/child/{i}.json"] = rng.uniform(0.003, 0.014)
        store.put_delays[f"/items/{i}."] = rng.uniform(0.003, 0.014)

    store.get_delays["/child/0.json"] = 0.025
    store.get_delays[f"/child/{item_count - 1}.json"] = 0.001

    in_flight_materialized = 0
    peak_materialized = 0

    class _TrackingStorage(S3ObjectStorage):
        async def retrieve(self, stored: StoredObject) -> Any:
            nonlocal in_flight_materialized, peak_materialized
            value = await super().retrieve(stored)
            if externalized:
                in_flight_materialized += 1
                peak_materialized = max(peak_materialized, in_flight_materialized)
            return value

        async def store(self, key: str, data: Any) -> StoredObject:
            nonlocal in_flight_materialized
            try:
                return await super().store(key, data)
            finally:
                if externalized:
                    in_flight_materialized -= 1

    set_object_storage(_TrackingStorage(bucket="test-bucket", threshold_bytes=0))

    synced = await DSLActivities.synchronize_collection_object_activity(
        SynchronizeCollectionObjectActivityInput(
            collection=inputs,
            key="ws-1/wf-1/synced",
        )
    )

    assert 1 < store.peak_total <= COLLECTION_IO_MAX_CONCURRENCY
    if externalized:
        assert isinstance(synced, CollectionObject)
        assert 1 < peak_materialized <= COLLECTION_IO_MAX_CONCURRENCY
        _clear_blob_cache()
        assert await materialize_collection_values(synced) == expected
    else:
        assert isinstance(synced, InlineObject)
        assert synced.data == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error_strategy",
    [
        StreamErrorHandlingStrategy.PARTITION,
        StreamErrorHandlingStrategy.RAISE,
        StreamErrorHandlingStrategy.DROP,
        StreamErrorHandlingStrategy.INCLUDE,
    ],
)
@pytest.mark.parametrize("drop_nulls", [False, True])
async def test_finalize_gather_activity_randomized_delays_match_serial_order_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    error_strategy: StreamErrorHandlingStrategy,
    drop_nulls: bool,
) -> None:
    """Gather output order and error partitioning match serial execution under random delays."""
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True)
    rng = random.Random(404)
    item_count = 48
    store = _DelayedBlobStore(default_delay=0.005)
    store.install(monkeypatch, "test-bucket")

    raw_items: list[Any] = []
    inputs: list[StoredObject] = []
    for i in range(item_count):
        if i % 9 == 0:
            val: Any = None
        elif i % 5 == 0:
            val = ActionErrorInfo(
                ref=f"step_{i}",
                message=f"error at {i}",
                type="RuntimeError",
            ).model_dump()
        else:
            val = {"stream": i, "value": f"ok-{i}"}
        raw_items.append(val)
        inputs.append(
            store.seed_external(
                bucket="test-bucket",
                key=f"ws-1/wf-1/stream/{i}.json",
                value=val,
            )
        )
        store.get_delays[f"/stream/{i}.json"] = rng.uniform(0.002, 0.012)
        store.put_delays[f"/items/{i}."] = rng.uniform(0.002, 0.012)

    store.get_delays["/stream/0.json"] = 0.025
    store.get_delays[f"/stream/{item_count - 1}.json"] = 0.001

    set_object_storage(S3ObjectStorage(bucket="test-bucket", threshold_bytes=0))

    finalized = await DSLActivities.finalize_gather_activity(
        FinalizeGatherActivityInput(
            collection=inputs,
            key="ws-1/wf-1/gather-out",
            drop_nulls=drop_nulls,
            error_strategy=error_strategy,
        )
    )

    assert 1 < store.peak_gets <= COLLECTION_IO_MAX_CONCURRENCY
    assert 1 < store.peak_puts <= COLLECTION_IO_MAX_CONCURRENCY

    expected_values = (
        [v for v in raw_items if v is not None] if drop_nulls else list(raw_items)
    )
    match error_strategy:
        case StreamErrorHandlingStrategy.PARTITION | StreamErrorHandlingStrategy.RAISE:
            expected_results, expected_errors = _partition_errors(expected_values)
        case StreamErrorHandlingStrategy.DROP:
            expected_results, _ = _partition_errors(expected_values)
            expected_errors = []
        case StreamErrorHandlingStrategy.INCLUDE:
            expected_results = list(expected_values)
            expected_errors = []

    assert isinstance(finalized.result, CollectionObject)
    _clear_blob_cache()
    assert await materialize_collection_values(finalized.result) == expected_results
    assert finalized.errors == expected_errors


# === Negative failure & lowest-index error-classification tests === #


@pytest.mark.anyio
@pytest.mark.parametrize(
    (
        "item_1_mode",
        "item_10_mode",
        "expected_kind",
        "expected_retry",
        "expected_cause",
    ),
    [
        (
            "invalid",
            "transport",
            RuntimeErrorKind.STORAGE_MATERIALIZATION_INVALID_DATA,
            RetryDisposition.NON_RETRYABLE,
            "ValueError",
        ),
        (
            "transport",
            "invalid",
            RuntimeErrorKind.STORAGE_MATERIALIZATION_TRANSPORT_UNAVAILABLE,
            RetryDisposition.RETRYABLE,
            "HTTPClientError",
        ),
    ],
    ids=["slow-invalid-beats-fast-transport", "slow-transport-beats-fast-invalid"],
)
async def test_finalize_gather_activity_lowest_index_error_wins_across_classifications(
    monkeypatch: pytest.MonkeyPatch,
    item_1_mode: str,
    item_10_mode: str,
    expected_kind: RuntimeErrorKind,
    expected_retry: RetryDisposition,
    expected_cause: str,
) -> None:
    """Slow failure at item 1 beats fast failure at item 10, reproducing serial classification."""
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True)
    store = _DelayedBlobStore(default_delay=0.0)
    store.install(monkeypatch, "test-bucket")

    inputs: list[StoredObject] = [
        store.seed_external(
            bucket="test-bucket",
            key=f"ws-1/wf-1/race/{i}.json",
            value={"idx": i},
        )
        for i in range(20)
    ]

    item_10_failed = asyncio.Event()
    original_download = blob.download_file

    async def _download_with_mixed_failures(key: str, bucket: str) -> bytes:
        if key.endswith("/10.json"):
            item_10_failed.set()
            if item_10_mode == "transport":
                raise HTTPClientError(error=RuntimeError("fast transport failure"))
            return b'{"corrupted": true}'
        if key.endswith("/1.json"):
            await item_10_failed.wait()
            await asyncio.sleep(0.01)
            if item_1_mode == "transport":
                raise HTTPClientError(error=RuntimeError("slow transport failure"))
            return b'{"corrupted": true}'
        return await original_download(key=key, bucket=bucket)

    monkeypatch.setattr(blob, "download_file", _download_with_mixed_failures)
    monkeypatch.setattr("tracecat.storage.utils.STORAGE_TRANSPORT_RETRY_ATTEMPTS", 1)
    set_object_storage(S3ObjectStorage(bucket="test-bucket", threshold_bytes=0))

    with pytest.raises(ApplicationError) as exc_info:
        await DSLActivities.finalize_gather_activity(
            FinalizeGatherActivityInput(
                collection=inputs,
                key="ws-1/wf-1/race-out",
                error_strategy=StreamErrorHandlingStrategy.PARTITION,
            )
        )

    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.owner is RuntimeErrorOwner.PLATFORM
    assert classification.kind is expected_kind
    assert classification.retry_disposition is expected_retry
    assert classification.cause_type == expected_cause


@pytest.mark.anyio
async def test_synchronize_simultaneous_worker_failures_capture_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simultaneous failures across all workers classify and capture Sentry only once."""
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True)
    store = _DelayedBlobStore(default_delay=0.0)
    store.install(monkeypatch, "test-bucket")

    inputs: list[StoredObject] = [
        store.seed_external(
            bucket="test-bucket",
            key=f"ws-1/wf-1/outage/{i}.json",
            value={"idx": i},
        )
        for i in range(COLLECTION_IO_MAX_CONCURRENCY)
    ]

    ready_count = 0
    release_outage = asyncio.Event()

    async def _fail_all_downloads(key: str, bucket: str) -> bytes:
        del key, bucket
        nonlocal ready_count
        ready_count += 1
        if ready_count == COLLECTION_IO_MAX_CONCURRENCY:
            release_outage.set()
        await release_outage.wait()
        raise HTTPClientError(error=RuntimeError("S3 outage"))

    monkeypatch.setattr(blob, "download_file", _fail_all_downloads)
    monkeypatch.setattr("tracecat.storage.utils.STORAGE_TRANSPORT_RETRY_ATTEMPTS", 1)
    set_object_storage(S3ObjectStorage(bucket="test-bucket", threshold_bytes=0))

    with (
        patch("tracecat.temporal.errors.capture_activity_failure") as capture_mock,
        pytest.raises(ApplicationError) as exc_info,
    ):
        await DSLActivities.synchronize_collection_object_activity(
            SynchronizeCollectionObjectActivityInput(
                collection=inputs,
                key="ws-1/wf-1/outage-out",
            )
        )

    assert capture_mock.call_count == 1
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert (
        classification.kind
        is RuntimeErrorKind.STORAGE_MATERIALIZATION_TRANSPORT_UNAVAILABLE
    )


@pytest.mark.anyio
async def test_parallel_collection_read_integrity_failure_raises_value_error_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corrupt chunk or item blobs raise ValueError directly, never ExceptionGroup."""
    store = _DelayedBlobStore(default_delay=0.002)
    store.install(monkeypatch, "test-bucket")
    set_object_storage(S3ObjectStorage(bucket="test-bucket", threshold_bytes=0))

    items = [{"idx": i} for i in range(40)]
    chunked = await store_collection(
        prefix="ws-1/wf-1/corrupt-chunk",
        items=items,
        element_kind="value",
        chunk_size=5,
        bucket="test-bucket",
    )

    manifest = json.loads(store.blobs[f"test-bucket/{chunked.manifest_ref.key}"])
    bad_chunk_key = manifest["chunks"][4]["key"]
    store.blobs[f"test-bucket/{bad_chunk_key}"] = b'{"tampered": true}'
    _clear_blob_cache()

    with pytest.raises(ValueError, match="Chunk integrity check failed") as chunk_exc:
        await get_collection_page(chunked)
    assert not isinstance(chunk_exc.value, ExceptionGroup)

    refs_coll = await _store_collection_as_refs("ws-1/wf-1/corrupt-item", items[:20])
    item_12_keys = [k for k in store.blobs if "ws-1/wf-1/corrupt-item/items/12." in k]
    assert len(item_12_keys) == 1
    store.blobs[item_12_keys[0]] = b'{"tampered": true}'
    _clear_blob_cache()

    with pytest.raises(ValueError, match="Integrity check failed") as item_exc:
        await materialize_collection_values(refs_coll)
    assert not isinstance(item_exc.value, ExceptionGroup)
