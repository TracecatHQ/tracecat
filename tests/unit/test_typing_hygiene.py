"""Unit tests for ``scripts/check_typing_hygiene.py``."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import check_typing_hygiene as hygiene

_PROD = Path("tracecat/example/service.py")
_TEST = Path("tests/unit/test_example.py")


def _rules(
    source: str, *, path: Path = _PROD, changed: set[int] | None = None
) -> list[tuple[int, str]]:
    return [
        (v.lineno, v.rule)
        for v in hygiene.check_source(path, source, changed_lines=changed)
    ]


def test_bare_ignores_cast_getattr_and_mappings() -> None:
    source = (
        "from typing import cast\n"
        "from sqlalchemy import cast as sa_cast\n"
        "a = 1  # type: ignore\n"
        "b = 2  # ty: ignore[x]  # reason: upstream stub\n"
        'c = "# type: ignore"\n'
        "d = cast(int, raw)\n"
        'e = getattr(obj, "value")\n'
        "f = cast(int, raw)  # validated above\n"
        "# Dynamic plugin hook.\n"
        'g = getattr(obj, "value")\n'
        "h = sa_cast(col, str)\n"
        "rows = result.mappings().all()\n"
        "ok = result.tuples().all()\n"
        "waived = result.mappings().all()  # typing-hygiene: ignore[sqlalchemy-mappings] -- dynamic SQL\n"
        "class Svc:\n"
        "    cast: int = 1\n"
        "    def run(self, x: object) -> int:\n"
        "        return cast(int, x)\n"
        "def shadowed(cast: object) -> object:\n"
        "    return cast(int, raw)\n"
    )
    assert _rules(source) == [
        (3, "bare-ignore"),
        (6, "unjustified-cast"),
        (7, "unjustified-getattr"),
        (12, "sqlalchemy-mappings"),
        (18, "unjustified-cast"),
    ]
    assert _rules(source, path=_TEST) == [(3, "bare-ignore")]


def test_error_string_control_flow_flags_and_exemptions() -> None:
    source = (
        "from typing import TypedDict\n"
        "from httpx import HTTPStatusError\n"
        "class APIError(TypedDict):\n"
        "    code: str\n"
        "def f(err: str, exc: HTTPStatusError, api: APIError, vals: list[dict[str, str]]) -> int:\n"
        '    if "code" in api:\n'
        "        return 400\n"
        "    try:\n"
        "        work()\n"
        "    except ValueError as e:\n"
        "        logger.warning(str(e))\n"
        "        detail = str(e)\n"
        "        detail_lower = detail.lower()\n"
        '        if "not found" in detail_lower:\n'
        "            return 404\n"
        '        if str(e).startswith("timeout"):\n'
        "            return 504\n"
        '        if str(e) == "denied":\n'
        "            return 403\n"
        '        if any(p in detail for p in ["not found", "missing"]):\n'
        "            return 404\n"
        '    if "timeout" in str(exc):\n'
        "        return 504\n"
        '    if "missing" in err:\n'
        "        return 400\n"
        "    for detail in vals:\n"
        '        if "code" in detail:\n'
        "            return 200\n"
        '    return 1 if (err.startswith("E_")) else 0\n'
    )
    assert _rules(source) == [
        (14, "error-string-control-flow"),
        (16, "error-string-control-flow"),
        (18, "error-string-control-flow"),
        (20, "error-string-control-flow"),
        (22, "error-string-control-flow"),
        (24, "error-string-control-flow"),
        (29, "error-string-control-flow"),
    ]
    assert _rules('if "x" in err:\n    pass\n', path=_TEST) == []


def test_pydantic_positional_defaults_and_exemptions() -> None:
    source = (
        "from dataclasses import dataclass\n"
        "from typing import Annotated, ClassVar as CV, Final\n"
        "from pydantic import BaseModel as BM, ConfigDict, Field as F, PrivateAttr\n"
        "from tracecat.artifacts.schemas import ArtifactSchema\n"
        "class Item(BM):\n"
        "    model_config = ConfigDict(frozen=True)\n"
        '    TAG: CV[str] = "v1"\n'
        '    QUOTED: "ClassVar[str]" = "v2"\n'
        "    VERSION: Final[int] = 1\n"
        "    _cache: dict[str, int] = PrivateAttr(default_factory=dict)\n"
        "    required: str\n"
        "    good: int = F(default=0)\n"
        "    good_ann: Annotated[int, F(default=0)]\n"
        "    good_req: str = F(..., description='id')\n"
        "    bad_bare: int = 0\n"
        "    bad_pos: str = F('abc')\n"
        "    bad_ann: Annotated[int, F(0)]\n"
        "class Sub(ArtifactSchema):\n"
        "    bad_sub: str | None = None\n"
        "@dataclass\n"
        "class Plain:\n"
        "    count: int = 0\n"
    )
    assert _rules(source) == [
        (15, "pydantic-positional-default"),
        (16, "pydantic-positional-default"),
        (17, "pydantic-positional-default"),
        (19, "pydantic-positional-default"),
    ]
    assert _rules(source, path=_TEST) == []


def test_diff_hardening_escaping_and_revspec() -> None:
    diff = (
        'diff --git "a/tracecat/od\\"d.py" "b/tracecat/od\\"d.py"\n'
        '--- "a/tracecat/od\\"d.py"\n'
        '+++ "b/tracecat/od\\"d.py"\n'
        "@@ -1 +1 @@\n"
        "-old\n"
        "+++ fake.py\u2028diff --git a/x.py b/x.py\f@@ -1,9 +1,9 @@\n"
        "@@ -10,0 +11,2 @@\n"
        "+x = 1\n"
        "+y = 2\n"
    )
    assert hygiene.parse_unified_diff(diff) == {Path('tracecat/od"d.py'): {1, 11, 12}}
    fmt = hygiene.Violation(Path("::error::x\npwn.py"), 3, "bare-ignore", "m").format()
    assert "\n" not in fmt and fmt.startswith(
        "\\x3a\\x3aerror\\x3a\\x3ax\\x0apwn.py:3:"
    )
    legacy = "from pydantic import BaseModel\nclass M(BaseModel):\n    a: int = 0\n    b: int = 1\n"
    assert _rules(legacy, changed={4}) == [(4, "pydantic-positional-default")]
    assert _rules(legacy, changed={1}) == []
    with pytest.raises(ValueError, match="Invalid git diff revision spec"):
        hygiene._changed_lines_from_diff("--output=/tmp/evil")


def test_cli_staged_and_diff_modes_in_git_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    target = tmp_path / "tracecat" / "mod.py"
    target.parent.mkdir(parents=True)
    target.write_text(
        "from pydantic import BaseModel\nclass M(BaseModel):\n    old: int = 0\n"
    )
    git("add", ".")
    git("commit", "-m", "init")

    target.write_text(
        "from pydantic import BaseModel, Field\nclass M(BaseModel):\n"
        "    old: int = 0\n    clean: int = Field(default=1)\n"
    )
    git("add", str(target))
    monkeypatch.chdir(tmp_path)
    assert hygiene.main(["--files", "tracecat/mod.py", "--staged"]) == 0

    target.write_text(
        "from pydantic import BaseModel, Field\nclass M(BaseModel):\n"
        "    old: int = 0\n    clean: int = Field(default=1)\n    bad: str | None = None\n"
    )
    git("add", str(target))
    assert hygiene.main(["--files", "tracecat/mod.py", "--staged"]) == 1
    git("commit", "-m", "add violation")
    assert hygiene.main(["--diff", "HEAD~1...HEAD"]) == 1


def test_non_utf8_files_and_git_error_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declared = tmp_path / "latin1_declared.py"
    declared.write_bytes(
        b'# -*- coding: latin-1 -*-\nlabel = "caf\xe9"\nx = 1  # type: ignore\n'
    )
    assert hygiene.main(["--files", str(declared)]) == 1
    assert "[bare-ignore]" in capsys.readouterr().out

    undeclared = tmp_path / "latin1_undeclared.py"
    undeclared.write_bytes(b'label = "caf\xe9"\n')
    assert hygiene.main(["--files", str(undeclared)]) == 0
    assert "skipped (undecodable)" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_info:
        hygiene._run_git(["rev-parse", "--verify", "nonexistent-ref-xyz"], cwd=tmp_path)
    assert exc_info.value.code == 2
    assert capsys.readouterr().err.strip() != ""


def test_github_pr_merge_commit_ignores_newer_main_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")

    (tmp_path / "tracecat").mkdir()
    (tmp_path / "tracecat" / "base.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-m", "base")
    stale_base = git("rev-parse", "HEAD")

    # Feature branch with clean edit.
    git("checkout", "-b", "feat")
    (tmp_path / "tracecat" / "clean.py").write_text("y = 2\n")
    git("add", ".")
    git("commit", "-m", "feat clean")

    # Unrelated commit lands on main with a violation after stale_base.
    git("checkout", "main")
    (tmp_path / "tracecat" / "other.py").write_text("z = 1  # type: ignore\n")
    git("add", ".")
    git("commit", "-m", "other pr on main")

    # Simulate GitHub's refs/pull/N/merge commit (HEAD^1=main, HEAD^2=feat).
    git("merge", "--no-ff", "--no-edit", "feat")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert hygiene.main(["--diff", f"{stale_base}...HEAD"]) == 0
