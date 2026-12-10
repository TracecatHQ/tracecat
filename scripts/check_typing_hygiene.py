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
_GIT_ESCAPE_RE = re.compile(r'\\([0-7]{3}|[abfnrtv"\\])')
_GIT_SIMPLE_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    '"': '"',
    "\\": "\\",
}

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
_EXPLICIT_ERR_MSG_VARS = frozenset({"err_msg", "error_msg", "error_message", "exc_msg"})
_ERR_STR_ANNOTATED_VARS = _EXPLICIT_ERR_MSG_VARS | {"err"}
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


@dataclass(frozen=True, slots=True)
class _ModuleBindings:
    """Resolved typing and Pydantic import aliases for a single module."""

    cast_names: frozenset[str]
    typing_modules: frozenset[str]
    annotated_names: frozenset[str]
    pydantic_modules: frozenset[str]
    pydantic_base_names: frozenset[str]
    field_names: frozenset[str]
    private_attr_names: frozenset[str]
    imports_pydantic: bool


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


def _collect_bindings(tree: ast.Module) -> _ModuleBindings:
    cast_names: set[str] = set()
    typing_modules: set[str] = set()
    annotated_names: set[str] = {"Annotated"}
    pydantic_modules: set[str] = set()
    pydantic_base_names: set[str] = set(_PYDANTIC_BASES)
    field_names: set[str] = {"Field"}
    private_attr_names: set[str] = {"PrivateAttr"}
    imports_pydantic = False

    for node in _iter_imports(tree.body):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                if alias.name in {"typing", "typing_extensions"}:
                    typing_modules.add(local)
                else:
                    cast_names.discard(local)
                if alias.name.startswith(
                    ("pydantic", "pydantic_settings", "tracecat.core.schemas")
                ):
                    pydantic_modules.add(local)
                    imports_pydantic = True
        else:
            mod = node.module or ""
            is_typing = mod in {"typing", "typing_extensions"}
            is_pydantic_mod = mod.startswith(
                ("pydantic", "pydantic_settings", "tracecat.core.schemas")
            )
            if is_pydantic_mod or mod.endswith(".schemas") or mod == "schemas":
                imports_pydantic = True
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                if is_typing and alias.name == "cast":
                    cast_names.add(local)
                else:
                    cast_names.discard(local)
                if is_typing and alias.name == "Annotated":
                    annotated_names.add(local)
                if is_pydantic_mod:
                    if alias.name in _PYDANTIC_BASES:
                        pydantic_base_names.add(local)
                    elif alias.name == "Field":
                        field_names.add(local)
                    elif alias.name == "PrivateAttr":
                        private_attr_names.add(local)
                else:
                    if local == "Field":
                        field_names.discard(local)
                    if local == "PrivateAttr":
                        private_attr_names.discard(local)

    return _ModuleBindings(
        cast_names=frozenset(cast_names),
        typing_modules=frozenset(typing_modules),
        annotated_names=frozenset(annotated_names),
        pydantic_modules=frozenset(pydantic_modules),
        pydantic_base_names=frozenset(pydantic_base_names),
        field_names=frozenset(field_names),
        private_attr_names=frozenset(private_attr_names),
        imports_pydantic=imports_pydantic,
    )


def _is_typing_cast(node: ast.Call, bindings: _ModuleBindings) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in bindings.cast_names
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "cast"
        and isinstance(func.value, ast.Name)
        and func.value.id in bindings.typing_modules
    )


def _is_pydantic_symbol_call(
    expr: ast.expr,
    direct_names: frozenset[str],
    attr_name: str,
    pydantic_modules: frozenset[str],
) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    func = expr.func
    if isinstance(func, ast.Name):
        return func.id in direct_names
    return (
        isinstance(func, ast.Attribute)
        and func.attr == attr_name
        and isinstance(func.value, ast.Name)
        and func.value.id in pydantic_modules
    )


def _is_annotated_subscript(expr: ast.expr, bindings: _ModuleBindings) -> bool:
    if not isinstance(expr, ast.Subscript):
        return False
    val = expr.value
    if isinstance(val, ast.Name):
        return val.id in bindings.annotated_names
    return (
        isinstance(val, ast.Attribute)
        and val.attr == "Annotated"
        and isinstance(val.value, ast.Name)
        and val.value.id in bindings.typing_modules
    )


