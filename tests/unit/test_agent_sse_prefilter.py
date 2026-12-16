"""The SSE frame prefilter skips parsing only frames whose JSON cannot matter.

Each stream runs through the prefiltered observers and through a reference that
parses every frame; output bytes and every observation must be identical.
"""

from __future__ import annotations

import re
from typing import Any

import orjson
import pytest

from tracecat.agent.sandbox import llm_usage_meter, sse, tool_use_rewrite
from tracecat.agent.sandbox.llm_usage_meter import LLMUsageMeter
from tracecat.agent.sandbox.tool_use_rewrite import (
    MESSAGES_PATH,
    ToolUseStreamRewriter,
)

_HELD = frozenset({"rate_limit_error"})


def _frame(payload: dict[str, object], event: str | None = None) -> bytes:
    name = event if event is not None else str(payload["type"])
    return f"event: {name}\ndata: {orjson.dumps(payload).decode()}\n\n".encode()


def _start(index: int, block: dict[str, object]) -> bytes:
    return _frame(
        {"type": "content_block_start", "index": index, "content_block": block}
    )


def _delta(index: int, delta: dict[str, object]) -> bytes:
    return _frame({"type": "content_block_delta", "index": index, "delta": delta})


def _stop(index: int) -> bytes:
    return _frame({"type": "content_block_stop", "index": index})


