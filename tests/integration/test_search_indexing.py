"""Real PostgreSQL/Redis and controlled HTTP embedding lifecycle coverage."""

import asyncio
import json
import os
import threading
from collections.abc import Iterator
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import event
from temporalio import activity
from temporalio.client import (
    Client,
    ScheduleActionExecutionStartWorkflow,
    ScheduleActionStartWorkflow,
    ScheduleOverlapPolicy,
    WorkflowExecutionStatus,
    WorkflowHandle,
)
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from tests.database import TEST_DB_CONFIG
from tests.integration import test_table_search_lifecycle as lifecycle
from tests.integration.test_table_search_lifecycle import documents, enable
from tracecat import config
from tracecat.background.sandbox import new_sandbox_runner
from tracecat.db.engine import reset_async_engine
from tracecat.db.models import SearchChunk, SearchDocument, Table
from tracecat.redis import client as redis_client_module
from tracecat.redis.client import RedisClient
from tracecat.search.capacity import search_capacity
from tracecat.search.chunking_types import ChunkCheckpoint
from tracecat.search.embeddings.catalog import token_counter
from tracecat.search.embeddings.client import EmbeddingClient
from tracecat.search.embeddings.types import (
    EmbeddingError,
    EmbeddingErrorCode,
    ModelSpec,
    PinnedConfiguration,
    ResolvedCredential,
)
from tracecat.search.indexing import index_collection
from tracecat.search.indexing_schedule import SCHEDULE_ID, ensure_search_schedule
from tracecat.search.indexing_types import (
    CollectionWork,
    IndexingOutcome,
    IndexingProgress,
)
from tracecat.search.indexing_workflow import (
    SearchIndexDispatcher,
    discover_search_collections,
)
from tracecat.search.types import (
    EmbeddingRequest,
    SearchScope,
    SearchState,
)
from tracecat.tables.schemas import TableRowInsert
from tracecat.tables.search.source import TableSearchSource
from tracecat.tables.service import TablesService

pytestmark = pytest.mark.anyio
tables = lifecycle.tables
table = lifecycle.table
workflow_bucket = lifecycle.workflow_bucket


@pytest.fixture(autouse=True)
def scoped_database(monkeypatch: pytest.MonkeyPatch, env_sandbox):
    monkeypatch.setattr(config, "TRACECAT__DB_URI", TEST_DB_CONFIG.test_url_sync)
    reset_async_engine()
    yield
    reset_async_engine()


@pytest.fixture(autouse=True)
async def close_redis_after_test(monkeypatch: pytest.MonkeyPatch, redis_server):
    # The client module read REDIS_URL at import, before conftest pointed it at
    # this worker's database. Without this, capacity leases are shared with the
    # other test workers and the dockerized stack.
    monkeypatch.setattr(redis_client_module, "REDIS_URL", os.environ["REDIS_URL"])
    monkeypatch.setattr(redis_client_module, "REDIS_URL__ARN", None)
    await RedisClient().close()
    yield
    await RedisClient().close()


