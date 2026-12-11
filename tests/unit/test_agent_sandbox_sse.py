import pytest

from tracecat.agent.sandbox.sse import SSEFrameBuffer

_FRAME_ENDS = [
    pytest.param(b"\n\n", id="lf"),
    pytest.param(b"\r\n\r\n", id="crlf"),
    pytest.param(b"\r\r", id="cr"),
    pytest.param(b"\n\r\n", id="lf-crlf"),
    pytest.param(b"\r\n\n", id="crlf-lf"),
    pytest.param(b"\r\n\r", id="crlf-cr"),
    pytest.param(b"\n\r", id="lf-cr"),
    pytest.param(b"\r\r\n", id="cr-crlf"),
]


def _feed(stream: bytes, chunk_size: int) -> list[bytes]:
    buffer = SSEFrameBuffer()
    frames = [
        frame
        for start in range(0, len(stream), chunk_size)
        for frame in buffer.frames(stream[start : start + chunk_size])
    ]
    if remainder := buffer.remainder():
        frames.append(remainder)
    return frames


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 1024])
@pytest.mark.parametrize("frame_end", _FRAME_ENDS)
def test_blank_line_of_any_line_ends_ends_a_frame(
    frame_end: bytes, chunk_size: int
) -> None:
    frames = [b"event: a\ndata: 1" + frame_end, b"data: 2" + frame_end]
    assert _feed(b"".join(frames), chunk_size) == frames


def test_cr_then_lf_split_across_chunks_is_one_line_end() -> None:
    buffer = SSEFrameBuffer()
    assert buffer.frames(b"data: 1\r\n\r") == []
    assert buffer.frames(b"\ndata: 2") == [b"data: 1\r\n\r\n"]
    assert buffer.remainder() == b"data: 2"


def test_trailing_cr_frame_end_waits_for_the_next_byte() -> None:
    buffer = SSEFrameBuffer()
    assert buffer.frames(b"data: 1\r\r") == []
    assert buffer.frames(b"data: 2") == [b"data: 1\r\r"]
    assert buffer.remainder() == b"data: 2"


@pytest.mark.parametrize("chunk_size", [1, 2, 1024])
def test_single_crlf_inside_a_frame_is_not_a_frame_end(chunk_size: int) -> None:
    stream = b"event: a\r\ndata: 1\r\nid: 3\r\n\r\n"
    assert _feed(stream, chunk_size) == [stream]
