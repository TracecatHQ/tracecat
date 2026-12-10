#!/usr/bin/env python3
"""Fast AST + diff typing hygiene checker for Python files.

Enforces ``tracecat/AGENTS.md`` typing rules not covered by Ruff or ty:

1. ``bare-ignore``: require ``# reason: ...`` or ``-- ...`` on type/ty/pyright ignores.
2. ``unjustified-cast`` / ``unjustified-getattr``: require a nearby comment on
   ``typing.cast(...)`` and ``getattr(...)`` in non-test code.
3. ``sqlalchemy-mappings``: block SQLAlchemy ``.mappings()`` in non-test code.
4. ``error-string-control-flow``: block error/exception string checks in conditionals.
5. ``pydantic-positional-default``: require ``Field(default=...)`` on Pydantic fields.
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import subprocess
import sys
import tokenize
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

_IGNORE_DIRECTIVE_RE = re.compile(
    r"\b(?:type|ty|pyright):\s*ignore(?:\[[^\]]*\])?", re.IGNORECASE
)
_STRIP_DIRECTIVES_RE = re.compile(
    r"(?:#\s*)?(?:"
    r"(?:type|ty|pyright):\s*ignore(?:\[[^\]]*\])?"
    r"|noqa(?::\s*[A-Z0-9,\s]+)?"
    r"|fmt:\s*(?:off|on|skip)"
    r"|pylint:\s*[a-z0-9=,\-\s]+"
    r"|typing-hygiene:\s*ignore\[[^\]]+\]"
    r")",
    re.IGNORECASE,
)
_INLINE_REASON_RE = re.compile(r"(?:#\s*reason:\s*\S|--\s*\S)", re.IGNORECASE)
_HYGIENE_IGNORE_RE = re.compile(
    r"typing-hygiene:\s*ignore\[(?P<rules>[^\]]+)\].*?(?:#\s*reason:\s*\S|--\s*\S)",
    re.IGNORECASE,
)
_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

_PYDANTIC_BASES = frozenset(
    {"BaseModel", "BaseSettings", "RootModel", "Schema", "Variant"}
)
_NON_PYDANTIC_BASES = frozenset(
    {
        "DeclarativeBase",
        "Enum",
        "Exception",
        "Flag",
        "IntEnum",
        "IntFlag",
        "NamedTuple",
        "Protocol",
        "StrEnum",
        "TypedDict",
    }
)
_ERR_STR_VARS = frozenset({"e", "err", "exc", "error"})
_ERR_MSG_VARS = frozenset({"err", "err_msg", "error_msg", "error_message", "exc_msg"})
_STR_NORMALIZERS = frozenset({"lower", "upper", "casefold", "strip"})
_STR_MATCH_METHODS = frozenset({"startswith", "endswith", "find"})
_ERR_FLOW_MSG = (
    "Do not inspect exception/error strings in conditionals; "
    "match on typed exceptions or structured error codes (see tracecat/AGENTS.md)."
)


@dataclass(frozen=True, slots=True)
class Violation:
    """Single typing-hygiene violation."""

    path: Path
    lineno: int
    rule: str
    message: str

    def format(self) -> str:
        """Render as ``path:line: [rule] message``."""
        return f"{self.path}:{self.lineno}: [{self.rule}] {self.message}"


def _is_test_file(path: Path) -> bool:
    name = path.name
    return (
        "tests" in path.parts
        or name == "conftest.py"
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def _extract_comments(source: str) -> tuple[dict[int, str], set[int]]:
    comments: dict[int, str] = {}
    code_lines: set[int] = set()
    non_code = {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                comments[tok.start[0]] = tok.string
            elif tok.type not in non_code:
                code_lines.add(tok.start[0])
    except tokenize.TokenError:
        pass
    return comments, set(comments) - code_lines


def _has_justification_text(comment: str) -> bool:
    stripped = re.sub(r"[#\-:\s]+", " ", _STRIP_DIRECTIVES_RE.sub("", comment)).strip()
    return sum(ch.isalnum() for ch in stripped) >= 3


def _candidate_lines(start: int, end: int, comment_only: set[int]) -> list[int]:
    lines = list(range(start, end + 1))
    if (start - 1) in comment_only:
        lines.append(start - 1)
    return lines


def _has_hygiene_ignore(
    rule: str, start: int, end: int, comments: dict[int, str], comment_only: set[int]
) -> bool:
    for lineno in _candidate_lines(start, end, comment_only):
        match = _HYGIENE_IGNORE_RE.search(comments.get(lineno, ""))
        if match and rule in {r.strip() for r in match.group("rules").split(",")}:
            return True
    return False


def _has_nearby_justification(
    start: int, end: int, comments: dict[int, str], comment_only: set[int]
) -> bool:
    return any(
        _has_justification_text(comments.get(lineno, ""))
        for lineno in _candidate_lines(start, end, comment_only)
    )


def _in_scope(start: int, end: int, changed: set[int] | None) -> bool:
    return changed is None or any(line in changed for line in range(start, end + 1))


def _check_bare_ignores(
    path: Path, comments: dict[int, str], changed: set[int] | None
) -> list[Violation]:
    violations: list[Violation] = []
    for lineno, comment in sorted(comments.items()):
        if changed is not None and lineno not in changed:
            continue
        if not _IGNORE_DIRECTIVE_RE.search(comment):
            continue
        if not _INLINE_REASON_RE.search(_STRIP_DIRECTIVES_RE.sub("", comment)):
            violations.append(
                Violation(
                    path=path,
                    lineno=lineno,
                    rule="bare-ignore",
                    message=(
                        "Type ignore comment requires an inline justification "
                        "(`# reason: ...` or `-- ...`)."
                    ),
                )
            )
    return violations


def _iter_imports(stmts: Sequence[ast.stmt]) -> list[ast.Import | ast.ImportFrom]:
    imports: list[ast.Import | ast.ImportFrom] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            imports.append(stmt)
        elif isinstance(stmt, ast.If):
            imports.extend(_iter_imports(stmt.body))
            imports.extend(_iter_imports(stmt.orelse))
        elif isinstance(stmt, ast.Try):
            imports.extend(_iter_imports(stmt.body))
            for handler in stmt.handlers:
                imports.extend(_iter_imports(handler.body))
            imports.extend(_iter_imports(stmt.orelse))
            imports.extend(_iter_imports(stmt.finalbody))
    return imports


def _collect_cast_bindings(tree: ast.Module) -> tuple[set[str], set[str]]:
    cast_names: set[str] = set()
    typing_modules: set[str] = set()
    for node in _iter_imports(tree.body):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                if alias.name in {"typing", "typing_extensions"}:
                    typing_modules.add(local)
                else:
                    cast_names.discard(local)
        else:
            mod = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                if mod in {"typing", "typing_extensions"} and alias.name == "cast":
                    cast_names.add(local)
                else:
                    cast_names.discard(local)
    return cast_names, typing_modules


def _is_typing_cast(node: ast.Call, cast_names: set[str], modules: set[str]) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in cast_names
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "cast"
        and isinstance(func.value, ast.Name)
        and func.value.id in modules
    )


def _is_error_string_expr(expr: ast.expr, exc_vars: set[str]) -> bool:
    cur = expr
    while (
        isinstance(cur, ast.Call)
        and not cur.args
        and not cur.keywords
        and isinstance(cur.func, ast.Attribute)
        and cur.func.attr in _STR_NORMALIZERS
    ):
        cur = cur.func.value
    if (
        isinstance(cur, ast.Call)
        and isinstance(cur.func, ast.Name)
        and cur.func.id == "str"
        and len(cur.args) == 1
        and not cur.keywords
        and isinstance(cur.args[0], ast.Name)
    ):
        return cur.args[0].id in (exc_vars | _ERR_STR_VARS)
    return isinstance(cur, ast.Name) and cur.id in (exc_vars | _ERR_MSG_VARS)


def _base_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Subscript):
        return _base_name(expr.value)
    return None


def _find_pydantic_classes(tree: ast.Module) -> set[ast.ClassDef]:
    imports_pydantic = any(
        (
            isinstance(n, ast.Import)
            and any(
                a.name.startswith(("pydantic", "tracecat.core.schemas"))
                for a in n.names
            )
        )
        or (
            isinstance(n, ast.ImportFrom)
            and (
                (n.module or "").startswith("pydantic")
                or (n.module or "").endswith(".schemas")
                or n.module == "schemas"
            )
        )
        for n in tree.body
    )
    all_classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    pydantic_names = set(_PYDANTIC_BASES)
    pydantic_classes: set[ast.ClassDef] = set()
    changed = True
    while changed:
        changed = False
        for cls in all_classes:
            if cls in pydantic_classes or any(
                _base_name(d.func if isinstance(d, ast.Call) else d) == "dataclass"
                for d in cls.decorator_list
            ):
                continue
            bases = [name for b in cls.bases if (name := _base_name(b)) is not None]
            if any(name in _NON_PYDANTIC_BASES for name in bases):
                continue
            is_pydantic = any(name in pydantic_names for name in bases) or (
                imports_pydantic
                and any(
                    name.endswith(("Schema", "BaseModel", "BaseSettings"))
                    for name in bases
                )
            )
            if is_pydantic:
                pydantic_classes.add(cls)
                pydantic_names.add(cls.name)
                changed = True
    return pydantic_classes


class _HygieneVisitor(ast.NodeVisitor):
    """AST checker for Rules 2-5 on a single non-test Python module."""

    def __init__(
        self,
        *,
        path: Path,
        comments: dict[int, str],
        comment_only: set[int],
        changed: set[int] | None,
        cast_names: set[str],
        typing_modules: set[str],
        pydantic_classes: set[ast.ClassDef],
    ) -> None:
        self._path = path
        self._comments = comments
        self._comment_only = comment_only
        self._changed = changed
        self._cast_names = cast_names
        self._typing_modules = typing_modules
        self._pydantic_classes = pydantic_classes
        self._exc_vars: list[str] = []
        self._seen_error_nodes: set[int] = set()
        self.violations: list[Violation] = []

    def _add(self, node: ast.stmt | ast.expr, rule: str, message: str) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        if not _in_scope(start, end, self._changed):
            return
        if _has_hygiene_ignore(rule, start, end, self._comments, self._comment_only):
            return
        self.violations.append(
            Violation(path=self._path, lineno=start, rule=rule, message=message)
        )

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self._exc_vars.append(node.name)
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            if node.name:
                self._exc_vars.pop()

    def _check_cond(self, expr: ast.expr) -> None:
        exc_vars = set(self._exc_vars)
        for sub in ast.walk(expr):
            if id(sub) in self._seen_error_nodes:
                continue
            if isinstance(sub, ast.Compare):
                if any(
                    isinstance(op, (ast.In, ast.NotIn))
                    and _is_error_string_expr(comp, exc_vars)
                    for op, comp in zip(sub.ops, sub.comparators, strict=False)
                ):
                    self._seen_error_nodes.add(id(sub))
                    self._add(sub, "error-string-control-flow", _ERR_FLOW_MSG)
            elif (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr in _STR_MATCH_METHODS
                and _is_error_string_expr(sub.func.value, exc_vars)
            ):
                self._seen_error_nodes.add(id(sub))
                self._add(sub, "error-string-control-flow", _ERR_FLOW_MSG)

    def visit_If(self, node: ast.If) -> None:
        self._check_cond(node.test)
        self.generic_visit(node)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._check_cond(node.test)
        self.generic_visit(node)

    def visit_While(self, node: ast.While) -> None:
        self._check_cond(node.test)
        self.generic_visit(node)

    def visit_match_case(self, node: ast.match_case) -> None:
        if node.guard is not None:
            self._check_cond(node.guard)
        self.generic_visit(node)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        for cond in node.ifs:
            self._check_cond(cond)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        if _in_scope(start, end, self._changed):
            if _is_typing_cast(node, self._cast_names, self._typing_modules):
                if not _has_nearby_justification(
                    start, end, self._comments, self._comment_only
                ):
                    self._add(
                        node,
                        "unjustified-cast",
                        "typing.cast(...) requires an inline or immediately preceding justification comment.",
                    )
            elif isinstance(node.func, ast.Name) and node.func.id == "getattr":
                if not _has_nearby_justification(
                    start, end, self._comments, self._comment_only
                ):
                    self._add(
                        node,
                        "unjustified-getattr",
                        "getattr(...) requires an inline or immediately preceding justification comment (see tracecat/AGENTS.md).",
                    )
            elif (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "mappings"
                and not node.args
                and not node.keywords
            ):
                self._add(
                    node,
                    "sqlalchemy-mappings",
                    "Avoid SQLAlchemy .mappings(); use .tuples().all() instead (see tracecat/AGENTS.md).",
                )
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node in self._pydantic_classes:
            self._check_pydantic_fields(node)
        self.generic_visit(node)

    def _check_pydantic_fields(self, cls: ast.ClassDef) -> None:
        for stmt in cls.body:
            if (
                not isinstance(stmt, ast.AnnAssign)
                or stmt.value is None
                or not isinstance(stmt.target, ast.Name)
            ):
                continue
            name = stmt.target.id
            if (
                name == "model_config"
                or name.startswith("_")
                or _base_name(stmt.annotation) in {"ClassVar", "Final"}
            ):
                continue
            if isinstance(stmt.value, ast.Call):
                callee = _base_name(stmt.value.func)
                if callee == "PrivateAttr":
                    continue
                if callee == "Field":
                    args = stmt.value.args
                    if args and not (
                        len(args) == 1
                        and isinstance(args[0], ast.Constant)
                        and args[0].value is Ellipsis
                    ):
                        self._add(
                            stmt,
                            "pydantic-positional-default",
                            f"Pydantic field `{name}` uses a positional default in Field(...); "
                            "use Field(default=...) instead (see tracecat/AGENTS.md).",
                        )
                    continue
            self._add(
                stmt,
                "pydantic-positional-default",
                f"Pydantic field `{name}` uses a bare default; "
                "use Field(default=...) or Field(default_factory=...) instead "
                "(see tracecat/AGENTS.md).",
            )


def check_source(
    path: Path, source: str, changed_lines: set[int] | None = None
) -> list[Violation]:
    """Check Python ``source`` at ``path``, optionally scoped to ``changed_lines``."""
    comments, comment_only = _extract_comments(source)
    violations = _check_bare_ignores(path, comments, changed_lines)
    if _is_test_file(path):
        return violations
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return violations
    cast_names, typing_modules = _collect_cast_bindings(tree)
    visitor = _HygieneVisitor(
        path=path,
        comments=comments,
        comment_only=comment_only,
        changed=changed_lines,
        cast_names=cast_names,
        typing_modules=typing_modules,
        pydantic_classes=_find_pydantic_classes(tree),
    )
    visitor.visit(tree)
    violations.extend(visitor.violations)
    violations.sort(key=lambda v: (v.lineno, v.rule))
    return violations


def parse_unified_diff(diff_text: str) -> dict[Path, set[int]]:
    """Parse ``git diff --unified=0`` output into ``{path: added_line_numbers}``."""
    changed: dict[Path, set[int]] = {}
    current: Path | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                current = None
                continue
            current = Path(target[2:] if target.startswith("b/") else target)
            changed.setdefault(current, set())
        elif current is not None and line.startswith("@@ "):
            match = _HUNK_HEADER_RE.match(line)
            if match:
                start = int(match.group(1))
                count = int(match.group(2)) if match.group(2) is not None else 1
                if count > 0:
                    changed[current].update(range(start, start + count))
    return changed


def _run_git(args: Sequence[str], *, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout


def _repo_root() -> Path:
    return Path(_run_git(["rev-parse", "--show-toplevel"]).strip())


def _changed_lines_from_diff(revspec: str) -> tuple[Path, dict[Path, set[int]]]:
    if revspec.startswith("-"):
        raise ValueError(f"Invalid git diff revision spec: {revspec!r}")
    root = _repo_root()
    diff = _run_git(
        [
            "-c",
            "core.quotepath=false",
            "diff",
            "--unified=0",
            "--no-color",
            "--diff-filter=ACMR",
            revspec,
            "--",
            "*.py",
        ],
        cwd=root,
    )
    return root, parse_unified_diff(diff)


def _changed_lines_for_staged_files(
    paths: Sequence[Path],
) -> tuple[Path, dict[Path, set[int]]]:
    py_paths = [str(p) for p in paths if p.suffix == ".py"]
    root = _repo_root()
    if not py_paths:
        return root, {}
    diff = _run_git(
        [
            "-c",
            "core.quotepath=false",
            "diff",
            "--cached",
            "--unified=0",
            "--no-color",
            "--diff-filter=ACMR",
            "--",
            *py_paths,
        ],
        cwd=root,
    )
    return root, parse_unified_diff(diff)


def _check_file(
    path: Path, changed_lines: set[int] | None, *, root: Path | None = None
) -> list[Violation]:
    if path.suffix != ".py" or (changed_lines is not None and not changed_lines):
        return []
    disk = path if path.is_absolute() or root is None else root / path
    if not disk.is_file():
        return []
    return check_source(
        path, disk.read_text(encoding="utf-8"), changed_lines=changed_lines
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(
        description="Check Python typing hygiene rules on files or git diffs."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--files", nargs="+", type=Path, help="Check given Python files.")
    mode.add_argument("--diff", metavar="REVSPEC", help="Check `git diff REVSPEC`.")
    mode.add_argument("--all", action="store_true", help="Check all tracked .py files.")
    parser.add_argument(
        "--staged", action="store_true", help="Scope --files to staged lines."
    )
    args = parser.parse_args(argv)
    if args.staged and args.files is None:
        parser.error("--staged can only be used with --files")

    violations: list[Violation] = []
    if args.diff is not None:
        root, by_file = _changed_lines_from_diff(args.diff)
        for path, lines in sorted(by_file.items()):
            violations.extend(_check_file(path, lines, root=root))
    elif args.all:
        root = _repo_root()
        tracked = _run_git(
            ["-c", "core.quotepath=false", "ls-files", "*.py"], cwd=root
        ).splitlines()
        for rel in tracked:
            if rel.strip():
                violations.extend(_check_file(Path(rel), None, root=root))
    elif args.staged:
        root, by_file = _changed_lines_for_staged_files(args.files)
        for path, lines in sorted(by_file.items()):
            violations.extend(_check_file(path, lines, root=root))
    else:
        for path in args.files:
            violations.extend(_check_file(path, None))

    for violation in violations:
        print(violation.format())
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