@pytest.fixture
def embedding_server() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            payload = json.dumps(
                {
                    "model": body["model"],
                    "data": [
                        {"index": i, "embedding": [1.0, 0.5, 0.25]}
                        for i, _ in enumerate(body["input"])
                    ],
                    "usage": {"prompt_tokens": 7, "total_tokens": 7},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/embeddings"
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
async def indexing(tables: TablesService, table: Table, embedding_server: str):
    collection = await enable(tables, table, provider=True)
    spec = ModelSpec(
        model="text-embedding-3-small",
        dimensions=3,
        endpoint=embedding_server,
        input_token_limit=40,
        batch_size_limit=4,
        batch_token_limit=100,
    )
    pinned = PinnedConfiguration(1, spec, uuid4(), "default")
    work = CollectionWork(
        organization_id=tables.organization_id,
        workspace_id=tables.workspace_id,
        collection_id=collection.id,
    )
    async with httpx.AsyncClient() as http:
        client = EmbeddingClient(http)

        async def embed(request: EmbeddingRequest):
            return await client.embed(
                pinned, ResolvedCredential({"OPENAI_API_KEY": "synthetic"}), request
            )

        yield work, pinned, embed


async def test_long_document_resumes_and_never_publishes_partial(
    tables: TablesService, table: Table, indexing
):
    work, pinned, embed = indexing
    row = await tables.insert_row(
        table, TableRowInsert(data={"body": "synthetic paragraph α😀. " * 300})
    )
    saw_partial = False
    ordinals: set[int] = set()

    async def tracked(request):
        new = {item.ordinal for item in request.items}
        assert not ordinals.intersection(new)
        ordinals.update(new)
        return await embed(request)

    for _ in range(100):
        progress = await index_collection(work, pinned, tracked)
        await tables.session.rollback()
        doc = await tables.session.scalar(
            sa.select(SearchDocument).where(SearchDocument.source_row_id == row["id"])
        )
        assert doc is not None
        if progress.outcome == "published":
            assert doc.indexed_revision == doc.desired_revision
            assert doc.enumeration_complete
            assert doc.expected_chunks == len(ordinals)
            break
        assert progress.outcome == "progress"
        assert doc.indexed_revision is None
        checkpoint = ChunkCheckpoint.model_validate_json(
            json.dumps(doc.enumeration_cursor)
        )
        assert doc.enumeration_cursor is not None
        assert "chunker" not in doc.enumeration_cursor
        assert checkpoint.identity.document_id == doc.id
        saw_partial = True
    else:
        pytest.fail("bounded retries did not finish")
    assert saw_partial and len(ordinals) > 32


async def test_edit_during_embedding_rejects_old_vectors(
    tables: TablesService, table: Table, indexing
):
    work, pinned, embed = indexing
    row = await tables.insert_row(table, TableRowInsert(data={"body": "old text"}))

    async def edit(request):
        result = await embed(request)
        await tables.update_row(table, row["id"], {"body": "replacement"})
        return result

    assert (await index_collection(work, pinned, edit)).outcome == "STALE_CLAIM"
    doc = (
        await documents(
            tables.session, await tables.search.collection(work.collection_id)
        )
    )[0]
    assert doc.indexed_revision is None and doc.desired_revision == 3
    await tables.session.commit()
    assert (await index_collection(work, pinned, embed)).outcome == "published"


async def test_failure_retries_retain_successful_chunks(
    tables: TablesService, table: Table, indexing
):
    work, pinned, embed = indexing
    await tables.insert_row(
        table, TableRowInsert(data={"body": "synthetic long text. " * 100})
    )
    assert (await index_collection(work, pinned, embed)).embedded > 0

    async def rate_limit(request):
        raise EmbeddingError(EmbeddingErrorCode.RATE_LIMITED, retry_after=1)

    assert (await index_collection(work, pinned, rate_limit)).outcome == "RATE_LIMITED"
    await tables.session.rollback()
    doc = await tables.session.scalar(
        sa.select(SearchDocument).where(
            SearchDocument.collection_id == work.collection_id
        )
    )
    assert doc is not None and doc.state == "failed" and doc.next_attempt_at is not None
    count = await tables.session.scalar(
        sa.select(sa.func.count())
        .select_from(SearchChunk)
        .where(SearchChunk.document_id == doc.id, SearchChunk.state == "embedded")
    )
    assert count and doc.indexed_revision is None
    # Permanent failure stops automatic retries; explicit retry remains possible.
    doc.next_attempt_at = datetime.now(UTC)
    await tables.session.commit()

    async def bad_credentials(request):
        raise EmbeddingError(EmbeddingErrorCode.CREDENTIAL_INVALID)

    await index_collection(work, pinned, bad_credentials)
    await tables.session.rollback()
    await tables.session.refresh(doc)
    assert doc.state == "failed" and doc.next_attempt_at is None
    assert doc.error_code == "CREDENTIAL_INVALID"


async def test_no_provider_and_pause_preserve_work(
    tables: TablesService, table: Table, indexing
):
    work, pinned, embed = indexing
    await tables.insert_row(table, TableRowInsert(data={"body": "pending"}))

    async def forbidden(request):
        pytest.fail("provider must not be called")

    assert (await index_collection(work, None, forbidden)).outcome == "unavailable"
    await tables.search.set_state(SearchState.PAUSED)
    await tables.session.commit()
    assert (await index_collection(work, pinned, forbidden)).outcome == "paused"
    await tables.search.set_state(SearchState.ACTIVE)
    await tables.session.commit()
    assert (await index_collection(work, pinned, embed)).outcome == "published"


async def test_only_turns_that_reconcile_wait_for_row_writers(
    tables: TablesService, table: Table, indexing
):
    """A turn takes the workspace lock exclusively only to rebind its collection.

    An unlocked pre-check decides. Other turns share the lock with writers to
    other tables. Same-table serialization is covered by
    test_indexer_steps_wait_only_for_writers_to_the_same_table.
    """
    work, pinned, embed = indexing
    await tables.insert_row(table, TableRowInsert(data={"body": "first"}))
    assert (await index_collection(work, pinned, embed)).outcome == "published"

    async with TableSearchSource.with_session(scope=work.scope) as writer:
        # Stands in for an open row write to another table: the workspace
        # lock shared, but not this collection's row.
        await writer.lock_scope(shared=True)
        await asyncio.wait_for(index_collection(work, pinned, embed), 5)

    await tables.search.save_configuration(
        provider="synthetic",
        model="synthetic",
        endpoint=None,
        credential_id=pinned.credential_id,
        credential_environment="default",
        dimensions=3,
        input_token_limit=1024,
    )
    await tables.session.commit()
    rebound = replace(pinned, version=pinned.version + 1)
    async with TableSearchSource.with_session(scope=work.scope) as writer:
        await writer.lock_scope(shared=True)
        turn = asyncio.create_task(index_collection(work, rebound, embed))
        done, _ = await asyncio.wait({turn}, timeout=0.5)
        assert not done
    await asyncio.wait_for(turn, 5)
    collection = await tables.search.collection(work.collection_id, shared=True)
    state = await tables.search._state()
    assert collection.config_version == rebound.version
    assert state.current_version == rebound.version
    assert not state.reconciliation_required
    await tables.session.commit()


async def test_distributed_capacity_reserves_foreground(tables: TablesService):
    async with AsyncExitStack() as stack:
        assert await stack.enter_async_context(
            search_capacity(tables.search.scope, background=True)
        )
        assert not await stack.enter_async_context(
            search_capacity(tables.search.scope, background=True)
        )
        assert await stack.enter_async_context(search_capacity(tables.search.scope))
        assert not await stack.enter_async_context(search_capacity(tables.search.scope))
    async with search_capacity(tables.search.scope, background=True) as acquired:
        assert acquired


async def test_temporal_dispatch_discovers_committed_row_and_schedule(
    tables: TablesService, table: Table, indexing
):
    work, pinned, embed = indexing
    await tables.insert_row(
        table, TableRowInsert(data={"body": "committed before dispatch"})
    )

    @activity.defn(name="index_search_collection")
    async def controlled_activity(item: CollectionWork) -> IndexingProgress:
        if item.collection_id != work.collection_id:
            return IndexingProgress(outcome=IndexingOutcome.IDLE)
        return await index_collection(item, pinned, embed)

    async with await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter
    ) as environment:
        queue = "synthetic-search-" + uuid4().hex
        async with Worker(
            environment.client,
            task_queue=queue,
            workflows=[SearchIndexDispatcher],
            activities=[discover_search_collections, controlled_activity],
            # The background worker's runner, so this also proves the
            # dispatcher runs under the sandbox that now hosts it.
            workflow_runner=new_sandbox_runner(),
        ):
            await ensure_search_schedule(environment.client, queue)
            handle = environment.client.get_schedule_handle(SCHEDULE_ID)
            await handle.pause()
            await ensure_search_schedule(environment.client, queue)
            assert (await handle.describe()).schedule.state.paused
            await environment.client.execute_workflow(
                SearchIndexDispatcher.run, None, id=uuid4().hex, task_queue=queue
            )
            await handle.delete()
    await tables.session.rollback()
    doc = await tables.session.scalar(
        sa.select(SearchDocument).where(
            SearchDocument.collection_id == work.collection_id
        )
    )
    assert (
        doc is not None
        and doc.state == "ready"
        and doc.indexed_revision == doc.desired_revision
    )


async def _running_dispatch(
    client: Client, previous: WorkflowHandle | None = None
) -> WorkflowHandle:
    handle = client.get_schedule_handle(SCHEDULE_ID)
    # The schedule may not have noticed a terminated run yet; don't skip.
    await handle.trigger(overlap=ScheduleOverlapPolicy.ALLOW_ALL)
    async with asyncio.timeout(30):
        while True:
            for action in (await handle.describe()).info.running_actions:
                # Scheduled workflow IDs end in the start time to the second, so
                # a run started in the same second as `previous` shares its ID.
                # Only the run ID tells the two apart.
                if isinstance(action, ScheduleActionExecutionStartWorkflow) and (
                    previous is None or action.first_execution_run_id != previous.run_id
                ):
                    return client.get_workflow_handle(
                        action.workflow_id, run_id=action.first_execution_run_id
                    )
            await asyncio.sleep(0.1)


async def test_schedule_move_terminates_dispatch_stranded_on_previous_queue():
    async with await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter
    ) as environment:
        client = environment.client
        # No worker polls either queue, so triggered runs stay open, like a run
        # left on the DSL queue after its workers stop hosting the dispatcher.
        previous = "synthetic-previous-" + uuid4().hex
        current = "synthetic-current-" + uuid4().hex
        handle = client.get_schedule_handle(SCHEDULE_ID)
        await ensure_search_schedule(client, previous)
        try:
            stranded = await _running_dispatch(client)
            await ensure_search_schedule(client, current)
            stranded_run = await stranded.describe()
            assert stranded_run.status == WorkflowExecutionStatus.TERMINATED
            action = (await handle.describe()).schedule.action
            assert isinstance(action, ScheduleActionStartWorkflow)
            assert action.task_queue == current

            # A run already on the target queue is left alone.
            active = await _running_dispatch(client, stranded)
            await ensure_search_schedule(client, current)
            active_run = await active.describe()
            assert active_run.status == WorkflowExecutionStatus.RUNNING
        finally:
            await handle.delete()