_MESSAGE_START = _frame(
    {
        "type": "message_start",
        "message": {"id": "m", "usage": {"input_tokens": 9, "output_tokens": 1}},
    }
)
_MESSAGE_DELTA = _frame(
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn"},
        "usage": {"output_tokens": 40},
    }
)
_MESSAGE_STOP = _frame({"type": "message_stop"})
_TEXT = [
    _start(0, {"type": "text", "text": ""}),
    *(_delta(0, {"type": "text_delta", "text": f"word{i} "}) for i in range(20)),
    _stop(0),
]
_BLANK_PAGES_READ = [
    _start(1, {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}}),
    _delta(1, {"type": "input_json_delta", "partial_json": '{"file_path": "/a",'}),
    _delta(1, {"type": "input_json_delta", "partial_json": ' "pages": ""}'}),
    _stop(1),
]
_OTHER_TOOL = [
    _start(2, {"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {}}),
    _delta(2, {"type": "input_json_delta", "partial_json": '{"command": "ls"}'}),
    _stop(2),
]

STREAMS = {
    "text": [_MESSAGE_START, *_TEXT, _MESSAGE_DELTA, _MESSAGE_STOP],
    "read-tool-use": [_MESSAGE_START, *_TEXT, *_BLANK_PAGES_READ, _MESSAGE_STOP],
    "other-tool-use": [_MESSAGE_START, *_OTHER_TOOL, _MESSAGE_DELTA, _MESSAGE_STOP],
    "held-error": [
        _MESSAGE_START,
        *_TEXT[:3],
        _frame({"type": "error", "error": {"type": "rate_limit_error"}}),
    ],
    "passed-error": [
        _MESSAGE_START,
        *_TEXT[:3],
        _frame({"type": "error", "error": {"type": "overloaded_error"}}),
    ],
    "escaped-types": [
        _MESSAGE_START,
        _TEXT[0],
        b'event: x\ndata: {"type": "\\u0063ontent_block_start", "index": 3,'
        b' "content_block": {"type": "tool_use", "id": "t", "name": "Bash"}}\n\n',
        b'event: x\ndata: {"type": "content_block_\\u0073top", "index": 3}\n\n',
        b'event: x\ndata: {"type": "\\u0065rror", "error": {"type": "rate_limit_error"}}\n\n',
        b'event: x\ndata: {"\\u0074ype": "message_stop"}\n\n',
    ],
    "escaped-text": [
        _MESSAGE_START,
        *_TEXT[:2],
        _delta(0, {"type": "text_delta", "text": 'caf\u00e9 "error" \\u0065'}),
        _MESSAGE_STOP,
    ],
    "misleading-event-names": [
        _frame(
            {"type": "error", "error": {"type": "overloaded_error"}},
            "content_block_delta",
        ),
        _frame({"type": "message_stop"}, "ping"),
    ],
    "multiline-data": [
        b'event: message_stop\ndata: {"type":\ndata: "message_stop"}\n\n',
        b'data: {"type": "content_block_stop",\ndata:  "index": 0}\n\n',
    ],
    "malformed": [
        b": keepalive\n\n",
        _frame({"type": "ping"}),
        b'event: error\ndata: {"type": "error", "error": \n\n',
        b"data: [1, 2]\n\n",
        b"event: message_stop\n\n",
        b'data: {"type": "message_stop"}',
    ],
    "crlf": [
        f.replace(b"\n", b"\r\n") for f in [_MESSAGE_START, *_TEXT[:4], _MESSAGE_STOP]
    ],
}


def _observed(
    stream: bytes, chunk: int, *, rewrite_read: bool
) -> tuple[bytes, tuple[Any, ...]]:
    rewriter = ToolUseStreamRewriter(rewrite_read=rewrite_read, held_error_types=_HELD)
    out = [rewriter.feed(stream[i : i + chunk]) for i in range(0, len(stream), chunk)]
    out.append(rewriter.flush())
    return b"".join(out), (
        rewriter.error,
        rewriter.held_error,
        rewriter.held_error_event,
        rewriter.completed_tool_use,
        rewriter.event_count,
        rewriter.saw_message_stop,
    )


def _metered(stream: bytes, chunk: int) -> object:
    meter = LLMUsageMeter(MESSAGES_PATH, streaming=True)
    for i in range(0, len(stream), chunk):
        meter.observe(stream[i : i + chunk])
    return meter.finish()


@pytest.mark.parametrize("chunk", [1, 7, 64, 1 << 20])
@pytest.mark.parametrize("rewrite_read", [False, True])
@pytest.mark.parametrize("name", list(STREAMS))
def test_the_prefiltered_rewriter_matches_a_full_parse(
    monkeypatch: pytest.MonkeyPatch, name: str, rewrite_read: bool, chunk: int
) -> None:
    stream = b"".join(STREAMS[name])
    actual = _observed(stream, chunk, rewrite_read=rewrite_read)
    with monkeypatch.context() as patch:
        patch.setattr(tool_use_rewrite, "may_carry", lambda *_: True)
        reference = _observed(stream, chunk, rewrite_read=rewrite_read)
    assert actual == reference


@pytest.mark.parametrize("chunk", [1, 64, 1 << 20])
@pytest.mark.parametrize("name", list(STREAMS))
def test_the_prefiltered_meter_matches_a_full_parse(
    monkeypatch: pytest.MonkeyPatch, name: str, chunk: int
) -> None:
    stream = b"".join(STREAMS[name])
    actual = _metered(stream, chunk)
    with monkeypatch.context() as patch:
        patch.setattr(llm_usage_meter, "may_carry", lambda *_: True)
        reference = _metered(stream, chunk)
    assert actual == reference


def test_text_deltas_are_forwarded_without_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parsed: list[bytes] = []
    real = tool_use_rewrite.sse_data

    def counting(event: bytes) -> dict[str, Any] | None:
        parsed.append(event)
        return real(event)

    monkeypatch.setattr(tool_use_rewrite, "sse_data", counting)
    stream = b"".join(STREAMS["text"])
    out, observed = _observed(stream, 1 << 20, rewrite_read=False)
    assert out == stream
    assert observed[4] == len(STREAMS["text"])
    assert parsed == [_TEXT[0], _TEXT[-1], _MESSAGE_STOP]


def test_a_held_read_block_parses_its_deltas(monkeypatch: pytest.MonkeyPatch) -> None:
    parsed: list[bytes] = []
    real = tool_use_rewrite.sse_data

    def counting(event: bytes) -> dict[str, Any] | None:
        parsed.append(event)
        return real(event)

    monkeypatch.setattr(tool_use_rewrite, "sse_data", counting)
    _observed(b"".join(_BLANK_PAGES_READ), 1 << 20, rewrite_read=True)
    assert parsed == _BLANK_PAGES_READ


def test_the_meter_reads_usage_spelled_with_an_escape() -> None:
    stream = (
        _MESSAGE_START
        + b'event: message_delta\ndata: {"type": "message_delta", "\\u0075sage":'
        b' {"output_tokens": 40}}\n\n' + _MESSAGE_STOP
    )
    usage = _metered(stream, 1 << 20)
    assert usage is not None
    assert getattr(usage, "output_tokens", None) == 40


@pytest.mark.parametrize(
    ("frame", "expected"),
    [
        (b'data: {"type": "message_stop"}\n\n', True),
        (b'data: {"type": "content_block_delta"}\n\n', False),
        (b'data: {"type": "\\u006dessage_stop"}\n\n', True),
        (b"data: \\\\u\n\n", True),
    ],
)
def test_may_carry(frame: bytes, expected: bool) -> None:
    assert sse.may_carry(frame, re.compile(rb'"message_stop"')) is expected
