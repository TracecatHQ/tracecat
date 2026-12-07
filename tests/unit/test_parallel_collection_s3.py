"""Tests for bounded parallel S3 I/O in collection storage, gather, and subflow sync."""

from __future__ import annotations

import asyncio
import json
import random
from typing import Any

import pytest
from botocore.exceptions import HTTPClientError
from temporalio.exceptions import ApplicationError

from tracecat import config
from tracecat.dsl.action import (
    DSLActivities,
    FinalizeGatherActivityInput,
    SynchronizeCollectionObjectActivityInput,
    _partition_errors,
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
        default_delay: float = 0.004,
    ) -> None:
        self.blobs: dict[str, bytes] = {}
        self.put_delays = put_delays or {}
        self.get_delays = get_delays or {}
        self.default_delay = default_delay
        self.in_flight_puts = self.peak_puts = 0
        self.in_flight_gets = self.peak_gets = 0

    def _delay(self, key: str, overrides: dict[str, float]) -> float:
        return next(
            (d for frag, d in overrides.items() if frag in key), self.default_delay
        )

    def seed_external(
        self,
        bucket: str,
        prefix: str,
        values: list[Any],
        *,
        rng: random.Random | None = None,
    ) -> list[StoredObject]:
        objs: list[StoredObject] = []
        for i, val in enumerate(values):
            key = f"{prefix}/{i}.json"
            raw = serialize_object(val)
            sha = compute_sha256(raw)
            self.blobs[f"{bucket}/{key}"] = raw
            objs.append(
                ExternalObject(
                    ref=ObjectRef(
                        bucket=bucket, key=key, size_bytes=len(raw), sha256=sha
                    ),
                    typename=type(val).__name__,
                )
            )
            if rng is not None:
                self.get_delays[f"/{i}.json"] = rng.uniform(0.002, 0.010)
                self.put_delays[f"/items/{i}."] = rng.uniform(0.002, 0.010)
        if rng is not None and values:
            self.get_delays["/0.json"] = 0.02
            self.get_delays[f"/{len(values) - 1}.json"] = 0.001
        return objs

    def install(self, monkeypatch: pytest.MonkeyPatch, bucket: str) -> None:
        async def _ensure(_bucket: str) -> None:
            return None

        async def _upload(
            content: bytes,
            key: str,
            bucket: str,
            content_type: str = "application/json",
        ) -> None:
            del content_type
            self.in_flight_puts += 1
            self.peak_puts = max(self.peak_puts, self.in_flight_puts)
            try:
                if delay := self._delay(key, self.put_delays):
                    await asyncio.sleep(delay)
                self.blobs[f"{bucket}/{key}"] = content
            finally:
                self.in_flight_puts -= 1

        async def _download(key: str, bucket: str) -> bytes:
            self.in_flight_gets += 1
            self.peak_gets = max(self.peak_gets, self.in_flight_gets)
            try:
                if delay := self._delay(key, self.get_delays):
                    await asyncio.sleep(delay)
                return self.blobs[f"{bucket}/{key}"]
            finally:
                self.in_flight_gets -= 1

        monkeypatch.setattr(blob, "ensure_bucket_exists", _ensure)
        monkeypatch.setattr(blob, "upload_file", _upload)
        monkeypatch.setattr(blob, "download_file", _download)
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


@pytest.mark.anyio
async def test_store_collection_and_get_collection_page_parallel_bounded_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chunk uploads and paged downloads run with bounded parallelism and preserve order."""
    rng = random.Random(101)
    num_chunks = 32
    items = [{"idx": i} for i in range(num_chunks * 5)]
    delays = {f"/chunks/{i}.": rng.uniform(0.002, 0.012) for i in range(num_chunks)}
    delays["/chunks/0."], delays[f"/chunks/{num_chunks - 1}."] = 0.02, 0.001

    store = _DelayedBlobStore(put_delays=delays, get_delays=delays, default_delay=0.002)
    store.install(monkeypatch, "test-bucket")

    coll = await store_collection(
        "ws-1/wf-1/col",
        items,
        element_kind="value",
        chunk_size=5,
        bucket="test-bucket",
    )
    assert 1 < store.peak_puts <= COLLECTION_IO_MAX_CONCURRENCY
    manifest = json.loads(store.blobs[f"test-bucket/{coll.manifest_ref.key}"])
    assert [
        c["key"].split("/chunks/")[1].split(".")[0] for c in manifest["chunks"]
    ] == [str(i) for i in range(num_chunks)]

    _clear_blob_cache()
    assert await get_collection_page(coll) == items
    assert 1 < store.peak_gets <= COLLECTION_IO_MAX_CONCURRENCY
    _clear_blob_cache()
    assert await get_collection_page(coll, offset=13, limit=97) == items[13:110]


@pytest.mark.anyio
async def test_store_collection_chunk_upload_failure_writes_no_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a chunk upload fails, store_collection raises and never writes a manifest."""
    store = _DelayedBlobStore(default_delay=0.002)
    store.install(monkeypatch, "test-bucket")
    orig_upload = blob.upload_file

    async def _fail_chunk_5(
        content: bytes, key: str, bucket: str, content_type: str = "application/json"
    ) -> None:
        if "/chunks/5." in key:
            raise HTTPClientError(error=RuntimeError("chunk 5 upload reset"))
        await orig_upload(
            content=content, key=key, bucket=bucket, content_type=content_type
        )

    monkeypatch.setattr(blob, "upload_file", _fail_chunk_5)
    with pytest.raises(HTTPClientError):
        await store_collection(
            "ws-1/wf-1/chunk-fail",
            [{"idx": i} for i in range(100)],
            element_kind="value",
            chunk_size=5,
            bucket="test-bucket",
        )
    assert not any("/manifest." in k for k in store.blobs)


