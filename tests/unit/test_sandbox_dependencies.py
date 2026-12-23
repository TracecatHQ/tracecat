"""Tests for sandbox Python dependency validation and requirements.txt installation."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from tracecat.sandbox import unsafe_pid_executor
from tracecat.sandbox.dependencies import compile_dependencies, parse_dependency
from tracecat.sandbox.exceptions import SandboxValidationError
from tracecat.sandbox.service import SandboxService
from tracecat.sandbox.types import SandboxResult
from tracecat.sandbox.unsafe_pid_executor import UnsafePidExecutor
from tracecat.sandbox.wrapper import INSTALL_SCRIPT

_SHA256_A = "a" * 64
_SHA256_B = "b" * 64
_SHA384_A = "c" * 96
_SHA512_A = "d" * 128


class TestParseDependency:
    """Validation of PEP 508 + requirements.txt --hash dependency entries."""

    @pytest.mark.parametrize(
        ("raw", "expected_line"),
        [
            ("requests", "requests"),
            ("  python-dateutil==2.9.0.post0  ", "python-dateutil==2.9.0.post0"),
            (
                'requests[security]>=2.31,<3; python_version >= "3.12"',
                'requests[security]>=2.31,<3; python_version >= "3.12"',
            ),
            (
                f"example-pkg @ https://files.pythonhosted.org/packages/ab/cd/example_pkg-1.0.0-py3-none-any.whl#sha256={_SHA256_A}",
                f"example-pkg @ https://files.pythonhosted.org/packages/ab/cd/example_pkg-1.0.0-py3-none-any.whl#sha256={_SHA256_A}",
            ),
            (
                "https://files.pythonhosted.org/packages/ab/cd/example_pkg-1.0.0-py3-none-any.whl",
                "https://files.pythonhosted.org/packages/ab/cd/example_pkg-1.0.0-py3-none-any.whl",
            ),
            (
                f"https://files.pythonhosted.org/packages/ab/cd/example_pkg-1.0.0-py3-none-any.whl#sha256={_SHA256_A}",
                f"https://files.pythonhosted.org/packages/ab/cd/example_pkg-1.0.0-py3-none-any.whl#sha256={_SHA256_A}",
            ),
            (
                f"https://files.pythonhosted.org/packages/ab/cd/example_pkg-1.0.0-py3-none-any.whl --hash=sha256:{_SHA256_A}",
                f"https://files.pythonhosted.org/packages/ab/cd/example_pkg-1.0.0-py3-none-any.whl --hash=sha256:{_SHA256_A}",
            ),
            (
                "git+https://github.com/example/repo.git@v1.0.0",
                "git+https://github.com/example/repo.git@v1.0.0",
            ),
            (
                f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A}",
                f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A}",
            ),
            (
                f"example-pkg==1.0.0 --hash=SHA256:{_SHA256_A.upper()}",
                f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A}",
            ),
            (
                f"example-pkg==1.0.0 --hash sha256:{_SHA256_A}",
                f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A}",
            ),
            (
                f"example-pkg==1.0.0 --hash=sha384:{_SHA384_A}",
                f"example-pkg==1.0.0 --hash=sha384:{_SHA384_A}",
            ),
            (
                f"example-pkg==1.0.0 --hash=sha512:{_SHA512_A}",
                f"example-pkg==1.0.0 --hash=sha512:{_SHA512_A}",
            ),
            (
                f"example-pkg==1.0.0 --hash=sha256:{_SHA256_B} --hash=sha256:{_SHA256_A} --hash=sha256:{_SHA256_A}",
                f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A} --hash=sha256:{_SHA256_B}",
            ),
            (
                f'example-pkg==1.0.0; python_version >= "3.10" --hash=sha256:{_SHA256_A}',
                f'example-pkg==1.0.0; python_version >= "3.10" --hash=sha256:{_SHA256_A}',
            ),
        ],
    )
    def test_accepts_valid_specs(self, raw: str, expected_line: str) -> None:
        parsed = parse_dependency(raw)
        assert parsed.render_line() == expected_line

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   \t  ",
            123,
            "--index-url https://attacker.example/simple",
            "--extra-index-url=https://attacker.example/simple",
            "-r /etc/passwd",
            "-c /etc/passwd",
            "-e /work/source",
            "-f /tmp/wheels",
            "--trusted-host attacker.example",
            "file:///tmp/evil-1.0.0-py3-none-any.whl",
            "git+file:///tmp/evil-repo",
            "ftp://example.com/pkg-1.0.0-py3-none-any.whl",
            "https://[invalid",
            "example-pkg @ https://[invalid",
            "https://",
            "--no-verify-hashes",
            f"example-pkg==1.0.0 --index-url=https://attacker.example/simple --hash=sha256:{_SHA256_A}",
            f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A} --no-verify-hashes",
            "example-pkg==1.0.0 --index-url https://attacker.example/simple",
            "example-pkg==1.0.0\n--index-url https://attacker.example/simple",
            "example-pkg==1.0.0\r\n-r /etc/passwd",
            "example-pkg==1.0.0\x00",
            f"example-pkg==1.0.0 \\\n --hash=sha256:{_SHA256_A}",
            "example-pkg==1.0.0 \\",
            "# comment only",
            "example-pkg==1.0.0 # inline comment",
            "example-pkg @ file:///etc/passwd",
            "example-pkg @ git+file:///tmp/repo",
            f"example-pkg==1.0.0 --hash=md5:{'a' * 32}",
            f"example-pkg==1.0.0 --hash=sha1:{'a' * 40}",
            "example-pkg==1.0.0 --hash=sha256:short",
            f"example-pkg==1.0.0 --hash=sha256:{'z' * 64}",
            "example-pkg==1.0.0 --hash=sha256",
            "example-pkg==1.0.0 --hash",
            "not a valid requirement !!!",
        ],
    )
    def test_rejects_invalid_or_unsafe_specs(self, raw: object) -> None:
        with pytest.raises(SandboxValidationError):
            parse_dependency(raw)


class TestCompileDependencies:
    """Tests for compile_dependencies hash-checking mode and rendering."""

    def test_unhashed_dependencies_do_not_require_hashes(self) -> None:
        compiled = compile_dependencies(["requests==2.32.3", "six==1.16.0"])
        assert compiled.require_hashes is False
        assert compiled.render_requirements_txt() == "requests==2.32.3\nsix==1.16.0\n"

    def test_hashed_dependencies_enable_require_hashes(self) -> None:
        compiled = compile_dependencies(
            [
                f"pkg-a==1.0.0 --hash=sha256:{_SHA256_A}",
                f"pkg-b==2.0.0 --hash=sha256:{_SHA256_B}",
            ]
        )
        assert compiled.require_hashes is True
        assert compiled.render_requirements_txt() == (
            f"pkg-a==1.0.0 --hash=sha256:{_SHA256_A}\n"
            f"pkg-b==2.0.0 --hash=sha256:{_SHA256_B}\n"
        )

    def test_mixed_hashed_and_unhashed_raises_validation_error(self) -> None:
        with pytest.raises(SandboxValidationError, match="missing hashes"):
            compile_dependencies(
                [
                    f"pkg-a==1.0.0 --hash=sha256:{_SHA256_A}",
                    "pkg-b==2.0.0",
                ]
            )


class TestCacheKeys:
    """Verify cache key compatibility and hash isolation across both executors."""

    def test_plain_cache_key_matches_existing_format(self, tmp_path: Path) -> None:
        service = SandboxService(cache_dir=str(tmp_path / "nsjail"))
        unsafe = UnsafePidExecutor(cache_dir=str(tmp_path / "direct"))

        expected = hashlib.sha256(b"ws-1\nrequests==2.28.0").hexdigest()[:16]
        assert service._compute_cache_key(["requests==2.28.0"], "ws-1") == expected
        assert unsafe._compute_cache_key(["requests==2.28.0"], "ws-1") == expected

    def test_hashed_and_unhashed_cache_keys_differ(self, tmp_path: Path) -> None:
        service = SandboxService(cache_dir=str(tmp_path))

        plain_key = service._compute_cache_key(["example-pkg==1.0.0"], "ws-1")
        hashed_key = service._compute_cache_key(
            [f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A}"], "ws-1"
        )
        other_hash_key = service._compute_cache_key(
            [f"example-pkg==1.0.0 --hash=sha256:{_SHA256_B}"], "ws-1"
        )

        assert plain_key != hashed_key
        assert hashed_key != other_hash_key

    def test_equivalent_hash_syntax_shares_cache_key(self, tmp_path: Path) -> None:
        service = SandboxService(cache_dir=str(tmp_path))

        key_a = service._compute_cache_key(
            [f"example-pkg==1.0.0 --hash=sha256:{_SHA256_B} --hash=sha256:{_SHA256_A}"],
            "ws-1",
        )
        key_b = service._compute_cache_key(
            [
                f"example-pkg==1.0.0 --hash SHA256:{_SHA256_A.upper()} --hash=sha256:{_SHA256_B}"
            ],
            "ws-1",
        )
        assert key_a == key_b

    def test_cache_key_preserves_marker_and_url_case(self, tmp_path: Path) -> None:
        service = SandboxService(cache_dir=str(tmp_path))
        direct = UnsafePidExecutor(cache_dir=str(tmp_path / "direct"))

        upper_marker = [
            f"example-pkg==1.0.0; platform_system == 'Linux' --hash=sha256:{_SHA256_A}"
        ]
        lower_marker = [
            f"example-pkg==1.0.0; platform_system == 'linux' --hash=sha256:{_SHA256_A}"
        ]
        assert service._compute_cache_key(
            upper_marker, "ws-1"
        ) != service._compute_cache_key(lower_marker, "ws-1")
        assert direct._compute_cache_key(
            upper_marker, "ws-1"
        ) != direct._compute_cache_key(lower_marker, "ws-1")

        # Package names remain case-insensitive for cache keys.
        assert service._compute_cache_key(
            ["Example-Pkg==1.0.0"], "ws-1"
        ) == service._compute_cache_key(["example-pkg==1.0.0"], "ws-1")

        # URL path case is preserved.
        assert service._compute_cache_key(
            ["https://example.com/Pkg/example_pkg-1.0.0-py3-none-any.whl"], "ws-1"
        ) != service._compute_cache_key(
            ["https://example.com/pkg/example_pkg-1.0.0-py3-none-any.whl"], "ws-1"
        )


class TestBackendWiring:
    """Verify both nsjail and direct backends wire validated requirements.txt."""

    @pytest.mark.anyio
    async def test_nsjail_install_writes_requirements_and_config(
        self, tmp_path: Path
    ) -> None:
        service = SandboxService(cache_dir=str(tmp_path / "cache"))
        job_dir = tmp_path / "job"
        job_dir.mkdir()

        captured: dict[str, Any] = {}

        class _FakeExecutor:
            async def execute_install(
                self,
                job_dir: Path,
                cache_key: str,  # noqa: ARG002
                timeout_seconds: int,  # noqa: ARG002
            ) -> SandboxResult:
                reqs = job_dir / "requirements.txt"
                cfg = job_dir / "install_config.json"
                captured["reqs"] = reqs.read_text(encoding="utf-8")
                captured["reqs_mode"] = stat.S_IMODE(reqs.stat().st_mode)
                captured["cfg"] = json.loads(cfg.read_text(encoding="utf-8"))
                captured["cfg_mode"] = stat.S_IMODE(cfg.stat().st_mode)
                captured["has_deps_json"] = (job_dir / "dependencies.json").exists()
                return SandboxResult(success=True, exit_code=0)

        service._nsjail_executor = cast(Any, _FakeExecutor())

        await service._install_packages(
            job_dir=job_dir,
            dependencies=[f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A}"],
            cache_key="abcdef0123456789",
        )

        assert captured["reqs"] == f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A}\n"
        assert captured["reqs_mode"] == 0o600
        assert captured["cfg"] == {"require_hashes": True}
        assert captured["cfg_mode"] == 0o600
        assert captured["has_deps_json"] is False

    @pytest.mark.anyio
    async def test_nsjail_install_rejects_unsafe_dependency_before_exec(
        self, tmp_path: Path
    ) -> None:
        service = SandboxService(cache_dir=str(tmp_path / "cache"))
        job_dir = tmp_path / "job"
        job_dir.mkdir()
        executed = False

        class _FakeExecutor:
            async def execute_install(
                self,
                job_dir: Path,  # noqa: ARG002
                cache_key: str,  # noqa: ARG002
                timeout_seconds: int,  # noqa: ARG002
            ) -> SandboxResult:
                nonlocal executed
                executed = True
                return SandboxResult(success=True, exit_code=0)

        service._nsjail_executor = cast(Any, _FakeExecutor())

        with pytest.raises(SandboxValidationError):
            await service._install_packages(
                job_dir=job_dir,
                dependencies=["--index-url https://attacker.example/simple"],
                cache_key="abcdef0123456789",
            )

        assert executed is False

    @pytest.mark.parametrize("with_hash", [False, True])
    @pytest.mark.anyio
    async def test_unsafe_pid_executor_passes_requirements_file_and_flag(
        self, tmp_path: Path, with_hash: bool
    ) -> None:
        executor = UnsafePidExecutor(cache_dir=str(tmp_path / "cache"))
        process = AsyncMock()
        process.returncode = 0

        captured_argv: list[str] = []
        captured_reqs: list[str] = []

        async def fake_create_subprocess(*argv: str, **kwargs: object) -> AsyncMock:  # noqa: ARG001
            captured_argv.extend(argv)
            req_idx = argv.index("-r")
            captured_reqs.append(Path(argv[req_idx + 1]).read_text(encoding="utf-8"))
            return process

        dep = (
            f"example-pkg==1.0.0 --hash=sha256:{_SHA256_A}"
            if with_hash
            else "example-pkg==1.0.0"
        )

        with (
            patch.object(
                unsafe_pid_executor.asyncio,
                "create_subprocess_exec",
                side_effect=fake_create_subprocess,
            ),
            patch.object(
                unsafe_pid_executor,
                "communicate_process_group",
                AsyncMock(return_value=(b"", b"")),
            ),
        ):
            await executor._install_packages(tmp_path / "venv", [dep])

        assert "-r" in captured_argv
        assert ("--require-hashes" in captured_argv) is with_hash
        assert captured_reqs == [f"{dep}\n"]

    @pytest.mark.anyio
    async def test_unsafe_pid_executor_propagates_validation_error(
        self, tmp_path: Path
    ) -> None:
        executor = UnsafePidExecutor(cache_dir=str(tmp_path / "cache"))

        with pytest.raises(SandboxValidationError):
            await executor.execute(
                script="def main():\n    return 1\n",
                dependencies=["-r /etc/passwd"],
            )

    def test_install_script_supports_requirements_and_dependencies_json(self) -> None:
        compile(INSTALL_SCRIPT, "<INSTALL_SCRIPT>", "exec")
        assert "/work/requirements.txt" in INSTALL_SCRIPT
        assert "/work/install_config.json" in INSTALL_SCRIPT
        assert "--require-hashes" in INSTALL_SCRIPT
        assert "/work/dependencies.json" in INSTALL_SCRIPT
