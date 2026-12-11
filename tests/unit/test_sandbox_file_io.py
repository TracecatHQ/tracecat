"""Regression tests for host I/O over sandbox-controlled bind mounts."""

from __future__ import annotations

import importlib
import json
import math
import os
from pathlib import Path

import pytest

import tracecat.sandbox.file_io as file_io_module
from tracecat.sandbox.exceptions import SandboxFileSafetyError
from tracecat.sandbox.file_io import (
    atomic_write_file_beneath,
    copy_tree_without_following_symlinks,
    read_complete_lines_beneath,
    read_json_object_beneath,
    read_regular_file_beneath,
)


def test_read_regular_file_beneath_reads_bounded_file(tmp_path: Path) -> None:
    """A normal result file beneath the trusted root should be readable."""
    (tmp_path / "result.json").write_text('{"success":true}')

    result = read_json_object_beneath(
        tmp_path,
        Path("result.json"),
        max_bytes=1024,
    )

    assert result == {"success": True}


def test_read_regular_file_beneath_rejects_final_symlink(tmp_path: Path) -> None:
    """The host must not dereference a result symlink selected by the sandbox."""
    outside_file = tmp_path.parent / "outside-result.json"
    outside_file.write_text('{"secret":"host data"}')
    (tmp_path / "result.json").symlink_to(outside_file)

    with pytest.raises(SandboxFileSafetyError, match="not safe to read"):
        read_regular_file_beneath(
            tmp_path,
            Path("result.json"),
            max_bytes=1024,
        )


def test_read_regular_file_beneath_rejects_parent_symlink(tmp_path: Path) -> None:
    """No-follow checks should cover every directory component, not only the file."""
    outside_dir = tmp_path.parent / "outside-session"
    outside_dir.mkdir()
    (outside_dir / "session.jsonl").write_text("host data")
    (tmp_path / ".claude").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(SandboxFileSafetyError, match="parent"):
        read_regular_file_beneath(
            tmp_path,
            Path(".claude/session.jsonl"),
            max_bytes=1024,
        )


def test_read_regular_file_beneath_rejects_fifo_without_blocking(
    tmp_path: Path,
) -> None:
    """A sandbox-created FIFO must not block a trusted executor thread."""
    fifo_path = tmp_path / "result.json"
    os.mkfifo(fifo_path)

    with pytest.raises(SandboxFileSafetyError, match="regular file"):
        read_regular_file_beneath(
            tmp_path,
            Path("result.json"),
            max_bytes=1024,
        )


def test_read_regular_file_beneath_enforces_size_limit(tmp_path: Path) -> None:
    """A sandbox-controlled file cannot trigger an unbounded host read."""
    (tmp_path / "result.json").write_bytes(b"x" * 11)

    with pytest.raises(SandboxFileSafetyError, match="read limit"):
        read_regular_file_beneath(
            tmp_path,
            Path("result.json"),
            max_bytes=10,
        )


def test_read_complete_lines_beneath_drains_multiple_chunks(tmp_path: Path) -> None:
    """Successive bounded reads should drain every complete line in order."""
    session_data = b"one\n22\nthree\nfour\n"
    (tmp_path / "session.jsonl").write_bytes(session_data)

    chunks: list[bytes] = []
    offsets = [0]
    while True:
        result = read_complete_lines_beneath(
            tmp_path,
            Path("session.jsonl"),
            offset=offsets[-1],
            max_bytes=6,
        )
        assert result is not None
        chunk, next_offset = result
        if not chunk:
            break
        assert chunk.endswith(b"\n")
        chunks.append(chunk)
        offsets.append(next_offset)

    assert b"".join(chunks) == session_data
    assert offsets == [0, 4, 7, 13, len(session_data)]


def test_read_complete_lines_beneath_excludes_partial_trailing_line(
    tmp_path: Path,
) -> None:
    """An incomplete trailing line should remain unread for the next flush."""
    (tmp_path / "session.jsonl").write_bytes(b"complete\npartial")

    result = read_complete_lines_beneath(
        tmp_path,
        Path("session.jsonl"),
        offset=0,
        max_bytes=64,
    )

    assert result == (b"complete\n", len(b"complete\n"))


def test_read_complete_lines_beneath_rejects_oversized_line(tmp_path: Path) -> None:
    """A line wider than one socket frame can never be emitted safely."""
    (tmp_path / "session.jsonl").write_bytes(b"123456\n")

    with pytest.raises(SandboxFileSafetyError, match="line exceeding"):
        read_complete_lines_beneath(
            tmp_path,
            Path("session.jsonl"),
            offset=0,
            max_bytes=6,
        )


