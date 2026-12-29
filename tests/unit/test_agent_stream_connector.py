from __future__ import annotations

import time
import uuid
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, call

import orjson
import pytest

from tracecat.agent.common.stream_types import StreamEventType, UnifiedStreamEvent
from tracecat.agent.stream import connector as stream_connector
from tracecat.agent.stream.connector import AgentStream
from tracecat.agent.stream.events import (
    StreamDelta,
    StreamEnd,
    StreamError,
    StreamKeepAlive,
    StreamSessionEvent,
)
from tracecat.chat import tokens
from tracecat.config import REDIS_CHAT_TTL_SECONDS
from tracecat.redis.client import RedisClient


@pytest.mark.anyio
async def test_approval_continuation_marker_tracks_open_stream() -> None:
    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    previous_stream_id = uuid.uuid4()
    marker = {
        tokens.DATA_KEY: orjson.dumps(
            {
                "kind": "approval-continuation-start",
                "submission_key": "approval-key",
                "previous_stream_id": str(previous_stream_id),
            }
        )
    }
    client = SimpleNamespace(
        xadd=AsyncMock(return_value="1-0"),
        xrange=AsyncMock(return_value=[("1-0", marker)]),
        xrevrange=AsyncMock(return_value=[("1-0", marker)]),
    )
    stream = AgentStream(
        client=cast(RedisClient, client),
        workspace_id=workspace_id,
        session_id=session_id,
    )

    await stream.mark_approval_continuation(
        submission_key="approval-key",
        previous_stream_id=previous_stream_id,
    )

    assert await stream.is_open_approval_continuation() is True
    parsed_marker = await stream.approval_continuation_marker()
    assert parsed_marker is not None
    assert parsed_marker.previous_stream_id == previous_stream_id
    assert parsed_marker.submission_key == "approval-key"
    client.xadd.assert_awaited_once()
    written_marker = orjson.loads(client.xadd.await_args.args[1][tokens.DATA_KEY])
    assert written_marker == {
        "kind": "approval-continuation-start",
        "submission_key": "approval-key",
        "previous_stream_id": str(previous_stream_id),
    }

    client.xrevrange = AsyncMock(
        return_value=[("2-0", {tokens.DATA_KEY: b'{"[TURN_END]":1}'})]
    )
    assert await stream.is_open_approval_continuation() is False

    # A marker alone, long after it was appended: the submission never landed.
    client.xrevrange = AsyncMock(return_value=[("1-0", marker)])
    assert await stream.is_open_approval_continuation(unanswered_after=30) is False
    now_ms = int(time.time() * 1000)
    client.xrevrange = AsyncMock(return_value=[(f"{now_ms}-0", marker)])
    assert await stream.is_open_approval_continuation(unanswered_after=30) is True
    client.xrevrange = AsyncMock(
        return_value=[("2-0", {tokens.DATA_KEY: b'{"type":"text"}'}), ("1-0", marker)]
    )
    assert await stream.is_open_approval_continuation(unanswered_after=30) is True


@pytest.mark.anyio
async def test_stream_events_consumes_approval_continuation_marker() -> None:
    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    client = SimpleNamespace(
        xread=AsyncMock(
            return_value=[
                (
                    f"agent-stream:{workspace_id}:{session_id}",
                    [
                        (
                            "1-0",
                            {
                                tokens.DATA_KEY: b'{"kind":"approval-continuation-start"}'
                            },
                        )
                    ],
                )
            ]
        )
    )
    stream = AgentStream(
        client=cast(RedisClient, client),
        workspace_id=workspace_id,
        session_id=session_id,
    )

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]

    assert len(events) == 1
    assert isinstance(events[0], StreamKeepAlive)


