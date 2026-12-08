"""Unit tests for `scripts/partition_unit_tests.py`."""

from __future__ import annotations

from pathlib import Path

import pytest
from partition_unit_tests import (
    KNOWN_HEAVY_FILE_WEIGHTS,
    discover_test_files,
    estimate_file_weight,
    is_pytest_test_file,
    main,
    partition_files,
    select_shard,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
UNIT_ROOT = REPO_ROOT / "tests" / "unit"
SANDBOX_EXCLUDES = (
    UNIT_ROOT / "test_agent_sandbox_litellm.py",
    UNIT_ROOT / "test_executor_sandbox_nsjail.py",
    UNIT_ROOT / "executor" / "test_run_python_sdk_context.py",
)


def _all_pytest_files(root: Path) -> set[Path]:
    return {
        path.resolve()
        for path in root.rglob("*.py")
        if is_pytest_test_file(path.name)
        and "__pycache__" not in path.parts
        and not any(part.startswith(".") for part in path.relative_to(root).parts)
    }


def test_real_unit_shards_cover_exact_non_excluded_set() -> None:
    expected = _all_pytest_files(UNIT_ROOT) - {p.resolve() for p in SANDBOX_EXCLUDES}
    assert expected, "Expected non-empty tests/unit suite"

    shards = [
        select_shard(
            root=UNIT_ROOT,
            shard_index=idx,
            num_shards=4,
            excludes=SANDBOX_EXCLUDES,
        )
        for idx in range(1, 5)
    ]

    seen: list[Path] = []
    for shard in shards:
        assert shard, "Every shard must be non-empty"
        assert shard == sorted(shard, key=lambda p: p.as_posix())
        seen.extend(p.resolve() for p in shard)

    # Zero duplicates across shards and exact union equality (zero dropped files).
    assert len(seen) == len(set(seen))
    assert set(seen) == expected

    # Excluded sandbox test files never appear in any shard.
    excluded_resolved = {p.resolve() for p in SANDBOX_EXCLUDES}
    assert excluded_resolved.isdisjoint(seen)


def test_real_unit_shards_are_deterministic_and_balanced() -> None:
    files = discover_test_files(UNIT_ROOT, excludes=SANDBOX_EXCLUDES)
    first_run = partition_files(files, 4, root=UNIT_ROOT)
    second_run = partition_files(list(reversed(files)), 4, root=UNIT_ROOT)
    assert first_run == second_run

    weights = [
        sum(estimate_file_weight(path, root=UNIT_ROOT) for path in shard)
        for shard in first_run
    ]
    assert max(weights) - min(weights) <= max(weights) * 0.05

    # The four heaviest unit test files must land on four distinct shards.
    heaviest_four = sorted(
        files,
        key=lambda p: (
            -estimate_file_weight(p, root=UNIT_ROOT),
            p.relative_to(UNIT_ROOT).as_posix(),
        ),
    )[:4]
    shard_by_file = {path: idx for idx, shard in enumerate(first_run) for path in shard}
    assert len({shard_by_file[path] for path in heaviest_four}) == 4


def test_discover_ignores_non_test_files_and_hidden_or_cache_dirs(
    tmp_path: Path,
) -> None:
    (tmp_path / "test_alpha.py").write_text("def test_a(): pass\n")
    (tmp_path / "beta_test.py").write_text("def test_b(): pass\n")
    (tmp_path / "conftest.py").write_text("")
    (tmp_path / "helper.py").write_text("")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "__init__.py").write_text("")
    (tmp_path / "nested" / "test_gamma.py").write_text("def test_g(): pass\n")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "test_cached.py").write_text("")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "test_hidden.py").write_text("")

    discovered = discover_test_files(tmp_path)
    rel_paths = [p.relative_to(tmp_path).as_posix() for p in discovered]
    assert rel_paths == [
        "beta_test.py",
        "nested/test_gamma.py",
        "test_alpha.py",
    ]


def test_lpt_spreads_heavy_override_files_across_shards(tmp_path: Path) -> None:
    heavy_names = list(KNOWN_HEAVY_FILE_WEIGHTS)[:4]
    for name in heavy_names:
        # Tiny file on disk so only the weight override distinguishes them.
        (tmp_path / name).write_text("x = 1\n")
    for idx in range(8):
        (tmp_path / f"test_small_{idx}.py").write_text("x = 1\n")

    files = discover_test_files(tmp_path)
    shards = partition_files(files, 4, root=tmp_path)

    shard_for_heavy = {
        path.name: idx
        for idx, shard in enumerate(shards)
        for path in shard
        if path.name in heavy_names
    }
    assert set(shard_for_heavy.keys()) == set(heavy_names)
    assert len(set(shard_for_heavy.values())) == 4


def test_cli_newline_and_null_output_and_excludes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("test_a.py", "test_b.py", "test_c.py", "test_skip.py"):
        (tmp_path / name).write_text("def test_x(): pass\n")

    rc = main(
        [
            "--root",
            str(tmp_path),
            "--shard-index",
            "1",
            "--num-shards",
            "2",
            "--exclude",
            str(tmp_path / "test_skip.py"),
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    shard1_lines = captured.out.splitlines()
    assert shard1_lines

    rc_null = main(
        [
            "--root",
            str(tmp_path),
            "--shard-index",
            "2",
            "--num-shards",
            "2",
            "--exclude",
            str(tmp_path / "test_skip.py"),
            "--null",
        ]
    )
    assert rc_null == 0
    captured_null = capsys.readouterr()
    assert captured_null.out.endswith("\0")
    shard2_items = [item for item in captured_null.out.split("\0") if item]
    assert shard2_items

    combined = sorted(shard1_lines + shard2_items)
    assert combined == sorted(
        (tmp_path / name).as_posix() for name in ("test_a.py", "test_b.py", "test_c.py")
    )


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--shard-index", "0", "--num-shards", "2"],
        ["--shard-index", "3", "--num-shards", "2"],
        ["--shard-index", "1", "--num-shards", "0"],
        ["--shard-index", "1", "--num-shards", "-1"],
        # More shards than files -> empty shard fails non-zero.
        ["--shard-index", "3", "--num-shards", "3"],
    ],
)
def test_cli_rejects_invalid_shard_arguments_and_empty_shards(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
) -> None:
    (tmp_path / "test_one.py").write_text("def test_1(): pass\n")
    (tmp_path / "test_two.py").write_text("def test_2(): pass\n")

    rc = main(["--root", str(tmp_path), *extra_args])
    assert rc != 0
    assert "error:" in capsys.readouterr().err


def test_cli_rejects_missing_root_and_unmatched_exclude(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_missing = main(
        [
            "--root",
            str(tmp_path / "does_not_exist"),
            "--shard-index",
            "1",
            "--num-shards",
            "1",
        ]
    )
    assert rc_missing != 0
    assert "error:" in capsys.readouterr().err

    (tmp_path / "test_only.py").write_text("def test_1(): pass\n")
    rc_bad_exclude = main(
        [
            "--root",
            str(tmp_path),
            "--shard-index",
            "1",
            "--num-shards",
            "1",
            "--exclude",
            str(tmp_path / "test_typo.py"),
        ]
    )
    assert rc_bad_exclude != 0
    assert "did not match" in capsys.readouterr().err
