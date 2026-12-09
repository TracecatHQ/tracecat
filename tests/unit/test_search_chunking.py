"""Pure chunker tests: production code only receives bounded source slices."""

import hashlib
import math
from dataclasses import dataclass, replace
from uuid import UUID

import pytest
from pydantic import ValidationError

from tracecat.search.chunking import MAX_PREFIX_PROBES, TextChunker
from tracecat.search.chunking_types import (
    ChunkBatch,
    ChunkCheckpoint,
    ChunkingConfig,
    ChunkingIdentity,
    ChunkInputMismatch,
    InvalidCheckpoint,
    InvalidChunkingConfig,
    InvalidSourceSlice,
    PreparedChunk,
    SourceSlice,
    TextColumn,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


IDENTITY = ChunkingIdentity(
    organization_id=UUID(int=1),
    workspace_id=UUID(int=2),
    collection_id=UUID(int=3),
    document_id=UUID(int=4),
    generation=1,
    config_version=1,
    revision=1,
)
COLUMN = TextColumn(id=UUID(int=10), name="description")


class ByteCounter:
    """Deterministic test tokenizer; Unicode characters have different costs."""

    identity = "test-utf8-v1"

    def __init__(self) -> None:
        self.calls = 0
        self.max_characters = 0

    def count_tokens(self, text: str) -> int:
        self.calls += 1
        self.max_characters = max(self.max_characters, len(text))
        return len(text.encode("utf-8"))


@dataclass(frozen=True, slots=True)
class PatternSource:
    """Generate arbitrary-size test data without allocating the whole column."""

    pattern: str
    repetitions: int = 1

    @property
    def length(self) -> int:
        return len(self.pattern) * self.repetitions

    def slice(self, start: int, limit: int) -> str:
        size = min(limit, max(0, self.length - start))
        if not size:
            return ""
        offset = start % len(self.pattern)
        repeats = math.ceil((offset + size) / len(self.pattern))
        return (self.pattern * repeats)[offset : offset + size]


class PatternReader:
    def __init__(self, sources: dict[UUID, PatternSource | None]) -> None:
        self.sources = sources
        self.calls = 0
        self.max_limit = 0
        self.identity = IDENTITY

    async def read_slice(
        self, identity: ChunkingIdentity, column_id: UUID, start: int, limit: int
    ) -> SourceSlice:
        assert identity == self.identity, "The caller must check the source revision"
        self.calls += 1
        self.max_limit = max(self.max_limit, limit)
        source = self.sources[column_id]
        length = source.length if source is not None else 0
        if start > length:
            raise InvalidSourceSlice("Read starts beyond the source revision")
        text = source.slice(start, limit) if source is not None else ""
        return SourceSlice(text=text, end_of_column=start + len(text) == length)


def config(*, budget: int = 64, read_size: int = 128) -> ChunkingConfig:
    return ChunkingConfig(
        tokenizer=ByteCounter.identity,
        input_tokens=800,
        overlap_tokens=128,
        provider_input_tokens=budget,
        read_size=read_size,
    )


def chunker(
    settings: ChunkingConfig | None = None,
    *,
    columns: tuple[TextColumn, ...] = (COLUMN,),
    counter: ByteCounter | None = None,
    identity: ChunkingIdentity = IDENTITY,
) -> TextChunker:
    return TextChunker(
        identity=identity,
        columns=columns,
        config=settings if settings is not None else config(),
        tokenizer=counter if counter is not None else ByteCounter(),
    )


async def collect(
    splitter: TextChunker,
    reader: PatternReader,
    checkpoint: ChunkCheckpoint | None = None,
    *,
    max_chunks: int = 32,
    max_windows: int = 32,
) -> tuple[list[PreparedChunk], list[ChunkBatch]]:
    chunks: list[PreparedChunk] = []
    batches: list[ChunkBatch] = []
    for _ in range(20000):
        batch = await splitter.prepare_batch(
            reader, checkpoint, max_chunks=max_chunks, max_windows=max_windows
        )
        assert len(batch.chunks) <= max_chunks
        chunks.extend(batch.chunks)
        batches.append(batch)
        if batch.complete:
            assert batch.expected_chunk_count == batch.checkpoint.next_ordinal
            return chunks, batches
        assert batch.expected_chunk_count is None
        assert batch.checkpoint != checkpoint
        checkpoint = batch.checkpoint
    pytest.fail("Chunker did not finish within the test's bounded iteration guard")


def assert_coverage(chunks: list[PreparedChunk], reader: PatternReader) -> None:
    assert [chunk.metadata.ordinal for chunk in chunks] == list(range(len(chunks)))
    for column_id, source in reader.sources.items():
        covered = 0
        for chunk in chunks:
            metadata = chunk.metadata
            if metadata.column_id != column_id:
                continue
            assert source is not None
            assert metadata.start >= 0
            assert metadata.end > covered
            if metadata.start > covered:
                assert not source.slice(covered, metadata.start - covered).strip()
            assert metadata.end <= source.length
            expected = f"{metadata.column_name}:\n" + source.slice(
                metadata.start, metadata.end - metadata.start
            )
            assert chunk.text == expected
            assert hashlib.sha256(expected.encode()).hexdigest() == metadata.input_hash
            assert metadata.token_count == len(expected.encode())
            covered = metadata.end
        if source is not None:
            assert not source.slice(covered, source.length - covered).strip()


@pytest.mark.parametrize(
    "text",
    [
        "",
        " \t\r\n" * 200,
        "abc" * 500,
        "Paragraph one. More words.\n\nParagraph two!\r\n\r\n" * 30,
        "你好世界🙂 👨‍👩‍👧‍👦 e\u0301 العربية\n" * 100,
        "x" + " " * 800 + "y",
        " " * 800 + "y" + " " * 800,
        "\x00line\r\nnext\n" * 30,
    ],
    ids=[
        "empty",
        "blank",
        "unbroken",
        "paragraphs",
        "unicode",
        "blank-gap",
        "padding",
        "newlines",
    ],
)
async def test_source_coverage_hashes_and_unicode(text: str) -> None:
    reader = PatternReader({COLUMN.id: PatternSource(text)})
    splitter = chunker()
    chunks, batches = await collect(splitter, reader)
    assert_coverage(chunks, reader)
    assert all(chunk.metadata.token_count <= 64 for chunk in chunks)
    for chunk in chunks:
        assert await splitter.reconstruct_input(reader, chunk.metadata) == chunk.text
    assert batches[-1].expected_chunk_count == len(chunks)
    assert reader.max_limit <= 128


async def test_column_order_empty_values_and_no_cross_column_overlap() -> None:
    columns = tuple(
        TextColumn(id=UUID(int=20 + i), name=f"field_{i}") for i in range(5)
    )
    reader = PatternReader(
        {
            columns[0].id: None,
            columns[1].id: PatternSource("one two three ", 10),
            columns[2].id: PatternSource(""),
            columns[3].id: PatternSource(" \n", 200),
            columns[4].id: PatternSource("the last field", 10),
        }
    )
    chunks, _ = await collect(chunker(columns=columns[::-1]), reader)
    assert_coverage(chunks, reader)
    ids = [chunk.metadata.column_id for chunk in chunks]
    assert ids == sorted(ids)
    assert set(ids) == {columns[1].id, columns[4].id}
    for column in (columns[1], columns[4]):
        first = next(chunk for chunk in chunks if chunk.metadata.column_id == column.id)
        assert first.metadata.start == 0


async def test_overlap_is_reduced_when_next_character_is_more_expensive() -> None:
    settings = config(budget=18)
    reader = PatternReader({COLUMN.id: PatternSource("abcdefghijk🙂🙂abcdefghij", 10)})
    chunks, _ = await collect(chunker(settings), reader)
    assert_coverage(chunks, reader)
    assert all(chunk.metadata.token_count <= 18 for chunk in chunks)


class PairMergingCounter(ByteCounter):
    """A Unicode pair costs one token; its first character alone costs ten."""

    def count_tokens(self, text: str) -> int:
        super().count_tokens(text)
        return len(text.replace("你好", "x").replace("你", "x" * 10).encode())


async def test_later_prefix_fits_when_first_character_and_full_window_do_not() -> None:
    counter = PairMergingCounter()
    reader = PatternReader({COLUMN.id: PatternSource("你好", 5)})
    splitter = chunker(config(budget=14), counter=counter)
    chunks, _ = await collect(splitter, reader)
    assert [chunk.text for chunk in chunks] == ["description:\n你好"] * 5
    assert [chunk.metadata.end for chunk in chunks] == [2, 4, 6, 8, 10]
    for chunk in chunks:
        assert chunk.metadata.token_count == 14
        assert await splitter.reconstruct_input(reader, chunk.metadata) == chunk.text


async def test_invalid_window_checks_every_prefix_in_bounded_batches() -> None:
    class RecordingCounter(ByteCounter):
        def __init__(self) -> None:
            super().__init__()
            self.prefix_lengths: list[int] = []

        def count_tokens(self, text: str) -> int:
            label = "description:\n"
            if text.startswith(label) and len(text) > len(label):
                self.prefix_lengths.append(len(text) - len(label))
            return super().count_tokens(text)

    settings = config(budget=1, read_size=1024)
    counter = RecordingCounter()
    reader = PatternReader({COLUMN.id: PatternSource("x", 1024)})
    splitter = chunker(settings, counter=counter)
    first = await splitter.prepare_batch(reader)
    assert not first.complete and not first.chunks
    assert first.checkpoint.character_offset == first.checkpoint.next_ordinal == 0
    assert counter.calls <= 32 * (MAX_PREFIX_PROBES + 3)
    assert reader.calls == 32
    before_calls = counter.calls
    before_reads = reader.calls
    with pytest.raises(InvalidChunkingConfig, match="any prefix"):
        await splitter.prepare_batch(reader, first.checkpoint)
    assert counter.calls - before_calls <= 32 * (MAX_PREFIX_PROBES + 3)
    assert reader.calls - before_reads <= 32
    assert counter.max_characters <= settings.read_size + len(COLUMN.name) + 2
    assert sorted(counter.prefix_lengths) == list(range(1, 1025))


async def test_invalid_checkpoint_serialization_and_ranges() -> None:
    cursor = chunker().initial_checkpoint()
    for payload in [
        cursor.model_dump_json().replace('"version":"v1"', '"version":"v2"'),
        cursor.model_dump_json().replace(
            '"character_offset":0', '"character_offset":-1'
        ),
        cursor.model_dump_json().replace('"overlap_start":0', '"overlap_start":1'),
    ]:
        with pytest.raises(ValidationError):
            ChunkCheckpoint.model_validate_json(payload)
    for changes in [
        {"column_index": 2},
        {"character_offset": 65},
        {"column_index": 1, "character_offset": 1},
        {"next_prefix_length": 128},
        {"column_index": 1, "next_prefix_length": 2},
    ]:
        invalid = ChunkCheckpoint.model_validate(cursor.model_dump() | changes)
        with pytest.raises(InvalidCheckpoint):
            await chunker().prepare_batch(PatternReader({}), invalid)


@pytest.mark.parametrize("field", ["input_hash", "token_count", "end", "column_name"])
async def test_reconstruction_rejects_modified_metadata(field: str) -> None:
    reader = PatternReader({COLUMN.id: PatternSource("a passage")})
    splitter = chunker()
    batch = await splitter.prepare_batch(reader)
    metadata = batch.chunks[0].metadata
    changes = {
        "input_hash": "0" * 64,
        "token_count": 0,
        "end": 1,
        "column_name": "changed",
    }
    with pytest.raises(ChunkInputMismatch):
        await splitter.reconstruct_input(
            reader, replace(metadata, **{field: changes[field]})
        )


@pytest.mark.parametrize(
    "source",
    [
        SourceSlice("short", False),
        SourceSlice("x" * 129, False),
        SourceSlice("\ud800", True),
    ],
)
async def test_bad_reader_contract_is_rejected(source: SourceSlice) -> None:
    class BrokenReader:
        async def read_slice(
            self, identity: ChunkingIdentity, column_id: UUID, start: int, limit: int
        ) -> SourceSlice:
            return source

    with pytest.raises(InvalidSourceSlice):
        await chunker().prepare_batch(BrokenReader())


async def test_source_reader_failure_does_not_advance_saved_checkpoint() -> None:
    reader = PatternReader({COLUMN.id: PatternSource("x", 1000)})
    splitter = chunker()
    first = await splitter.prepare_batch(reader, max_chunks=1)
    saved = first.checkpoint.model_dump_json()
    reader.identity = IDENTITY.model_copy(update={"revision": 2})
    with pytest.raises(AssertionError, match="source revision"):
        await splitter.prepare_batch(reader, first.checkpoint)
    assert first.checkpoint.model_dump_json() == saved
    reader.identity = IDENTITY
    resumed, _ = await collect(splitter, reader, first.checkpoint)
    expected, _ = await collect(splitter, reader)
    assert list(first.chunks) + resumed == expected


async def test_interruption_mid_batch_replays_without_losing_prepared_chunks() -> None:
    class InterruptedReader(PatternReader):
        fail_on_call: int | None = 3

        async def read_slice(
            self, identity: ChunkingIdentity, column_id: UUID, start: int, limit: int
        ) -> SourceSlice:
            if self.calls + 1 == self.fail_on_call:
                raise OSError("Synthetic interrupted read")
            return await super().read_slice(identity, column_id, start, limit)

    source = PatternSource("a long source with repeated passages. ", 100)
    reader = InterruptedReader({COLUMN.id: source})
    splitter = chunker()
    saved = splitter.initial_checkpoint()
    with pytest.raises(OSError, match="Synthetic interrupted read"):
        await splitter.prepare_batch(reader, saved)
    assert saved == splitter.initial_checkpoint()
    reader.fail_on_call = None
    replay = await splitter.prepare_batch(reader, saved)
    expected = await chunker().prepare_batch(PatternReader({COLUMN.id: source}), saved)
    assert replay == expected


async def test_invalid_configuration_and_batch_limits() -> None:
    for columns in [(COLUMN, COLUMN), (replace(COLUMN, name="x" * 257),)]:
        with pytest.raises(InvalidChunkingConfig):
            chunker(columns=columns)
    with pytest.raises(InvalidChunkingConfig):
        chunker(config().model_copy(update={"tokenizer": "different-tokenizer"}))
    for value in (0, 33):
        with pytest.raises(InvalidChunkingConfig):
            await chunker().prepare_batch(PatternReader({}), max_chunks=value)
        with pytest.raises(InvalidChunkingConfig):
            await chunker().prepare_batch(PatternReader({}), max_windows=value)
