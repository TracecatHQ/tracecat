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
import builtins
import io
import re
import subprocess
import sys
import tokenize
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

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
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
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

_BUILTIN_EXCEPTION_NAMES = frozenset(
    name
    for name, obj in vars(builtins).items()
    if isinstance(obj, type) and issubclass(obj, BaseException)
)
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

_VarKind = Literal["exc", "err_str", "other"]
_ScopeKind = Literal["module", "func", "class", "comp"]


def _sanitize_path_display(path: Path) -> str:
    """Escape non-printable control characters before printing a path to logs."""
    return "".join(ch if ch.isprintable() else f"\\x{ord(ch):02x}" for ch in str(path))


@dataclass(frozen=True, slots=True)
class Violation:
    """Single typing-hygiene violation."""

    path: Path
    lineno: int
    rule: str
    message: str

    def format(self) -> str:
        """Render as ``path:line: [rule] message``."""
        return f"{_sanitize_path_display(self.path)}:{self.lineno}: [{self.rule}] {self.message}"


@dataclass(slots=True)
class _BindingScope:
    """Lexically scoped typing, Pydantic, and exception symbol bindings."""

    cast_names: set[str] = field(default_factory=set)
    typing_modules: set[str] = field(default_factory=set)
    annotated_names: set[str] = field(default_factory=lambda: {"Annotated"})
    pydantic_modules: set[str] = field(default_factory=set)
    pydantic_base_names: set[str] = field(default_factory=lambda: set(_PYDANTIC_BASES))
    field_names: set[str] = field(default_factory=lambda: {"Field"})
    private_attr_names: set[str] = field(default_factory=lambda: {"PrivateAttr"})
    exception_names: set[str] = field(
        default_factory=lambda: set(_BUILTIN_EXCEPTION_NAMES)
    )
    imports_pydantic: bool = False

    def copy(self) -> _BindingScope:
        return _BindingScope(
            cast_names=set(self.cast_names),
            typing_modules=set(self.typing_modules),
            annotated_names=set(self.annotated_names),
            pydantic_modules=set(self.pydantic_modules),
            pydantic_base_names=set(self.pydantic_base_names),
            field_names=set(self.field_names),
            private_attr_names=set(self.private_attr_names),
            exception_names=set(self.exception_names),
            imports_pydantic=self.imports_pydantic,
        )

    def unbind(self, local: str) -> None:
        self.cast_names.discard(local)
        self.typing_modules.discard(local)
        self.annotated_names.discard(local)
        self.pydantic_modules.discard(local)
        self.pydantic_base_names.discard(local)
        self.field_names.discard(local)
        self.private_attr_names.discard(local)
        self.exception_names.discard(local)

    def apply_import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            self.unbind(local)
            if alias.name in {"typing", "typing_extensions"}:
                self.typing_modules.add(local)
            if alias.name.startswith(
                ("pydantic", "pydantic_settings", "tracecat.core.schemas")
            ):
                self.pydantic_modules.add(local)
                self.imports_pydantic = True

    def apply_import_from(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        is_typing = mod in {"typing", "typing_extensions"}
        is_pydantic_mod = mod.startswith(
            ("pydantic", "pydantic_settings", "tracecat.core.schemas")
        )
        if is_pydantic_mod or mod.endswith(".schemas") or mod == "schemas":
            self.imports_pydantic = True
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname or alias.name
            self.unbind(local)
            if is_typing and alias.name == "cast":
                self.cast_names.add(local)
            if is_typing and alias.name == "Annotated":
                self.annotated_names.add(local)
            if is_pydantic_mod:
                if alias.name in _PYDANTIC_BASES:
                    self.pydantic_base_names.add(local)
                elif alias.name == "Field":
                    self.field_names.add(local)
                elif alias.name == "PrivateAttr":
                    self.private_attr_names.add(local)
            if alias.name in _BUILTIN_EXCEPTION_NAMES or (
                mod.endswith(".exceptions")
                and alias.name.endswith(("Error", "Exception"))
            ):
                self.exception_names.add(local)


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


def _iter_target_names(target: ast.expr) -> Iterator[str]:
    """Yield every variable name bound by an assignment/for/comprehension target."""
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            yield from _iter_target_names(elt)
    elif isinstance(target, ast.Starred):
        yield from _iter_target_names(target.value)


def _is_typing_cast(node: ast.Call, scope: _BindingScope) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in scope.cast_names
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "cast"
        and isinstance(func.value, ast.Name)
        and func.value.id in scope.typing_modules
    )