@pytest.mark.anyio
async def test_stream_events_yields_artifact_unified_event() -> None:
    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    raw_client = SimpleNamespace(expire=AsyncMock(return_value=None))
    client = SimpleNamespace(
        xread=AsyncMock(
            return_value=[
                (
                    f"agent-stream:{workspace_id}:{session_id}",
                    [
                        (
                            "1717426372768-0",
                            {
                                tokens.DATA_KEY: (
                                    b'{"type":"artifact","artifact_data":{"op":"upsert",'
                                    b'"artifact":{"type":"generic","id":"g1",'
                                    b'"title":"Result"}}}'
                                ),
                            },
                        )
                    ],
                )
            ]
        ),
        delete=AsyncMock(return_value=1),
        _get_client=AsyncMock(return_value=raw_client),
    )
    stream = AgentStream(
        client=cast(RedisClient, client),
        workspace_id=workspace_id,
        session_id=session_id,
    )

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]

    assert len(events) == 1
    assert isinstance(events[0], StreamDelta)
    event = events[0].event
    assert isinstance(event, UnifiedStreamEvent)
    assert event.type is StreamEventType.ARTIFACT
    assert event.artifact_data is not None
    assert event.artifact_data.op == "upsert"
    assert event.artifact_data.artifact == {
        "type": "generic",
        "id": "g1",
        "title": "Result",
    }


@pytest.mark.anyio
async def test_stream_events_expires_buffer_after_terminal_marker() -> None:
    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    raw_client = SimpleNamespace(expire=AsyncMock(return_value=None))
    client = SimpleNamespace(
        xread=AsyncMock(
            return_value=[
                (
                    f"agent-stream:{workspace_id}:{session_id}",
                    [
                        (
                            "1717426372769-0",
                            {
                                tokens.DATA_KEY: b'{"[TURN_END]":1}',
                            },
                        )
                    ],
                )
            ]
        ),
        delete=AsyncMock(return_value=1),
        _get_client=AsyncMock(return_value=raw_client),
    )
    stream = AgentStream(
        client=cast(RedisClient, client),
        workspace_id=workspace_id,
        session_id=session_id,
    )

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]
    event = events[0]

    assert isinstance(event, StreamEnd)

    # Readers never write last_stream_id; terminal only shortens the buffer TTL.
    raw_client.expire.assert_awaited_once_with(
        name=stream._stream_key,
        time=stream.COMPLETED_STREAM_TTL_SECONDS,
        lt=True,
    )


@pytest.mark.anyio
async def test_stream_events_yields_nonterminal_idle_boundary_without_expiring() -> (
    None
):
    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    raw_client = SimpleNamespace(expire=AsyncMock(return_value=None))
    client = SimpleNamespace(
        xread=AsyncMock(
            return_value=[
                (
                    f"agent-stream:{workspace_id}:{session_id}",
                    [
                        (
                            "1717426372769-0",
                            {
                                tokens.DATA_KEY: (
                                    b'{"[TURN_END]":1,'
                                    b'"terminal":false,'
                                    b'"reason":"approval_pending"}'
                                ),
                            },
                        )
                    ],
                )
            ]
        ),
        xrange=AsyncMock(return_value=[]),
        delete=AsyncMock(return_value=1),
        _get_client=AsyncMock(return_value=raw_client),
    )
    stream = AgentStream(
        client=cast(RedisClient, client),
        workspace_id=workspace_id,
        session_id=session_id,
    )

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]

    assert len(events) == 1
    assert isinstance(events[0], StreamEnd)
    raw_client.expire.assert_not_awaited()