async def test_large_document_yields_to_short_row(
    tables: TablesService, table: Table, indexing
):
    work, pinned, embed = indexing
    await tables.insert_row(
        table, TableRowInsert(data={"body": "long synthetic paragraph. " * 400})
    )
    short = await tables.insert_row(table, TableRowInsert(data={"body": "short"}))
    outcomes = [(await index_collection(work, pinned, embed)).outcome for _ in range(2)]
    assert set(outcomes) == {"progress", "published"}
    await tables.session.rollback()
    doc = await tables.session.scalar(
        sa.select(SearchDocument).where(SearchDocument.source_row_id == short["id"])
    )
    assert doc is not None and doc.state == "ready"


async def test_global_capacity_spans_workspaces(tables: TablesService):
    scopes = [SearchScope(tables.organization_id, uuid4()) for _ in range(9)]
    async with AsyncExitStack() as stack:
        for scope in scopes[:6]:
            assert await stack.enter_async_context(
                search_capacity(scope, background=True)
            )
        assert not await stack.enter_async_context(
            search_capacity(scopes[6], background=True)
        )
        for scope in scopes[6:8]:
            assert await stack.enter_async_context(search_capacity(scope))
        assert not await stack.enter_async_context(search_capacity(scopes[8]))


@pytest.mark.parametrize("nested_checkpoint", [False, True])
async def test_crash_after_preparation_resumes_saved_checkpoint(
    tables: TablesService, table: Table, indexing, nested_checkpoint: bool
):
    work, pinned, embed = indexing
    await tables.insert_row(
        table, TableRowInsert(data={"body": "resumable synthetic text. " * 100})
    )

    async def crash(request):
        raise RuntimeError("synthetic process failure")

    with pytest.raises(RuntimeError):
        await index_collection(work, pinned, crash)
    await tables.session.rollback()
    doc = await tables.session.scalar(
        sa.select(SearchDocument).where(
            SearchDocument.collection_id == work.collection_id
        )
    )
    assert (
        doc is not None
        and doc.enumeration_cursor is not None
        and doc.indexed_revision is None
    )
    if nested_checkpoint:
        current = doc.enumeration_cursor
        doc.enumeration_cursor = {
            "column_index": current["column_index"],
            "character_offset": current["character_offset"],
            "next_ordinal": current["next_ordinal"],
            "chunker": current,
        }
    checkpoint = dict(doc.enumeration_cursor)  # ty: ignore[no-matching-overload]
    old_fence = doc.fence
    doc.lease_until = datetime.now(UTC)
    await tables.session.commit()
    result = await index_collection(work, pinned, embed)
    assert result.embedded > 0 and result.prepared == 0
    await tables.session.refresh(doc)
    assert doc.enumeration_cursor == checkpoint and doc.fence > old_fence