def _annotation_is_str(annotation: ast.expr | None) -> bool:
    """Return True if ``annotation`` is ``str`` or ``str | None`` / ``Optional[str]``."""
    if annotation is None:
        return False
    if isinstance(annotation, ast.Name):
        return annotation.id == "str"
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        parts = [annotation.left, annotation.right]
        return any(_annotation_is_str(p) for p in parts) and all(
            _annotation_is_str(p) or (isinstance(p, ast.Constant) and p.value is None)
            for p in parts
        )
    if (
        isinstance(annotation, ast.Subscript)
        and _base_name(annotation.value) == "Optional"
    ):
        return _annotation_is_str(annotation.slice)
    return False


def _unwrap_normalizers(expr: ast.expr) -> ast.expr:
    cur = expr
    while (
        isinstance(cur, ast.Call)
        and not cur.args
        and not cur.keywords
        and isinstance(cur.func, ast.Attribute)
        and cur.func.attr in _STR_NORMALIZERS
    ):
        cur = cur.func.value
    return cur


def _is_str_of_exc(expr: ast.expr, exc_vars: set[str]) -> bool:
    cur = _unwrap_normalizers(expr)
    return (
        isinstance(cur, ast.Call)
        and isinstance(cur.func, ast.Name)
        and cur.func.id == "str"
        and len(cur.args) == 1
        and not cur.keywords
        and isinstance(cur.args[0], ast.Name)
        and cur.args[0].id in (exc_vars | _ERR_STR_VARS)
    )


def _is_error_string_expr(
    expr: ast.expr,
    exc_vars: set[str],
    str_error_vars: set[str],
    non_str_vars: set[str],
    *,
    allow_untyped_err: bool = False,
) -> bool:
    if _is_str_of_exc(expr, exc_vars):
        return True
    cur = _unwrap_normalizers(expr)
    if not isinstance(cur, ast.Name):
        return False
    name = cur.id
    if name in non_str_vars:
        return False
    if name in str_error_vars or name in exc_vars or name in _EXPLICIT_ERR_MSG_VARS:
        return True
    return allow_untyped_err and name == "err"


def _is_nonempty_str_operand(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, str) and expr.value != ""
    return isinstance(expr, ast.JoinedStr)


def _is_non_null_non_empty_operand(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return expr.value is not None and expr.value != ""
    return True


def _base_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Subscript):
        return _base_name(expr.value)
    return None


def _is_pydantic_base_expr(
    expr: ast.expr, bindings: _ModuleBindings, known: set[str]
) -> bool:
    unwrapped = expr.value if isinstance(expr, ast.Subscript) else expr
    if isinstance(unwrapped, ast.Name):
        if unwrapped.id in known:
            return True
        return bindings.imports_pydantic and unwrapped.id.endswith(
            ("Schema", "BaseModel", "BaseSettings")
        )
    if isinstance(unwrapped, ast.Attribute):
        if (
            isinstance(unwrapped.value, ast.Name)
            and unwrapped.value.id in bindings.pydantic_modules
        ):
            return unwrapped.attr in _PYDANTIC_BASES
        if unwrapped.attr in known:
            return True
        return bindings.imports_pydantic and unwrapped.attr.endswith(
            ("Schema", "BaseModel", "BaseSettings")
        )
    return False