@pytest.mark.anyio
async def test_stream_events_skips_stale_nonterminal_idle_boundary() -> None:
    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    raw_client = SimpleNamespace(expire=AsyncMock(return_value=None))
    client = SimpleNamespace(
        xread=AsyncMock(
            return_value=[
                (
                    f"agent-stream:{workspace_id}:{session_id}",
                    [
                        (
                            "1717426372769-0",
                            {
                                tokens.DATA_KEY: (
                                    b'{"[TURN_END]":1,'
                                    b'"terminal":false,'
                                    b'"reason":"approval_pending"}'
                                ),
                            },
                        ),
                        (
                            "1717426372770-0",
                            {
                                tokens.DATA_KEY: b'{"type":"text_delta","text":"next"}',
                            },
                        ),
                    ],
                )
            ]
        ),
        xrange=AsyncMock(return_value=[("1717426372770-0", {})]),
        delete=AsyncMock(return_value=1),
        _get_client=AsyncMock(return_value=raw_client),
    )
    stream = AgentStream(
        client=cast(RedisClient, client),
        workspace_id=workspace_id,
        session_id=session_id,
    )

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]

    assert len(events) == 1
    assert isinstance(events[0], StreamDelta)
    client.xrange.assert_awaited_once_with(
        stream._stream_key,
        min_id="(1717426372769-0",
        count=1,
    )
    raw_client.expire.assert_not_awaited()


@pytest.mark.anyio
async def test_stream_events_does_not_expire_when_not_completed() -> None:
    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    raw_client = SimpleNamespace(expire=AsyncMock(return_value=None))
    client = SimpleNamespace(
        xread=AsyncMock(
            return_value=[
                (
                    f"agent-stream:{workspace_id}:{session_id}",
                    [
                        (
                            "1717426372768-0",
                            {
                                tokens.DATA_KEY: b'{"type":"text_delta","text":"hello"}',
                            },
                        )
                    ],
                )
            ]
        ),
        delete=AsyncMock(return_value=1),
        _get_client=AsyncMock(return_value=raw_client),
    )
    stream = AgentStream(
        client=cast(RedisClient, client),
        workspace_id=workspace_id,
        session_id=session_id,
    )

    stop_condition = AsyncMock(side_effect=[False, True])

    events = [
        event async for event in stream._stream_events(stop_condition, last_id="0-0")
    ]

    assert len(events) == 1
    assert isinstance(events[0], StreamDelta)
    raw_client.expire.assert_not_awaited()


def _stream_with_entries(
    entries: list[tuple[str, dict[str, object]]],
) -> AgentStream:
    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    client = SimpleNamespace(
        xread=AsyncMock(
            return_value=[
                (
                    f"agent-stream:{workspace_id}:{session_id}",
                    [
                        (msg_id, {tokens.DATA_KEY: orjson.dumps(payload)})
                        for msg_id, payload in entries
                    ],
                )
            ]
        ),
    )
    return AgentStream(
        client=cast(RedisClient, client),
        workspace_id=workspace_id,
        session_id=session_id,
    )


@pytest.mark.anyio
async def test_stream_events_yields_session_event_separately_from_root() -> None:
    child_session_id = uuid.uuid4()
    stream = _stream_with_entries(
        [
            ("1-0", {"type": "text_delta", "part_id": 0, "text": "root"}),
            (
                "2-0",
                {
                    "kind": "session-event",
                    "session_id": str(child_session_id),
                    "event_id": "child-event-1",
                    "event": {"type": "text_delta", "part_id": 0, "text": "child"},
                },
            ),
        ]
    )

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]

    assert len(events) == 2
    root, child = events
    assert isinstance(root, StreamDelta)
    assert root.event.text == "root"
    assert isinstance(child, StreamSessionEvent)
    assert child.id == "2-0"
    assert child.session_id == child_session_id
    assert child.event_id == "child-event-1"
    assert child.event.type is StreamEventType.TEXT_DELTA
    assert child.event.text == "child"


@pytest.mark.anyio
async def test_stream_events_skips_malformed_session_events_and_unknown_kinds() -> None:
    stream = _stream_with_entries(
        [
            ("1-0", {"kind": "some-future-kind", "value": 1}),
            (
                "2-0",
                {
                    "kind": "session-event",
                    "session_id": "not-a-uuid",
                    "event_id": "e1",
                    "event": {"type": "text_delta"},
                },
            ),
            (
                "3-0",
                {
                    "kind": "session-event",
                    "session_id": str(uuid.uuid4()),
                    "event_id": "e2",
                    "event": {"type": "not_a_real_type"},
                },
            ),
            (
                "4-0",
                {
                    "kind": "session-event",
                    "session_id": str(uuid.uuid4()),
                    "event": {"type": "text_delta"},
                },
            ),
            ("5-0", {"type": "text_delta", "part_id": 0, "text": "after"}),
        ]
    )

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]

    # Only the valid root delta survives; nothing surfaces as a stream error.
    assert len(events) == 1
    assert isinstance(events[0], StreamDelta)
    assert events[0].event.text == "after"