def test_atomic_write_replaces_symlink_without_touching_target(tmp_path: Path) -> None:
    """Session hydration should replace a planted link, not write through it."""
    outside_file = tmp_path.parent / "outside-session.jsonl"
    outside_file.write_text("host data")
    session_dir = tmp_path / ".claude" / "projects"
    session_dir.mkdir(parents=True)
    session_file = session_dir / "session.jsonl"
    session_file.symlink_to(outside_file)

    atomic_write_file_beneath(
        tmp_path,
        Path(".claude/projects/session.jsonl"),
        b"sandbox session",
    )

    assert outside_file.read_text() == "host data"
    assert not session_file.is_symlink()
    assert session_file.read_bytes() == b"sandbox session"


def test_atomic_write_rejects_parent_symlink(tmp_path: Path) -> None:
    """Session hydration must not create files through a planted parent link."""
    outside_dir = tmp_path.parent / "outside-parent"
    outside_dir.mkdir()
    (tmp_path / ".claude").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(SandboxFileSafetyError, match="parent"):
        atomic_write_file_beneath(
            tmp_path,
            Path(".claude/projects/session.jsonl"),
            b"sandbox session",
        )

    assert list(outside_dir.iterdir()) == []


def test_copy_tree_preserves_symlinks_instead_of_dereferencing(
    tmp_path: Path,
) -> None:
    """Package promotion must not copy bytes from a symlink's host target."""
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    outside_file = tmp_path / "host-secret"
    outside_file.write_text("host data")
    (source / "package-link").symlink_to(outside_file)

    copied = copy_tree_without_following_symlinks(
        source,
        destination,
        trusted_root=tmp_path,
        max_bytes=1024,
        max_entries=10,
    )

    assert copied is True
    copied_link = destination / "package-link"
    assert copied_link.is_symlink()
    assert os.readlink(copied_link) == str(outside_file)


def test_copy_tree_rejects_special_files(tmp_path: Path) -> None:
    """Package promotion should reject devices, sockets, and FIFOs."""
    source = tmp_path / "source"
    source.mkdir()
    os.mkfifo(source / "package-fifo")

    with pytest.raises(SandboxFileSafetyError, match="special file"):
        copy_tree_without_following_symlinks(
            source,
            tmp_path / "destination",
            trusted_root=tmp_path,
            max_bytes=1024,
            max_entries=10,
        )


def test_copy_tree_rejects_aggregate_bytes_over_limit(tmp_path: Path) -> None:
    """Package promotion should reject trees exceeding the byte budget."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "package.py").write_bytes(b"1234")

    with pytest.raises(SandboxFileSafetyError, match="byte limit"):
        copy_tree_without_following_symlinks(
            source,
            tmp_path / "destination",
            trusted_root=tmp_path,
            max_bytes=3,
            max_entries=10,
        )


def test_copy_tree_rejects_entries_over_limit(tmp_path: Path) -> None:
    """Directories, symlinks, and files should all consume the entry budget."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "package").mkdir()
    (source / "package" / "module.py").write_text("pass")

    with pytest.raises(SandboxFileSafetyError, match="entry limit"):
        copy_tree_without_following_symlinks(
            source,
            tmp_path / "destination",
            trusted_root=tmp_path,
            max_bytes=1024,
            max_entries=1,
        )


def test_copy_tree_rejects_symlinked_source_parent(tmp_path: Path) -> None:
    """Package promotion must remain anchored beneath the trusted job root."""
    trusted_root = tmp_path / "job"
    trusted_root.mkdir()
    outside = tmp_path / "outside"
    source = outside / "site-packages"
    source.mkdir(parents=True)
    (source / "package.py").write_text("pass")
    (trusted_root / "cache").symlink_to(outside, target_is_directory=True)

    destination = tmp_path / "destination"
    with pytest.raises(SandboxFileSafetyError, match="parent"):
        copy_tree_without_following_symlinks(
            trusted_root / "cache" / "site-packages",
            destination,
            trusted_root=trusted_root,
            max_bytes=1024,
            max_entries=10,
        )

    assert not destination.exists()