@pytest.mark.anyio
async def test_synchronize_collection_object_activity_parallel_order_and_streaming_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subflow sync preserves exact index order and caps both S3 and in-flight memory."""
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True)
    store = _DelayedBlobStore()
    store.install(monkeypatch, "test-bucket")
    expected = [{"child": i} for i in range(48)]
    inputs = store.seed_external(
        "test-bucket", "ws-1/wf-1/child", expected, rng=random.Random(303)
    )

    in_flight = peak_materialized = 0

    class _TrackingStorage(S3ObjectStorage):
        async def retrieve(self, stored: StoredObject) -> Any:
            nonlocal in_flight, peak_materialized
            value = await super().retrieve(stored)
            in_flight += 1
            peak_materialized = max(peak_materialized, in_flight)
            return value

        async def store(self, key: str, data: Any) -> StoredObject:
            nonlocal in_flight
            try:
                return await super().store(key, data)
            finally:
                in_flight -= 1

    set_object_storage(_TrackingStorage(bucket="test-bucket", threshold_bytes=0))
    synced = await DSLActivities.synchronize_collection_object_activity(
        SynchronizeCollectionObjectActivityInput(
            collection=inputs, key="ws-1/wf-1/synced"
        )
    )

    assert isinstance(synced, CollectionObject)
    assert 1 < store.peak_gets <= COLLECTION_IO_MAX_CONCURRENCY
    assert 1 < store.peak_puts <= COLLECTION_IO_MAX_CONCURRENCY
    assert 1 < peak_materialized <= COLLECTION_IO_MAX_CONCURRENCY
    _clear_blob_cache()
    assert await materialize_collection_values(synced) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error_strategy",
    [
        StreamErrorHandlingStrategy.PARTITION,
        StreamErrorHandlingStrategy.DROP,
        StreamErrorHandlingStrategy.INCLUDE,
    ],
)
async def test_finalize_gather_activity_randomized_delays_match_serial_order_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    error_strategy: StreamErrorHandlingStrategy,
) -> None:
    """Gather output order and error partitioning match serial execution under random delays."""
    monkeypatch.setattr(config, "TRACECAT__RESULT_EXTERNALIZATION_ENABLED", True)
    store = _DelayedBlobStore()
    store.install(monkeypatch, "test-bucket")
    raw_items: list[Any] = [
        None
        if i % 9 == 0
        else ActionErrorInfo(
            ref=f"step_{i}", message=f"err {i}", type="RuntimeError"
        ).model_dump()
        if i % 5 == 0
        else {"stream": i}
        for i in range(48)
    ]
    inputs = store.seed_external(
        "test-bucket", "ws-1/wf-1/stream", raw_items, rng=random.Random(404)
    )
    set_object_storage(S3ObjectStorage(bucket="test-bucket", threshold_bytes=0))

    finalized = await DSLActivities.finalize_gather_activity(
        FinalizeGatherActivityInput(
            collection=inputs,
            key="ws-1/wf-1/gather-out",
            drop_nulls=True,
            error_strategy=error_strategy,
        )
    )
    assert 1 < store.peak_gets <= COLLECTION_IO_MAX_CONCURRENCY
    assert 1 < store.peak_puts <= COLLECTION_IO_MAX_CONCURRENCY

    non_null = [v for v in raw_items if v is not None]
    if error_strategy is StreamErrorHandlingStrategy.PARTITION:
        expected_results, expected_errors = _partition_errors(non_null)
    elif error_strategy is StreamErrorHandlingStrategy.DROP:
        expected_results, _ = _partition_errors(non_null)
        expected_errors = []
    else:
        expected_results, expected_errors = non_null, []

    assert isinstance(finalized.result, CollectionObject)
    _clear_blob_cache()
    assert await materialize_collection_values(finalized.result) == expected_results
    assert finalized.errors == expected_errors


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
    inputs = store.seed_external(
        "test-bucket", "ws-1/wf-1/race", [{"idx": i} for i in range(20)]
    )

    item_10_failed = asyncio.Event()
    orig_download = blob.download_file

    async def _download_mixed(key: str, bucket: str) -> bytes:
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
        return await orig_download(key=key, bucket=bucket)

    monkeypatch.setattr(blob, "download_file", _download_mixed)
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