@pytest.mark.anyio
async def test_stream_events_skips_cache_usage_metadata_without_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warning = MagicMock()
    monkeypatch.setattr(stream_connector.logger, "warning", warning)

    workspace_id = uuid.uuid4()
    session_id = uuid.uuid4()
    stream_name = f"agent-stream:{workspace_id}:{session_id}"
    cache_payload = {
        "kind": "pi-cache-usage",
        "event": {
            "type": "cache_usage",
            "call_index": 1,
            "continuation": False,
            "usage": {
                "input": 100,
                "output": 25,
                "cacheRead": 500,
                "cacheWrite": 0,
            },
        },
    }
    xread = AsyncMock(
        side_effect=[
            [(stream_name, [("1-0", {tokens.DATA_KEY: orjson.dumps(cache_payload)})])],
            [
                (
                    stream_name,
                    [
                        (
                            "2-0",
                            {
                                tokens.DATA_KEY: orjson.dumps(
                                    {
                                        "type": "text_delta",
                                        "part_id": 0,
                                        "text": "hello",
                                    }
                                )
                            },
                        )
                    ],
                )
            ],
        ]
    )
    stream = AgentStream(
        client=cast(RedisClient, SimpleNamespace(xread=xread)),
        workspace_id=workspace_id,
        session_id=session_id,
    )

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, False, True]), last_id="0-0"
        )
    ]

    assert len(events) == 1
    assert isinstance(events[0], StreamDelta)
    assert events[0].id == "2-0"
    assert events[0].event.text == "hello"
    # Cursor still advances past the skipped metadata record.
    assert xread.await_args_list[1].kwargs["streams"] == {stream._stream_key: "1-0"}
    warning.assert_not_called()


@pytest.mark.anyio
async def test_stream_events_warns_on_unknown_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warning = MagicMock()
    monkeypatch.setattr(stream_connector.logger, "warning", warning)

    stream = _stream_with_entries(
        [
            ("1-0", {"kind": "some-unknown-kind", "value": 1}),
            ("2-0", {"unexpected": True}),
        ]
    )

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]

    assert events == []
    assert warning.call_args_list == [
        call(
            "Invalid stream message",
            error="Unexpected payload",
            message_id="1-0",
        ),
        call(
            "Invalid stream message",
            error="Unexpected payload",
            message_id="2-0",
        ),
    ]


@pytest.mark.anyio
async def test_stream_events_yields_error_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warning = MagicMock()
    monkeypatch.setattr(stream_connector.logger, "warning", warning)

    stream = _stream_with_entries([("1-0", {"kind": "error", "error": "boom"})])

    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]

    assert events == [StreamError(error="boom")]
    warning.assert_called_once_with(
        "Stream error received",
        error="boom",
        message_id="1-0",
    )