def test_file_io_imports_without_posix_flags_and_fails_at_call_time(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Non-POSIX platforms should import successfully and fail closed on use."""
    with monkeypatch.context() as platform:
        platform.delattr(file_io_module.os, "O_NOFOLLOW")
        importlib.reload(file_io_module)

        with pytest.raises(SandboxFileSafetyError, match="requires a POSIX platform"):
            file_io_module.read_regular_file_beneath(
                tmp_path,
                Path("result.json"),
                max_bytes=1024,
            )

    importlib.reload(file_io_module)


def test_read_json_object_beneath_uses_fast_parser_without_stdlib_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standard JSON, non-finite floats, and big ints decode on the Rust fast path."""
    big_pos = 2**64 + 1
    big_neg = -(2**63) - 1
    (tmp_path / "result.json").write_text(
        f'{{"success": true, "n": 42, "big_pos": {big_pos}, '
        f'"big_neg": {big_neg}, "nan": NaN, "inf": Infinity, "ninf": -Infinity}}'
    )

    def _forbid_stdlib_json(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("stdlib json.loads should not be called on fast path")

    monkeypatch.setattr(file_io_module.json, "loads", _forbid_stdlib_json)

    result = file_io_module.read_json_object_beneath(
        tmp_path, Path("result.json"), max_bytes=1024
    )

    assert result is not None
    assert result["success"] is True
    assert result["n"] == 42
    assert type(result["big_pos"]) is int and result["big_pos"] == big_pos
    assert type(result["big_neg"]) is int and result["big_neg"] == big_neg
    assert isinstance(result["nan"], float) and math.isnan(result["nan"])
    assert result["inf"] == math.inf
    assert result["ninf"] == -math.inf


@pytest.mark.parametrize(
    "boundary_int",
    [
        pytest.param(-(2**63) - 1, id="int64-min-minus-1"),
        pytest.param(-(2**63), id="int64-min"),
        pytest.param(2**63 - 1, id="int64-max"),
        pytest.param(2**64 - 1, id="uint64-max"),
        pytest.param(2**64, id="uint64-max-plus-1"),
        pytest.param(2**64 + 1, id="uint64-max-plus-2"),
        pytest.param(10**400, id="huge-int-overflowing-f64"),
    ],
)
def test_read_json_object_beneath_preserves_exact_large_integers(
    tmp_path: Path,
    boundary_int: int,
) -> None:
    """Integers across and beyond 64-bit bounds stay exact ints (never float-rounded)."""
    raw = f'{{"v": {boundary_int}}}'.encode()
    (tmp_path / "result.json").write_bytes(raw)

    result = read_json_object_beneath(
        tmp_path,
        Path("result.json"),
        max_bytes=max(1024, len(raw) + 16),
    )

    assert result is not None
    assert type(result["v"]) is int
    assert result["v"] == boundary_int


@pytest.mark.parametrize(
    ("raw", "check"),
    [
        pytest.param(
            b'{"v": NaN}',
            lambda result: isinstance(result["v"], float) and math.isnan(result["v"]),
            id="nan",
        ),
        pytest.param(
            b'{"v": Infinity}',
            lambda result: result["v"] == math.inf,
            id="positive-infinity",
        ),
        pytest.param(
            b'{"v": -Infinity}',
            lambda result: result["v"] == -math.inf,
            id="negative-infinity",
        ),
        pytest.param(
            b'{"v": 1e400}',
            lambda result: result["v"] == math.inf,
            id="overflow-float",
        ),
        pytest.param(
            b'{"v": "\\ud800"}',
            lambda result: result["v"] == "\ud800",
            id="lone-surrogate",
        ),
        pytest.param(
            '{"v": 7}'.encode("utf-16"),
            lambda result: result == {"v": 7},
            id="utf16-bom",
        ),
        pytest.param(
            b'\xef\xbb\xbf{"v": 7}',
            lambda result: result == {"v": 7},
            id="utf8-bom",
        ),
        pytest.param(
            b'{"v": ' + b"[" * 1200 + b"1" + b"]" * 1200 + b"}",
            lambda result: isinstance(result["v"], list),
            id="deep-nesting-over-fast-parser-limit",
        ),
    ],
)
def test_read_json_object_beneath_matches_stdlib_for_non_rfc_and_fallback_inputs(
    tmp_path: Path,
    raw: bytes,
    check: object,
) -> None:
    """Payloads handled by stdlib json decode identically via fast path or fallback."""
    (tmp_path / "result.json").write_bytes(raw)

    result = read_json_object_beneath(
        tmp_path,
        Path("result.json"),
        max_bytes=max(1024, len(raw) + 16),
    )

    assert result is not None
    assert callable(check)
    assert check(result)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        pytest.param(b"", "not valid JSON", id="empty"),
        pytest.param(b"\xff\xfe", "not valid JSON", id="invalid-utf8"),
        pytest.param(b'{"broken": ', "not valid JSON", id="truncated"),
        pytest.param(
            b'{"d": ' + b"[" * 50000 + b"1" + b"]" * 50000 + b"}",
            "not valid JSON",
            id="excessive-recursion",
        ),
        pytest.param(
            b'{"d": ' + b"9" * 100000 + b"}",
            "not valid JSON",
            id="excessive-int-digits",
        ),
        pytest.param(b"[1, 2, 3]", "not a JSON object", id="array-root"),
    ],
)
def test_read_json_object_beneath_preserves_error_messages(
    tmp_path: Path,
    raw: bytes,
    message: str,
) -> None:
    """Invalid and non-object JSON still raise the exact SandboxFileSafetyError."""
    (tmp_path / "result.json").write_bytes(raw)

    with pytest.raises(SandboxFileSafetyError, match=message):
        read_json_object_beneath(
            tmp_path,
            Path("result.json"),
            max_bytes=max(1024, len(raw) + 16),
        )
    # Keep parity with direct stdlib decode for non-object JSON.
    if message == "not a JSON object":
        assert not isinstance(json.loads(raw), dict)