def _find_pydantic_classes(
    tree: ast.Module, bindings: _ModuleBindings
) -> set[ast.ClassDef]:
    all_classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    known = set(bindings.pydantic_base_names)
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
            base_names = [
                name for b in cls.bases if (name := _base_name(b)) is not None
            ]
            if any(name in _NON_PYDANTIC_BASES for name in base_names):
                continue
            if any(_is_pydantic_base_expr(b, bindings, known) for b in cls.bases):
                pydantic_classes.add(cls)
                known.add(cls.name)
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
        bindings: _ModuleBindings,
        pydantic_classes: set[ast.ClassDef],
    ) -> None:
        self._path = path
        self._comments = comments
        self._comment_only = comment_only
        self._changed = changed
        self._bindings = bindings
        self._pydantic_classes = pydantic_classes
        self._exc_vars: list[str] = []
        self._str_error_scopes: list[set[str]] = [set()]
        self._non_str_scopes: list[set[str]] = [set()]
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

    def _active_str_error_vars(self) -> set[str]:
        out: set[str] = set()
        for scope in self._str_error_scopes:
            out.update(scope)
        return out

    def _active_non_str_vars(self) -> set[str]:
        out: set[str] = set()
        for scope in self._non_str_scopes:
            out.update(scope)
        return out

    def _record_annotation(self, name: str, annotation: ast.expr | None) -> None:
        if annotation is None:
            return
        if _annotation_is_str(annotation):
            if name in _ERR_STR_ANNOTATED_VARS:
                self._str_error_scopes[-1].add(name)
                self._non_str_scopes[-1].discard(name)
        elif name in _ERR_STR_ANNOTATED_VARS:
            self._non_str_scopes[-1].add(name)
            self._str_error_scopes[-1].discard(name)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._str_error_scopes.append(set())
        self._non_str_scopes.append(set())
        try:
            for arg in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            ):
                self._record_annotation(arg.arg, arg.annotation)
            if node.args.vararg:
                self._record_annotation(
                    node.args.vararg.arg, node.args.vararg.annotation
                )
            if node.args.kwarg:
                self._record_annotation(node.args.kwarg.arg, node.args.kwarg.annotation)
            self.generic_visit(node)
        finally:
            self._str_error_scopes.pop()
            self._non_str_scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        exc_vars = set(self._exc_vars)
        str_vars = self._active_str_error_vars()
        non_str = self._active_non_str_vars()
        rhs_is_err_str = _is_error_string_expr(node.value, exc_vars, str_vars, non_str)
        rhs_is_non_str = isinstance(
            node.value, (ast.Dict, ast.List, ast.Set, ast.Tuple)
        )
        for target in node.targets:
            if isinstance(target, ast.Name):
                if rhs_is_err_str:
                    self._str_error_scopes[-1].add(target.id)
                    self._non_str_scopes[-1].discard(target.id)
                elif rhs_is_non_str:
                    self._non_str_scopes[-1].add(target.id)
                    self._str_error_scopes[-1].discard(target.id)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            self._record_annotation(node.target.id, node.annotation)
            if node.value is not None and _is_error_string_expr(
                node.value,
                set(self._exc_vars),
                self._active_str_error_vars(),
                self._active_non_str_vars(),
            ):
                self._str_error_scopes[-1].add(node.target.id)
                self._non_str_scopes[-1].discard(node.target.id)
        self.generic_visit(node)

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

    def _compare_flags_error_string(
        self,
        sub: ast.Compare,
        exc_vars: set[str],
        str_vars: set[str],
        non_str: set[str],
    ) -> bool:
        left = sub.left
        for op, comp in zip(sub.ops, sub.comparators, strict=False):
            if isinstance(op, (ast.In, ast.NotIn)) and _is_error_string_expr(
                comp, exc_vars, str_vars, non_str
            ):
                return True
            if isinstance(op, (ast.Eq, ast.NotEq)):
                left_is_str_exc = _is_str_of_exc(left, exc_vars)
                comp_is_str_exc = _is_str_of_exc(comp, exc_vars)
                if (left_is_str_exc and _is_non_null_non_empty_operand(comp)) or (
                    comp_is_str_exc and _is_non_null_non_empty_operand(left)
                ):
                    return True
                left_is_err = _is_error_string_expr(left, exc_vars, str_vars, non_str)
                comp_is_err = _is_error_string_expr(comp, exc_vars, str_vars, non_str)
                if (left_is_err and _is_nonempty_str_operand(comp)) or (
                    comp_is_err and _is_nonempty_str_operand(left)
                ):
                    return True
            left = comp
        return False

    def _check_cond(self, expr: ast.expr) -> None:
        exc_vars = set(self._exc_vars)
        str_vars = self._active_str_error_vars()
        non_str = self._active_non_str_vars()
        for sub in ast.walk(expr):
            if id(sub) in self._seen_error_nodes:
                continue
            if isinstance(sub, ast.Compare) and self._compare_flags_error_string(
                sub, exc_vars, str_vars, non_str
            ):
                self._seen_error_nodes.add(id(sub))
                self._add(sub, "error-string-control-flow", _ERR_FLOW_MSG)
            elif (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr in _STR_MATCH_METHODS
                and _is_error_string_expr(
                    sub.func.value,
                    exc_vars,
                    str_vars,
                    non_str,
                    allow_untyped_err=True,
                )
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
            if _is_typing_cast(node, self._bindings):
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

    def _has_positional_field_default(self, expr: ast.expr) -> bool:
        if not _is_pydantic_symbol_call(
            expr,
            self._bindings.field_names,
            "Field",
            self._bindings.pydantic_modules,
        ):
            return False
        if not isinstance(expr, ast.Call) or not expr.args:
            return False
        return not (
            len(expr.args) == 1
            and isinstance(expr.args[0], ast.Constant)
            and expr.args[0].value is Ellipsis
        )

    def _check_annotated_field_metadata(self, stmt: ast.AnnAssign, name: str) -> bool:
        ann = stmt.annotation
        if not (
            _is_annotated_subscript(ann, self._bindings)
            and isinstance(ann, ast.Subscript)
            and isinstance(ann.slice, ast.Tuple)
        ):
            return False
        for meta in ann.slice.elts[1:]:
            if self._has_positional_field_default(meta):
                self._add(
                    stmt,
                    "pydantic-positional-default",
                    f"Pydantic field `{name}` uses a positional default in Annotated[..., Field(...)]; "
                    "use Field(default=...) instead (see tracecat/AGENTS.md).",
                )
                return True
        return False

    def _check_pydantic_fields(self, cls: ast.ClassDef) -> None:
        for stmt in cls.body:
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(
                stmt.target, ast.Name
            ):
                continue
            name = stmt.target.id
            if (
                name == "model_config"
                or name.startswith("_")
                or _base_name(stmt.annotation) in {"ClassVar", "Final"}
            ):
                continue
            if self._check_annotated_field_metadata(stmt, name):
                continue
            if stmt.value is None:
                continue
            if _is_pydantic_symbol_call(
                stmt.value,
                self._bindings.private_attr_names,
                "PrivateAttr",
                self._bindings.pydantic_modules,
            ):
                continue
            if _is_pydantic_symbol_call(
                stmt.value,
                self._bindings.field_names,
                "Field",
                self._bindings.pydantic_modules,
            ):
                if self._has_positional_field_default(stmt.value):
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
    bindings = _collect_bindings(tree)
    visitor = _HygieneVisitor(
        path=path,
        comments=comments,
        comment_only=comment_only,
        changed=changed_lines,
        bindings=bindings,
        pydantic_classes=_find_pydantic_classes(tree, bindings),
    )
    visitor.visit(tree)
    violations.extend(visitor.violations)
    violations.sort(key=lambda v: (v.lineno, v.rule))
    return violations


def _unquote_git_path(raw: str) -> str:
    """Decode git C-quoted diff paths (e.g. ``"b/foo\\"bar.py"`` -> ``b/foo"bar.py``)."""
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        inner = raw[1:-1]
        buf = bytearray()
        pos = 0
        for match in _GIT_ESCAPE_RE.finditer(inner):
            buf.extend(inner[pos : match.start()].encode("utf-8"))
            esc = match.group(1)
            if esc in _GIT_SIMPLE_ESCAPES:
                buf.extend(_GIT_SIMPLE_ESCAPES[esc].encode("utf-8"))
            else:
                buf.append(int(esc, 8))
            pos = match.end()
        buf.extend(inner[pos:].encode("utf-8"))
        return buf.decode("utf-8")
    return raw


def parse_unified_diff(diff_text: str) -> dict[Path, set[int]]:
    """Parse ``git diff --unified=0`` output into ``{path: added_line_numbers}``."""
    changed: dict[Path, set[int]] = {}
    current: Path | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = _unquote_git_path(line[4:].strip())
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