@pytest.mark.parametrize("corruption", ["invalid_native", "legacy_mismatch"])
async def test_corrupt_checkpoint_becomes_a_durable_failure(
    tables: TablesService, table: Table, indexing, corruption: str
):
    work, pinned, embed = indexing
    await tables.insert_row(
        table, TableRowInsert(data={"body": "synthetic checkpoint recovery. " * 1000})
    )
    assert (await index_collection(work, pinned, embed)).outcome == "progress"
    await tables.session.rollback()
    doc = await tables.session.scalar(
        sa.select(SearchDocument).where(
            SearchDocument.collection_id == work.collection_id
        )
    )
    assert doc is not None and doc.enumeration_cursor is not None
    current = dict(doc.enumeration_cursor)
    if corruption == "legacy_mismatch":
        doc.enumeration_cursor = {
            "column_index": current["column_index"],
            "character_offset": current["character_offset"],
            "next_ordinal": 9999,
            "chunker": current,
        }
    else:
        current["identity"] = "synthetic malformed identity"
        doc.enumeration_cursor = current
    await tables.session.commit()

    async def unexpected_embed(request):
        pytest.fail("A corrupt checkpoint must fail before provider calls")

    result = await index_collection(work, pinned, unexpected_embed)
    assert result.outcome == "MANIFEST_CONFLICT"
    await tables.session.refresh(doc)
    assert doc.state == "failed" and doc.error_code == "MANIFEST_CONFLICT"
    assert doc.lease_until is None and doc.next_attempt_at is None
    assert doc.indexed_revision is None
    fence = doc.fence
    await tables.session.rollback()
    assert (await index_collection(work, pinned, unexpected_embed)).outcome == "idle"
    await tables.session.refresh(doc)
    assert doc.fence == fence