def _is_pydantic_symbol_call(
    expr: ast.expr,
    direct_names: set[str],
    attr_name: str,
    pydantic_modules: set[str],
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


def _is_annotated_subscript(expr: ast.expr, scope: _BindingScope) -> bool:
    if not isinstance(expr, ast.Subscript):
        return False
    val = expr.value
    if isinstance(val, ast.Name):
        return val.id in scope.annotated_names
    return (
        isinstance(val, ast.Attribute)
        and val.attr == "Annotated"
        and isinstance(val.value, ast.Name)
        and val.value.id in scope.typing_modules
    )


def _base_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Subscript):
        return _base_name(expr.value)
    return None


def _annotation_is_str(annotation: ast.expr | None) -> bool:
    """Return True if ``annotation`` is ``str`` or ``str | None`` / ``Optional[str]``."""
    if annotation is None:
        return False
    if isinstance(annotation, ast.Name):
        return annotation.id == "str"
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        return annotation.value.strip() in {"str", "str | None", "None | str"}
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


def _annotation_is_exception(annotation: ast.expr | None, scope: _BindingScope) -> bool:
    """Return True if ``annotation`` names a known exception class (or optional union)."""
    if annotation is None:
        return False
    if isinstance(annotation, (ast.Name, ast.Attribute)):
        name = _base_name(annotation)
        return name is not None and name in scope.exception_names
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        parts = [p.strip() for p in annotation.value.split("|")]
        non_none = [p for p in parts if p and p != "None"]
        return bool(non_none) and all(
            p.rsplit(".", 1)[-1] in scope.exception_names for p in non_none
        )
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        parts = [annotation.left, annotation.right]
        return any(_annotation_is_exception(p, scope) for p in parts) and all(
            _annotation_is_exception(p, scope)
            or (isinstance(p, ast.Constant) and p.value is None)
            for p in parts
        )
    if (
        isinstance(annotation, ast.Subscript)
        and _base_name(annotation.value) == "Optional"
    ):
        return _annotation_is_exception(annotation.slice, scope)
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


def _is_nonempty_str_operand(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, str) and expr.value != ""
    return isinstance(expr, ast.JoinedStr)


def _is_non_null_non_empty_operand(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant):
        return expr.value is not None and expr.value != ""
    return True


def _is_pydantic_base_expr(expr: ast.expr, scope: _BindingScope) -> bool:
    unwrapped = expr.value if isinstance(expr, ast.Subscript) else expr
    if isinstance(unwrapped, ast.Name):
        if unwrapped.id in scope.pydantic_base_names:
            return True
        return scope.imports_pydantic and unwrapped.id.endswith(
            ("Schema", "BaseModel", "BaseSettings")
        )
    if isinstance(unwrapped, ast.Attribute):
        if (
            isinstance(unwrapped.value, ast.Name)
            and unwrapped.value.id in scope.pydantic_modules
        ):
            return unwrapped.attr in _PYDANTIC_BASES
        if unwrapped.attr in scope.pydantic_base_names:
            return True
        return scope.imports_pydantic and unwrapped.attr.endswith(
            ("Schema", "BaseModel", "BaseSettings")
        )
    return False