@pytest.mark.anyio
async def test_simple_sse_passes_session_event_envelope_through() -> None:
    child_session_id = uuid.uuid4()
    stream = _stream_with_entries(
        [
            (
                "1-0",
                {
                    "kind": "session-event",
                    "session_id": str(child_session_id),
                    "event_id": "child-event-1",
                    "event": {"type": "text_delta", "part_id": 0, "text": "child"},
                },
            ),
        ]
    )

    frames = [
        frame
        async for frame in stream.simple_sse(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]

    session_frames = [f for f in frames if "event: session-event" in f]
    assert len(session_frames) == 1
    lines = session_frames[0].splitlines()
    assert lines[0] == "id: 1-0"
    payload = orjson.loads(lines[2].removeprefix("data: "))
    assert payload["session_id"] == str(child_session_id)
    assert payload["event_id"] == "child-event-1"
    assert payload["event"]["type"] == "text_delta"
    assert payload["event"]["text"] == "child"
    assert not any("event: delta" in f for f in frames)


def test_unified_stream_event_preliminary_wire_round_trip() -> None:
    preliminary = UnifiedStreamEvent.from_dict(
        {
            "type": "tool_result",
            "tool_call_id": "call_subagent",
            "tool_name": "subagent",
            "tool_output": {"session_id": str(uuid.uuid4()), "status": "running"},
            "preliminary": True,
        }
    )
    final = UnifiedStreamEvent.from_dict(
        {
            "type": "tool_result",
            "tool_call_id": "call_subagent",
            "tool_name": "subagent",
            "tool_output": {"session_id": str(uuid.uuid4())},
        }
    )

    assert preliminary.preliminary is True
    assert preliminary.to_dict()["preliminary"] is True
    # Default stays off and is omitted, keeping existing payloads unchanged.
    assert final.preliminary is False
    assert "preliminary" not in final.to_dict()


class _FakeRawRedis:
    """In-memory Redis subset implementing XADD/XREAD/XRANGE and EXPIRE [LT]."""

    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.ttls: dict[str, int | None] = {}
        self.expire_calls: list[tuple[str, int, bool]] = []
        self.expire_error: Exception | None = None
        self.lt_expire_error: Exception | None = None

    async def xadd(
        self,
        name: str,
        fields: dict[str, str],
        **_kwargs: object,
    ) -> str:
        key = str(name)
        entries = self.streams.setdefault(key, [])
        self.ttls.setdefault(key, None)
        entry_id = f"{len(entries) + 1}-0"
        entries.append((entry_id, fields))
        return entry_id

    async def expire(
        self,
        name: str,
        time: int,
        *,
        lt: bool = False,
    ) -> int:
        key = str(name)
        self.expire_calls.append((key, time, lt))
        if self.expire_error is not None:
            raise self.expire_error
        if lt and self.lt_expire_error is not None:
            raise self.lt_expire_error
        if key not in self.streams:
            return 0
        current = self.ttls[key]
        # Redis 7 EXPIRE ... LT treats a non-volatile key (None) as infinite TTL.
        if lt and current is not None and time >= current:
            return 0
        self.ttls[key] = time
        return 1

    async def xread(
        self,
        streams: dict[str, str],
        **_kwargs: object,
    ) -> list[tuple[str, list[tuple[str, dict[str, str]]]]]:
        results: list[tuple[str, list[tuple[str, dict[str, str]]]]] = []
        for raw_key, last_id in streams.items():
            key = str(raw_key)
            entries = self.streams.get(key, [])
            last_seq = 0 if last_id == "0-0" else int(last_id.split("-", 1)[0])
            matching = [
                (entry_id, fields)
                for entry_id, fields in entries
                if int(entry_id.split("-", 1)[0]) > last_seq
            ]
            if matching:
                results.append((key, matching))
        return results

    async def xrange(
        self,
        name: str,
        min: str = "-",
        max: str = "+",
        count: int | None = None,
    ) -> list[tuple[str, dict[str, str]]]:
        _ = max
        entries = self.streams.get(str(name), [])
        if min.startswith("("):
            min_seq = int(min[1:].split("-", 1)[0])
            entries = [
                (entry_id, fields)
                for entry_id, fields in entries
                if int(entry_id.split("-", 1)[0]) > min_seq
            ]
        return entries[:count] if count is not None else entries.copy()


def _stream_with_fake_redis() -> tuple[AgentStream, _FakeRawRedis]:
    raw = _FakeRawRedis()
    redis_client = object.__new__(RedisClient)
    redis_client._get_client = AsyncMock(return_value=raw)  # type: ignore[method-assign] -- test double avoids real Redis pool
    stream = AgentStream(
        client=redis_client,
        workspace_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        stream_id=uuid.uuid4(),
    )
    return stream, raw


@pytest.mark.anyio
async def test_done_shortens_stream_ttl_to_one_hour() -> None:
    stream, raw = _stream_with_fake_redis()
    key = str(stream._stream_key)

    await stream.append({"type": "text_delta", "text": "hello"})
    assert raw.ttls[key] == REDIS_CHAT_TTL_SECONDS

    await stream.done()

    assert raw.ttls[key] == 3600
    assert raw.ttls[key] == AgentStream.FINISHED_STREAM_TTL_SECONDS
    assert raw.expire_calls[-1] == (key, AgentStream.FINISHED_STREAM_TTL_SECONDS, True)
    assert raw.expire_calls == [
        (key, REDIS_CHAT_TTL_SECONDS, False),
        (key, REDIS_CHAT_TTL_SECONDS, False),
        (key, AgentStream.FINISHED_STREAM_TTL_SECONDS, True),
    ]
    assert orjson.loads(raw.streams[key][-1][1][tokens.DATA_KEY]) == {
        tokens.END_TOKEN: tokens.END_TOKEN_VALUE
    }


@pytest.mark.anyio
async def test_done_caps_ttl_on_empty_stream_without_prior_writes() -> None:
    stream, raw = _stream_with_fake_redis()
    key = str(stream._stream_key)

    await stream.done()

    assert raw.ttls[key] == 3600
    assert raw.ttls[key] == AgentStream.FINISHED_STREAM_TTL_SECONDS
    assert raw.expire_calls == [
        (key, REDIS_CHAT_TTL_SECONDS, False),
        (key, AgentStream.FINISHED_STREAM_TTL_SECONDS, True),
    ]


@pytest.mark.anyio
async def test_done_never_lengthens_shorter_ttl() -> None:
    stream, raw = _stream_with_fake_redis()
    key = str(stream._stream_key)

    await stream.append({"type": "text_delta", "text": "hello"})

    # Simulate a reader draining [TURN_END] and setting the 5-minute TTL before
    # done()'s 1-hour EXPIRE ... LT lands.
    original_append = stream.append

    async def append_then_reader_drains(event: object) -> None:
        await original_append(event)
        events = [
            ev
            async for ev in stream._stream_events(
                AsyncMock(side_effect=[False, True]), last_id="0-0"
            )
        ]
        assert isinstance(events[-1], StreamEnd)
        assert raw.ttls[key] == AgentStream.COMPLETED_STREAM_TTL_SECONDS

    stream.append = append_then_reader_drains  # type: ignore[method-assign] -- test interleaves reader completion before LT cap

    await stream.done()
    assert raw.ttls[key] == AgentStream.COMPLETED_STREAM_TTL_SECONDS
    assert raw.expire_calls[-1] == (key, AgentStream.FINISHED_STREAM_TTL_SECONDS, True)

    # A second reader finish also never lengthens a TTL already below 5 minutes.
    raw.ttls[key] = 120
    await stream._expire_completed_stream()
    assert raw.ttls[key] == 120
    assert raw.expire_calls[-1] == (key, AgentStream.COMPLETED_STREAM_TTL_SECONDS, True)


@pytest.mark.anyio
async def test_done_swallows_ttl_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    warning = MagicMock()
    monkeypatch.setattr(stream_connector.logger, "warning", warning)
    stream, raw = _stream_with_fake_redis()
    key = str(stream._stream_key)

    await stream.append({"type": "text_delta", "text": "hello"})
    raw.lt_expire_error = RuntimeError("redis expire unavailable")

    await stream.done()

    # The terminal marker still landed and the existing 3-day TTL stayed intact.
    assert orjson.loads(raw.streams[key][-1][1][tokens.DATA_KEY]) == {
        tokens.END_TOKEN: tokens.END_TOKEN_VALUE
    }
    assert raw.ttls[key] == REDIS_CHAT_TTL_SECONDS
    warning.assert_called_once_with(
        "Failed to shorten stream TTL",
        stream_key=stream._stream_key,
        ttl_seconds=AgentStream.FINISHED_STREAM_TTL_SECONDS,
        error="redis expire unavailable",
    )


@pytest.mark.anyio
async def test_done_keeps_three_day_ttl_on_missing_key_when_shorten_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warning = MagicMock()
    monkeypatch.setattr(stream_connector.logger, "warning", warning)
    stream, raw = _stream_with_fake_redis()
    key = str(stream._stream_key)
    assert key not in raw.streams

    raw.lt_expire_error = RuntimeError("redis expire unavailable")

    await stream.done()

    # Recreating an expired/missing key via append() still applies the 3-day TTL
    # so Redis can always evict it even when the 1-hour EXPIRE ... LT fails.
    assert orjson.loads(raw.streams[key][-1][1][tokens.DATA_KEY]) == {
        tokens.END_TOKEN: tokens.END_TOKEN_VALUE
    }
    assert raw.ttls[key] == REDIS_CHAT_TTL_SECONDS
    warning.assert_called_once_with(
        "Failed to shorten stream TTL",
        stream_key=stream._stream_key,
        ttl_seconds=AgentStream.FINISHED_STREAM_TTL_SECONDS,
        error="redis expire unavailable",
    )


@pytest.mark.anyio
async def test_error_alone_keeps_long_ttl_until_done() -> None:
    stream, raw = _stream_with_fake_redis()
    key = str(stream._stream_key)

    await stream.append({"type": "text_delta", "text": "partial"})
    await stream.error("runtime failed")

    assert raw.ttls[key] == REDIS_CHAT_TTL_SECONDS
    assert all(not lt for _, _, lt in raw.expire_calls)

    await stream.done()
    assert raw.ttls[key] == AgentStream.FINISHED_STREAM_TTL_SECONDS


@pytest.mark.anyio
async def test_finish_idle_segment_keeps_long_ttl_during_approval_pause() -> None:
    stream, raw = _stream_with_fake_redis()
    key = str(stream._stream_key)

    await stream.mark_approval_continuation(submission_key="sub-1")
    await stream.finish_idle_segment()

    assert raw.ttls[key] == REDIS_CHAT_TTL_SECONDS
    assert all(not lt for _, _, lt in raw.expire_calls)

    # Reading through the non-terminal pause boundary must also keep the 3-day TTL.
    events = [
        event
        async for event in stream._stream_events(
            AsyncMock(side_effect=[False, True]), last_id="0-0"
        )
    ]
    assert isinstance(events[-1], StreamEnd)
    assert raw.ttls[key] == REDIS_CHAT_TTL_SECONDS
    assert all(not lt for _, _, lt in raw.expire_calls)


@pytest.mark.anyio
async def test_later_write_restores_long_ttl_after_done_and_read() -> None:
    stream, raw = _stream_with_fake_redis()
    key = str(stream._stream_key)

    await stream.append({"type": "text_delta", "text": "turn 1"})
    await stream.done()
    assert raw.ttls[key] == AgentStream.FINISHED_STREAM_TTL_SECONDS

    # Drop to 5 minutes after a full read, then write a new event on the same key.
    await stream._expire_completed_stream()
    assert raw.ttls[key] == AgentStream.COMPLETED_STREAM_TTL_SECONDS

    await stream.append({"type": "text_delta", "text": "turn 2"})
    assert raw.ttls[key] == REDIS_CHAT_TTL_SECONDS
    assert raw.expire_calls[-1] == (key, REDIS_CHAT_TTL_SECONDS, False)

    # Approval continuation write also restores the 3-day TTL.
    await stream.done()
    assert raw.ttls[key] == AgentStream.FINISHED_STREAM_TTL_SECONDS

    await stream.mark_approval_continuation(submission_key="sub-2")
    assert raw.ttls[key] == REDIS_CHAT_TTL_SECONDS
    assert raw.expire_calls[-1] == (key, REDIS_CHAT_TTL_SECONDS, False)