async def test_fresh_inputs_do_not_reread_source_after_checkpoint(
    tables: TablesService, table: Table, indexing
):
    work, pinned, embed = indexing
    await tables.insert_row(
        table, TableRowInsert(data={"body": "synthetic short text"})
    )
    reads: list[str] = []

    def record_slice(conn, cursor, statement, parameters, context, executemany):
        if "substr(" in statement:
            reads.append(statement)

    event.listen(sa.engine.Engine, "before_cursor_execute", record_slice)
    try:
        result = await index_collection(work, pinned, embed)
    finally:
        event.remove(sa.engine.Engine, "before_cursor_execute", record_slice)
    assert result.outcome == "published" and result.prepared == 1
    # Preparation reads this one-window row once; embedding reuses that text.
    assert len(reads) == 1


@pytest.mark.parametrize("limit", ["inputs", "tokens"])
async def test_fresh_and_resumed_inputs_use_the_same_provider_budget(
    tables: TablesService, table: Table, indexing, limit: str
):
    work, pinned, _embed = indexing
    pinned = replace(
        pinned,
        spec=replace(
            pinned.spec,
            batch_size_limit=1 if limit == "inputs" else 32,
            batch_token_limit=100 if limit == "inputs" else 40,
        ),
    )
    await tables.insert_row(
        table, TableRowInsert(data={"body": "synthetic budget boundary. " * 100})
    )
    captured: list[EmbeddingRequest] = []

    async def crash_after_commit(request: EmbeddingRequest):
        captured.append(request)
        raise RuntimeError("synthetic process exit")

    with pytest.raises(RuntimeError):
        await index_collection(work, pinned, crash_after_commit)
    await tables.session.rollback()
    doc = await tables.session.scalar(
        sa.select(SearchDocument).where(
            SearchDocument.collection_id == work.collection_id
        )
    )
    assert doc is not None
    checkpoint = doc.enumeration_cursor
    manifests = await tables.session.scalar(
        sa.select(sa.func.count())
        .select_from(SearchChunk)
        .where(SearchChunk.document_id == doc.id)
    )
    assert manifests and manifests > len(captured[0].items)
    doc.lease_until = datetime.now(UTC)
    await tables.session.commit()
    with pytest.raises(RuntimeError):
        await index_collection(work, pinned, crash_after_commit)
    assert captured[0].items == captured[1].items
    assert 1 <= len(captured[0].items) <= pinned.spec.batch_size_limit
    counter = token_counter(pinned.spec)
    assert (
        sum(counter.count_tokens(c.text) for c in captured[0].items)
        <= pinned.spec.batch_token_limit
    )
    await tables.session.refresh(doc)
    assert doc.enumeration_cursor == checkpoint