def _is_pydantic_class(cls: ast.ClassDef, scope: _BindingScope) -> bool:
    if any(
        _base_name(d.func if isinstance(d, ast.Call) else d) == "dataclass"
        for d in cls.decorator_list
    ):
        return False
    base_names = [name for b in cls.bases if (name := _base_name(b)) is not None]
    if any(name in _NON_PYDANTIC_BASES for name in base_names):
        return False
    return any(_is_pydantic_base_expr(b, scope) for b in cls.bases)


def _is_exception_class(cls: ast.ClassDef, scope: _BindingScope) -> bool:
    base_names = [name for b in cls.bases if (name := _base_name(b)) is not None]
    return any(name in scope.exception_names for name in base_names)


class _HygieneVisitor(ast.NodeVisitor):
    """AST checker for Rules 2-5 on a single non-test Python module."""

    def __init__(
        self,
        *,
        path: Path,
        comments: dict[int, str],
        comment_only: set[int],
        changed: set[int] | None,
    ) -> None:
        self._path = path
        self._comments = comments
        self._comment_only = comment_only
        self._changed = changed
        self._bindings: list[_BindingScope] = [_BindingScope()]
        self._var_scopes: list[dict[str, _VarKind]] = [{}]
        self._scope_kinds: list[_ScopeKind] = ["module"]
        self._in_cond_depth = 0
        self.violations: list[Violation] = []

    @property
    def _scope(self) -> _BindingScope:
        return self._bindings[-1]

    def _enclosing_non_class_bindings(self) -> _BindingScope:
        """Return nearest binding scope skipping class bodies (Python LEGB)."""
        for binding, kind in zip(
            reversed(self._bindings), reversed(self._scope_kinds), strict=True
        ):
            if kind != "class":
                return binding
        return self._bindings[0]

    def _add(self, node: ast.stmt | ast.expr, rule: str, message: str) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        if not _in_scope(start, end, self._changed):
            return
        if _has_hygiene_ignore(rule, start, end, self._comments, self._comment_only):
            return
        self.violations.append(
            Violation(path=self._path, lineno=start, rule=rule, message=message)
        )

    def _lookup_var_kind(self, name: str) -> _VarKind | None:
        top_idx = len(self._var_scopes) - 1
        for idx in range(top_idx, -1, -1):
            if idx != top_idx and self._scope_kinds[idx] == "class":
                continue
            scope = self._var_scopes[idx]
            if name in scope:
                return scope[name]
        return None

    def _bind_local(self, name: str, kind: _VarKind) -> None:
        self._var_scopes[-1][name] = kind
        self._scope.unbind(name)

    def _is_str_of_exc(self, expr: ast.expr) -> bool:
        cur = _unwrap_normalizers(expr)
        if not (
            isinstance(cur, ast.Call)
            and isinstance(cur.func, ast.Name)
            and cur.func.id == "str"
            and len(cur.args) == 1
            and not cur.keywords
            and isinstance(cur.args[0], ast.Name)
        ):
            return False
        name = cur.args[0].id
        kind = self._lookup_var_kind(name)
        if kind == "exc":
            return True
        if kind is not None:
            return False
        return name in _ERR_STR_VARS

    def _is_error_string_expr(
        self, expr: ast.expr, *, allow_untyped_err: bool = False
    ) -> bool:
        if self._is_str_of_exc(expr):
            return True
        cur = _unwrap_normalizers(expr)
        if not isinstance(cur, ast.Name):
            return False
        name = cur.id
        kind = self._lookup_var_kind(name)
        if kind == "err_str":
            return True
        if kind in {"exc", "other"}:
            return False
        if name in _EXPLICIT_ERR_MSG_VARS:
            return True
        return allow_untyped_err and name == "err"

    def _classify_param(
        self, name: str, annotation: ast.expr | None, scope: _BindingScope
    ) -> _VarKind:
        if annotation is not None:
            if _annotation_is_exception(annotation, scope):
                return "exc"
            if name in _ERR_STR_ANNOTATED_VARS and _annotation_is_str(annotation):
                return "err_str"
            return "other"
        if name in {"e", "exc"}:
            return "exc"
        if name in _EXPLICIT_ERR_MSG_VARS:
            return "err_str"
        return "other"

    def visit_Import(self, node: ast.Import) -> None:
        self._scope.apply_import(node)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self._scope.apply_import_from(node)
        self.generic_visit(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._scope.unbind(node.name)
        for dec in node.decorator_list:
            self.visit(dec)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        if node.returns is not None:
            self.visit(node.returns)

        ann_scope = self._scope
        fn_bindings = self._enclosing_non_class_bindings().copy()
        param_scope: dict[str, _VarKind] = {}
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.annotation is not None:
                self.visit(arg.annotation)
            param_scope[arg.arg] = self._classify_param(
                arg.arg, arg.annotation, ann_scope
            )
            fn_bindings.unbind(arg.arg)
        if node.args.vararg:
            if node.args.vararg.annotation is not None:
                self.visit(node.args.vararg.annotation)
            param_scope[node.args.vararg.arg] = "other"
            fn_bindings.unbind(node.args.vararg.arg)
        if node.args.kwarg:
            if node.args.kwarg.annotation is not None:
                self.visit(node.args.kwarg.annotation)
            param_scope[node.args.kwarg.arg] = "other"
            fn_bindings.unbind(node.args.kwarg.arg)

        saved_cond_depth = self._in_cond_depth
        self._in_cond_depth = 0
        self._bindings.append(fn_bindings)
        self._var_scopes.append(param_scope)
        self._scope_kinds.append("func")
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scope_kinds.pop()
            self._var_scopes.pop()
            self._bindings.pop()
            self._in_cond_depth = saved_cond_depth

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        fn_bindings = self._enclosing_non_class_bindings().copy()
        param_scope: dict[str, _VarKind] = {}
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            param_scope[arg.arg] = self._classify_param(arg.arg, None, fn_bindings)
            fn_bindings.unbind(arg.arg)
        if node.args.vararg:
            param_scope[node.args.vararg.arg] = "other"
            fn_bindings.unbind(node.args.vararg.arg)
        if node.args.kwarg:
            param_scope[node.args.kwarg.arg] = "other"
            fn_bindings.unbind(node.args.kwarg.arg)

        saved_cond_depth = self._in_cond_depth
        self._in_cond_depth = 0
        self._bindings.append(fn_bindings)
        self._var_scopes.append(param_scope)
        self._scope_kinds.append("func")
        try:
            self.visit(node.body)
        finally:
            self._scope_kinds.pop()
            self._var_scopes.pop()
            self._bindings.pop()
            self._in_cond_depth = saved_cond_depth

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        rhs_is_err_str = self._is_error_string_expr(node.value)
        for target in node.targets:
            self.visit(target)
            if isinstance(target, ast.Name):
                self._bind_local(target.id, "err_str" if rhs_is_err_str else "other")
            else:
                for name in _iter_target_names(target):
                    self._bind_local(name, "other")

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
        self.visit(node.target)
        if isinstance(node.target, ast.Name):
            name = node.target.id
            if node.value is not None and self._is_error_string_expr(node.value):
                self._bind_local(name, "err_str")
            elif _annotation_is_exception(node.annotation, self._scope):
                self._bind_local(name, "exc")
            elif name in _ERR_STR_ANNOTATED_VARS and _annotation_is_str(
                node.annotation
            ):
                self._bind_local(name, "err_str")
            else:
                self._bind_local(name, "other")

    def _visit_for(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        self.visit(node.target)
        for name in _iter_target_names(node.target):
            self._bind_local(name, "other")
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_For(self, node: ast.For) -> None:
        self._visit_for(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._visit_for(node)

    def _visit_with(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self.visit(item.optional_vars)
                for name in _iter_target_names(item.optional_vars):
                    self._bind_local(name, "other")
        for stmt in node.body:
            self.visit(stmt)

    def visit_With(self, node: ast.With) -> None:
        self._visit_with(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._visit_with(node)

    def _visit_comprehension_expr(
        self,
        generators: Sequence[ast.comprehension],
        elts: Sequence[ast.expr],
    ) -> None:
        comp_bindings = self._enclosing_non_class_bindings().copy()
        self._bindings.append(comp_bindings)
        self._var_scopes.append({})
        self._scope_kinds.append("comp")
        try:
            for idx, gen in enumerate(generators):
                if idx == 0:
                    # Outermost iterator runs in the enclosing scope (Python 3).
                    cur_kind = self._scope_kinds.pop()
                    cur_vars = self._var_scopes.pop()
                    cur_bind = self._bindings.pop()
                    try:
                        self.visit(gen.iter)
                    finally:
                        self._bindings.append(cur_bind)
                        self._var_scopes.append(cur_vars)
                        self._scope_kinds.append(cur_kind)
                else:
                    self.visit(gen.iter)
                self.visit(gen.target)
                for name in _iter_target_names(gen.target):
                    self._bind_local(name, "other")
                for cond in gen.ifs:
                    self._in_cond_depth += 1
                    try:
                        self.visit(cond)
                    finally:
                        self._in_cond_depth -= 1
            for elt in elts:
                self.visit(elt)
        finally:
            self._scope_kinds.pop()
            self._var_scopes.pop()
            self._bindings.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension_expr(node.generators, (node.elt,))

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension_expr(node.generators, (node.elt,))

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension_expr(node.generators, (node.elt,))

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension_expr(node.generators, (node.key, node.value))

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        had_prev = False
        prev: _VarKind | None = None
        if node.name:
            cur = self._var_scopes[-1]
            had_prev = node.name in cur
            prev = cur.get(node.name)
            cur[node.name] = "exc"
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            if node.name:
                cur = self._var_scopes[-1]
                if had_prev and prev is not None:
                    cur[node.name] = prev
                else:
                    cur.pop(node.name, None)

    def _compare_flags_error_string(self, sub: ast.Compare) -> bool:
        left = sub.left
        for op, comp in zip(sub.ops, sub.comparators, strict=False):
            if isinstance(op, (ast.In, ast.NotIn)) and self._is_error_string_expr(comp):
                return True
            if isinstance(op, (ast.Eq, ast.NotEq)):
                if (
                    self._is_str_of_exc(left) and _is_non_null_non_empty_operand(comp)
                ) or (
                    self._is_str_of_exc(comp) and _is_non_null_non_empty_operand(left)
                ):
                    return True
                if (
                    self._is_error_string_expr(left) and _is_nonempty_str_operand(comp)
                ) or (
                    self._is_error_string_expr(comp) and _is_nonempty_str_operand(left)
                ):
                    return True
            left = comp
        return False

    def visit_Compare(self, node: ast.Compare) -> None:
        if self._in_cond_depth > 0 and self._compare_flags_error_string(node):
            self._add(node, "error-string-control-flow", _ERR_FLOW_MSG)
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self._in_cond_depth += 1
        try:
            self.visit(node.test)
        finally:
            self._in_cond_depth -= 1
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._in_cond_depth += 1
        try:
            self.visit(node.test)
        finally:
            self._in_cond_depth -= 1
        self.visit(node.body)
        self.visit(node.orelse)

    def visit_While(self, node: ast.While) -> None:
        self._in_cond_depth += 1
        try:
            self.visit(node.test)
        finally:
            self._in_cond_depth -= 1
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_match_case(self, node: ast.match_case) -> None:
        self.visit(node.pattern)
        if node.guard is not None:
            self._in_cond_depth += 1
            try:
                self.visit(node.guard)
            finally:
                self._in_cond_depth -= 1
        for stmt in node.body:
            self.visit(stmt)

    def visit_Call(self, node: ast.Call) -> None:
        start, end = node.lineno, node.end_lineno or node.lineno
        if (
            self._in_cond_depth > 0
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _STR_MATCH_METHODS
            and self._is_error_string_expr(node.func.value, allow_untyped_err=True)
        ):
            self._add(node, "error-string-control-flow", _ERR_FLOW_MSG)
        if _in_scope(start, end, self._changed):
            if _is_typing_cast(node, self._scope):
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
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)

        is_pydantic = _is_pydantic_class(node, self._scope)
        is_exc = _is_exception_class(node, self._scope)
        self._scope.unbind(node.name)
        if is_pydantic:
            self._scope.pydantic_base_names.add(node.name)
            self._check_pydantic_fields(node)
        if is_exc:
            self._scope.exception_names.add(node.name)

        self._bindings.append(self._scope.copy())
        self._var_scopes.append({})
        self._scope_kinds.append("class")
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scope_kinds.pop()
            self._var_scopes.pop()
            self._bindings.pop()

    def _has_positional_field_default(self, expr: ast.expr) -> bool:
        if not _is_pydantic_symbol_call(
            expr,
            self._scope.field_names,
            "Field",
            self._scope.pydantic_modules,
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
            _is_annotated_subscript(ann, self._scope)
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
                self._scope.private_attr_names,
                "PrivateAttr",
                self._scope.pydantic_modules,
            ):
                continue
            if _is_pydantic_symbol_call(
                stmt.value,
                self._scope.field_names,
                "Field",
                self._scope.pydantic_modules,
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
    visitor = _HygieneVisitor(
        path=path,
        comments=comments,
        comment_only=comment_only,
        changed=changed_lines,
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
    """Parse ``git diff --unified=0`` output into ``{path: added_line_numbers}``.

    Splits strictly on LF (never ``str.splitlines()``) and tracks file-header vs
    hunk-body state with line counts so added source lines containing ``++ ``,
    ``\\f``, ``\\r``, or U+2028/U+2029 cannot spoof Git diff headers.
    """
    changed: dict[Path, set[int]] = {}
    current: Path | None = None
    in_header = False
    rem_old = 0
    rem_new = 0

    for raw_line in diff_text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if rem_old > 0 or rem_new > 0:
            if line.startswith("+"):
                rem_new = max(0, rem_new - 1)
            elif line.startswith("-"):
                rem_old = max(0, rem_old - 1)
            elif line.startswith(" "):
                rem_old = max(0, rem_old - 1)
                rem_new = max(0, rem_new - 1)
            continue

        if line.startswith("diff --git "):
            current = None
            in_header = True
            continue
        if not in_header and current is None and line.startswith("--- "):
            in_header = True
            continue
        if in_header:
            if line.startswith("+++ "):
                target = _unquote_git_path(line[4:].strip())
                if target == "/dev/null":
                    current = None
                else:
                    current = Path(target[2:] if target.startswith("b/") else target)
                    changed.setdefault(current, set())
                continue
            if line.startswith("@@ "):
                in_header = False
            else:
                continue

        if current is not None and line.startswith("@@ "):
            match = _HUNK_HEADER_RE.match(line)
            if match:
                old_count = int(match.group(2)) if match.group(2) is not None else 1
                new_start = int(match.group(3))
                new_count = int(match.group(4)) if match.group(4) is not None else 1
                rem_old = old_count
                rem_new = new_count
                if new_count > 0:
                    changed[current].update(range(new_start, new_start + new_count))
    return changed


def _run_git(args: Sequence[str], *, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, check=True
    ).stdout.decode("utf-8")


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
            "--text",
            "--unified=0",
            "--no-color",
            "--diff-filter=ACMRT",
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
            "--text",
            "--unified=0",
            "--no-color",
            "--diff-filter=ACMRT",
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
        ).split("\n")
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
